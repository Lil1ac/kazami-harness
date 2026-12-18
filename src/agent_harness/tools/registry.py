"""注册实际可用的工具，统一参数校验、错误结果、产物与清理状态。"""

import asyncio
import traceback
from pathlib import Path

from pydantic import ValidationError

from agent_harness.context.archive import ContextArchive
from agent_harness.context.skill_runtime import SkillRuntime
from agent_harness.context.skills import SkillError
from agent_harness.execution.processes import ProcessRunner
from agent_harness.hooks.controller import HookPending
from agent_harness.work.planning import PlanningController, PlanningError
from agent_harness.execution.python import PythonExecutionError, prepare_python_execution, validate_python_execution
from agent_harness.schemas import PythonExecution, RunConfig
from agent_harness.storage.runs import StorageError
from agent_harness.work.tasks import TaskController, TaskError
from agent_harness.memory.service import MemoryController, MemoryError
from agent_harness.subagents.service import SubagentController, SubagentError
from agent_harness.execution.workspace import WorkspaceError
from agent_harness.tools.catalog import DynamicTool, ToolInvocation, tool_error


_CLEANUP_RANK = {"not_needed": 0, "complete": 1, "unknown": 2, "incomplete": 3}


class ToolExecutor:
    """公开已启用工具，维护本次运行的产物索引与最坏清理状态。"""

    def __init__(self, workspace: Path, runs_root: Path, config: RunConfig, *, python_execution: PythonExecution | None = None, readonly: frozenset[str] | None = None, plan=None) -> None:
        """固定 workspace、runs_root、config 和 Python 快照；返回 None，不启动命令。

        python_execution=None 时按现有根目录/src 捕获；非空时沿用宿主当轮快照。
        命令输出必须稍后通过 bind_run 绑定，目录准备错误抛 PythonExecutionError。
        readonly=None 为根段或开发段，非空集合为只读子段获授名称。plan 可由宿主传入，缺省解析 config。
        """
        self.workspace = workspace.resolve()
        self.runs_root = runs_root.resolve()
        self.config = config
        from agent_harness.composition import resolve
        self.plan = plan if plan is not None else resolve(config)  # 父子运行使用相同的编译结果。
        self.catalog = self.plan.contributions("tools")  # 静态工具声明，运行状态只影响可见视图。
        self.python_execution = python_execution or prepare_python_execution(self.workspace)  # 命令使用固定源码目录，不从验收规则推断。
        self.run_dir: Path | None = None
        self.process_runner: ProcessRunner | None = None
        self.cleanup_status = "not_needed"
        self.artifact_refs: list[dict] = []
        self.context_archive: ContextArchive | None = None  # 压缩启用时绑定本轮证据归档，只开放只读引用。
        self.context_messages: list[dict] | None = None  # 此段的原始会话；作用域操作只观察已写入的工具回执。
        self.planning: PlanningController | None = None  # Runner绑定后开放规划工具并执行宿主只读限制。
        self.tasks: TaskController | None = None  # 当前会话工作项及宿主校验入口。
        self.memory: MemoryController | None = None  # 当前项目固定读取集，模型只能提出候选。
        self.memory_phase = "execution"  # 宿主在模型请求前更新，验收修复阶段为 verification。
        self.readonly = readonly  # 父级显式授权；使用时还要与已装配工具、角色和动态连接相交。
        self.delegation_tools: frozenset[str] | None = None  # 开发子项的宿主工具上限，None为根执行。
        self.project_manager = None  # Runner绑定统一工作树与成果管理器，子执行不自行选择路径。
        self.subagents: SubagentController | None = None  # 仅根Agent绑定；子执行没有委派或管理权限。
        self.team = None  # 根执行绑定团队编排，开发成员仅绑定消息与读取权限。
        self.report_only = False  # 开发报告纠正后永久关闭本子执行工具，不能借格式重试重复修改。
        self.handoff = False  # 宿主末轮交接时关闭全部工具；提示和模型工具声明之外再执行一次宿主拒绝。
        self.permissions = None  # Runner绑定的统一授权控制器；独立工具调用仍由既有边界约束。
        self.hooks = None  # Agent 初始化后绑定的生命周期调度器；工具单测及无配置场景不运行脚本。
        self.commands = None  # Runner 绑定的统一命令生命周期，独立工具测试为空。
        self.mcp = None  # Agent 绑定的固定 MCP 目录，未选择工具时不连接服务。
        self.skill_runtime: SkillRuntime | None = None  # 仅交互主运行可绑定已核验的技能读入口。

    def bind_planning(self, planning: PlanningController) -> None:
        """绑定当前Run的planning权限与事件入口；返回None，不改变已配置的文件工具集合。"""
        self.planning = planning

    def bind_python_execution(self, execution: PythonExecution) -> None:
        """绑定宿主清单中的 execution 快照，返回 None；仅更新执行器配置，不启动命令。

        工作区不一致或目录已变化时抛 PythonExecutionError；保存深副本，避免执行器
        修改自身配置时改变已经固定的运行清单。宿主注入执行器与默认构造共用此入口。
        """
        if execution.workspace != self.workspace:
            raise PythonExecutionError("工具执行器与当轮 Python 工作区不一致。")
        validate_python_execution(execution)
        self.python_execution = execution.model_copy(deep=True)

    def bind_run(self, run_dir: Path) -> None:
        """绑定已创建的运行记录目录，让命令输出仅保存在本次 artifacts 下。"""
        resolved = run_dir.resolve(strict=True)
        if not resolved.is_relative_to(self.runs_root):
            raise StorageError("命令输出目录必须属于运行记录根目录。")
        self.run_dir = resolved
        self.process_runner = ProcessRunner(self.config.limits, resolved / "artifacts")

    def bind_context(self, archive: ContextArchive, messages: list[dict]) -> None:
        """绑定本段可回读的 archive 与持续追加的原始 messages；范围以已配对的工具回执为准。"""
        self.context_archive = archive
        self.context_messages = messages

    def _external(self) -> dict[str, DynamicTool]:
        """从已装配的动态来源展开冻结工具，返回模型定义；拒绝重名或越界来源。"""
        result = {}
        for source in self.plan.contributions("tool_sources").values():
            for name, definition in source(self).items():
                if name in result or name in self.catalog:
                    raise ValueError(f"动态工具重名：{name}")
                result[name] = definition
        return result

    def allowed_for(self, role: str) -> frozenset[str]:
        """从父段实际开放集合筛出可授予 role 的工具；外部工具还需宿主明确批准研究。"""
        external = self._external()
        return frozenset(name for name in self._enabled_names() if
                         (role in self.catalog[name].access.roles if name in self.catalog
                          else external[name].research))

    def _enabled_names(self) -> list[str]:
        """生成当前段唯一可见视图；设置顺序优先，角色授予仅能收窄已装配能力。"""
        if self.handoff:
            return []
        external = self._external()
        selected = set(self.config.tools)
        available = {name for name, spec in self.catalog.items()
                     if (spec.label is None or name in selected) and spec.enabled(self, name)}
        available.update(external)
        if self.readonly is not None:
            available &= {name for name in self.readonly if
                          (bool({"explore", "review"} & self.catalog[name].access.roles) if name in self.catalog
                           else name in external and external[name].research)}
        if self.delegation_tools is not None:
            available &= self.delegation_tools
        order = dict.fromkeys([*self.config.tools, *self.catalog, *external])
        return [name for name in order if name in available]

    def tool_sources(self) -> dict[str, str]:
        """返回本段真实可调用的工具来源，供清单、历史和页面共享同一事实。"""
        sources = {name: self.plan.owner("tool_sources", source_name)
                   for source_name, provider in self.plan.contributions("tool_sources").items()
                   for name in provider(self)}
        return {name: self.plan.owner("tools", name) if name in self.catalog else sources[name]
                for name in self._enabled_names()}

    @property
    def definitions(self) -> list[dict]:
        """将有效工具视图投影成模型 Schema；动态目录与本地参数使用同一可见性。"""
        external = self._external()
        result = []
        for name in self._enabled_names():
            if name in external:
                result.append(external[name].schema)
                continue
            spec = self.catalog[name]
            description, schema = spec.description, spec.arguments.model_json_schema()
            if spec.project_schema is not None:
                description, schema = spec.project_schema(self, name, schema)
            result.append({"type": "function", "function": {"name": name, "description": description, "parameters": schema}})
        return result

    def external_title(self, name: str) -> str | None:
        """返回动态工具 name 的固定公开目标名称；本地工具返回 None。"""
        item = self._external().get(name)
        return item.title if item else None

    def _observe(self, result: dict) -> dict:
        """聚合已返回的产物与最坏清理状态，后续正常结果不能覆盖清理问题。"""
        data = result.get("data") or {}
        status = data.get("cleanup_status", "not_needed")
        if status in _CLEANUP_RANK and _CLEANUP_RANK[status] > _CLEANUP_RANK[self.cleanup_status]:
            self.cleanup_status = status
        for reference in result.get("artifact_refs", []):
            if reference not in self.artifact_refs:
                self.artifact_refs.append(reference)
        return result

    def _command_result(self, data: dict) -> dict:
        """把进程结果转成统一工具结果，同时保留取消、超时和原始输出引用。"""
        code = data.get("error_code")
        if data.get("cleanup_status") in {"unknown", "incomplete"}:
            code = code or "command_cleanup_failed"
        if data.get("cancelled"):
            code = code or "command_cancelled"
        if data.get("timed_out"):
            code = code or "command_timeout"
        if data.get("output_limit_exceeded"):
            code = code or "command_output_limit"
        if data.get("exit_code") not in {0, None}:
            code = code or "command_nonzero_exit"
        references = []
        for key, kind in (("stdout_ref", "stdout"), ("stderr_ref", "stderr")):
            if data.get(key):
                references.append({"location": "run", "path": data[key], "kind": kind})
        return self._observe({
            "ok": code is None and data.get("exit_code") == 0,
            "data": data,
            "error": None if code is None else {"code": code, "message": "命令未正常完成，请检查输出、结束原因与清理状态。"},
            "truncated": bool(data.get("truncated")),
            "artifact_refs": references,
        })

    def _started(self, call: ToolInvocation) -> None:
        """通知运行记录与 Hook 当前操作开始，返回 None；截止后拒绝接纳工具。"""
        if call.started() and self.hooks is not None:
            self.hooks.started()

    async def execute(self, name: str, arguments_json: str) -> dict:
        """在任务局部目录权限内执行 name/arguments_json，返回统一回执；不改变其他并发任务范围。"""
        return await self.invoke(name, arguments_json, ToolInvocation())

    async def invoke(self, name: str, arguments_json: str, call: ToolInvocation) -> dict:
        """核验 name 和 JSON 参数，在 call 限定的时限与身份下执行，始终恢复任务局部目录权限。"""
        from agent_harness.permissions.policy import FILE_SCOPE
        token = None
        if self.permissions is not None:
            spec = self.catalog.get(name)
            allowed = self.permissions.write_roots if spec is not None and spec.access.operation == "write" else self.permissions.read_roots
            token = FILE_SCOPE.set((self.workspace, allowed))
        try:
            return await self._execute(name, arguments_json, call)
        except HookPending as pending:
            action = pending.action
            origin = action["hook"]["origin"]
            _, state = self.hooks.checkpoint(origin)
            return {"ok": False, "data": {"action_id": action["id"], "tool_executed": "receipt" in state}, "error": {"code": "approval_required", "message": "Hook 等待本次命令批准。"}, "truncated": False}
        except TaskError as error:
            result = tool_error(error.code, error.message)
            receipt = getattr(error, "hook_tool_receipt", None)
            if receipt is not None:
                result["data"] = {"tool_executed": True, "original_result": receipt}
            return result
        finally:
            if token is not None:
                FILE_SCOPE.reset(token)

    async def _execute(self, name: str, arguments_json: str, call: ToolInvocation, *, hooked: bool = False) -> dict:
        """严格校验并执行一个工具；业务错误回传模型，存储错误立即上抛。"""
        if self.handoff:
            return tool_error("handoff_tools_disabled", "收尾交接阶段只允许总结已有证据，不执行任何新工具。")
        external = self._external().get(name)
        if external is not None:
            if name not in self._enabled_names():
                return tool_error("unknown_tool", "该外部工具未在本轮开放。")
            return await external.invoke(self, name, arguments_json, call)
        spec = self.catalog.get(name)
        if self.commands is not None and self.commands.workspace in self.commands.gates and spec is not None and spec.access.idle_workspace:
            return tool_error("workspace_command_active", "当前工作区有活动命令，请先等待或停止，再修改、检查、委派或切换计划。")
        if self.readonly is not None and name not in self.readonly:
            return tool_error("subagent_read_only", "子Agent仅允许父级授予的读取和检索，不能修改文件、执行命令或委派。")
        if self.subagents is not None and self.subagents.readers_active and spec is not None and spec.access.idle_readers:
            return tool_error("subagent_readers_active", "子研究仍在读取共享目录，请先等待或停止，再执行变更或切换计划。")
        # 计划切换会撤销当前执行依据，必须先收拢使用该依据的开发子项。
        if self.subagents is not None and self.subagents.active and spec is not None and spec.access.idle_children:
            return tool_error("subagent_developers_active", "开发子项仍在执行，请先等待或停止，再切换计划。")
        if spec is None or name not in self._enabled_names():
            return tool_error("unknown_tool", "该工具未启用，请使用当前工具声明中的名称。")
        try:
            arguments = spec.arguments.model_validate_json(arguments_json)
        except (ValidationError, TypeError, ValueError):
            return tool_error("invalid_arguments", "工具参数无效，请按工具 Schema 提供 JSON 对象。")
        if self.hooks is not None and self.hooks.definitions and not hooked:
            if self.planning is not None:
                try:
                    self.planning.check_permission(name, planning_allowed=spec.access.planning)
                except PlanningError as error:
                    return tool_error(error.code, error.message)
            if self.permissions is not None and self.permissions.decision(name) == "deny":
                return tool_error("permission_denied", "宿主、会话或规划权限禁止此操作。")

            async def original_operation():
                """重新核验并执行当前 name/arguments_json；返回原回执，避免 Hook 后沿用旧目标身份。"""
                return await self._execute(name, arguments_json, call, hooked=True)

            return await self.hooks.tool(name, arguments_json, original_operation, call_id=call.call_id)
        try:
            if self.team is not None:
                self.team.check_member()
            if self.planning is not None:
                self.planning.check_permission(name, planning_allowed=spec.access.planning)
            if self.permissions is not None:
                pending = self.permissions.check(name, arguments.model_dump(mode="json"), call.call_id, hook_operation=self.hooks.origin if self.hooks is not None else None)
                if pending is not None:
                    return {"ok": False, "data": {"action_id": pending["id"]}, "error": {"code": "approval_required", "message": "尚未执行，等待用户批准本次动作。"}, "truncated": False}
            if self.memory is not None and self.plan.owner("tools", name) != "tools.planning":
                phase = "planning" if self.planning is not None and self.planning.state.phase == "planning" else self.memory_phase
                self.memory.before_tool(name, arguments, phase)
            if not spec.starts_in_handler:
                self._started(call)
            return await spec.handler(self, name, arguments, call)
        except asyncio.CancelledError as error:
            data = getattr(error, "harness_process_result", None)
            if isinstance(data, dict) and not hasattr(error, "harness_tool_receipt"):
                # 已由领域插件生成的取消回执保留其清理证据和错误分类。
                error.harness_tool_receipt = self._command_result(data)
            raise
        except (StorageError, TimeoutError):
            raise
        except HookPending:
            raise
        except SubagentError as error:
            return tool_error(error.code, error.message)
        except MemoryError as error:
            return tool_error(error.code, error.message)
        except SkillError as error:
            return tool_error(error.code, error.message)
        except TaskError as error:
            result = tool_error(error.code, error.message)
            if error.code == 'task_revision_conflict' and self.tasks is not None:
                current = self.tasks.service.get(arguments.task_id)
                result['data'] = {"current_task": {key: current[key] for key in ('id', 'revision', 'status', 'blocked_reason')}}
            return result
        except PlanningError as error:
            return tool_error(error.code, error.message)
        except PythonExecutionError as error:
            return tool_error("python_execution_changed", str(error))
        except WorkspaceError as error:
            return tool_error(error.code, error.message)
        except Exception as error:
            if self.commands is not None:
                frames = traceback.extract_tb(error.__traceback__)[-6:]
                self.commands.context.emit("tool_runtime_error", {"name": name, "error_type": type(error).__name__,
                    "trace": [{"file": Path(frame.filename).name, "function": frame.name, "line": frame.lineno} for frame in frames]})
            return tool_error("tool_execution_error", "工具执行失败，请检查输入与文件状态。")
