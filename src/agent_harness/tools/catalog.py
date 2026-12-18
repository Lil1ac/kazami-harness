"""供受信任插件使用的工具声明、单次调用和公开目录。"""

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel

if TYPE_CHECKING:
    from agent_harness.tools.registry import ToolExecutor


@dataclass(frozen=True)
class ToolInvocation:
    """固定一次真实工具调用的身份、截止和记录器，隔离并发与接续。"""

    call_id: str = ""  # 模型回执编号；独立调用无编号。
    deadline: float | None = None  # 单调时钟绝对秒数，None 表示无需额外时限。
    on_started: Callable[[], None] | None = None  # 参数和权限通过后提交一次真实启动事件。
    journal: Callable[[str, dict], None] | None = None  # 需要崩溃恢复时写文件证据，其他调用为空。
    _accepted: bool = field(default=False, init=False, repr=False, compare=False)  # 首次成功提交后才置位。

    def started(self) -> bool:
        """首次通过截止检查并成功通知时返回 True；重复通知返回 False，记录失败时异常上抛。"""
        if self._accepted:
            return False
        if self.deadline is not None and asyncio.get_running_loop().time() >= self.deadline:
            raise TimeoutError
        if self.on_started is not None:
            self.on_started()
        object.__setattr__(self, "_accepted", True)
        return True


@dataclass(frozen=True)
class ToolAccess:
    """由宿主解释的权限操作；具体实现使用受控工作区和已核验输入。"""

    operation: Literal["read", "write", "command", "handle", "control"]  # 宿主执行权限交集与审批输入核验的操作分类。
    planning: bool = False  # 是否可在计划阶段调用，与宿主权限取交集。
    research: bool = False  # 是否允许在只读研究模式调用，不覆盖宿主拒绝。
    roles: frozenset[str] = frozenset()  # 可被父代理显式授予的子角色，默认只在根段可用。
    idle_workspace: bool = False  # 有活动命令时不得接纳。
    idle_readers: bool = False  # 并行只读子代理占用共享工作区时不得接纳。
    idle_children: bool = False  # 变更计划依据前要求所有子段收尾。


READ = ToolAccess("read", planning=True, research=True)  # 读取宿主内部记录或已授权工作区。
CHILDREN = frozenset({"explore", "review", "develop"})  # 仍须与父级开放能力相交。
DEVELOP = frozenset({"develop"})  # 只有开发子角色可申请写入、命令能力。
SHARED_READ = ToolAccess("read", planning=True, research=True, roles=CHILDREN)
WRITE = ToolAccess("write", roles=DEVELOP, idle_workspace=True, idle_readers=True)
COMMAND = ToolAccess("command", roles=DEVELOP, idle_workspace=True, idle_readers=True)
HANDLE = ToolAccess("handle", planning=True, research=True, roles=DEVELOP)
CONTROL = ToolAccess("control")  # 可写宿主状态，默认规划及研究模式拒绝。


def selected(host: "ToolExecutor", name: str) -> bool:
    """返回 name 是否被本轮 config.tools 明确勾选；用作可选工具的默认条件。"""
    return name in host.config.tools


@dataclass(frozen=True)
class ToolDefinition:
    """一次声明工具参数、执行和权限语义，供选项目录、模型和守门执行器共同读取。"""

    name: str  # 跨轮稳定工具名；MCP 动态命名空间由远端目录专用。
    arguments: type[BaseModel]  # Pydantic 参数模型，同时作为 Schema 来源。
    description: str  # 面向模型的调用说明。
    handler: Callable[["ToolExecutor", str, Any, ToolInvocation], Awaitable[dict]]  # 经过门禁后执行并返回统一回执。
    access: ToolAccess  # 确定宿主如何分类、校验、限制子角色和请求审批。
    label: str | None = None  # 非空表示用户可选；派生工具省略此项。
    enabled: Callable[["ToolExecutor", str], bool] = selected  # 动态检查已选工具、依赖和运行状态。
    project_schema: Callable[["ToolExecutor", str, dict], tuple[str, dict]] | None = None  # 投影当前固定模型输入。
    starts_in_handler: bool = False  # 只有启动边界在异步准备之后的工具自行通知真实开始。


@dataclass(frozen=True)
class DynamicTool:
    """一段执行中由外部适配器冻结的工具及必要的宿主审核事实。"""

    schema: dict  # 已审核版本对应的完整模型 Schema。
    title: str  # 用于向人解释实际外部目标的公开名称。
    research: bool  # 仅宿主已审核的只读外部来源可以授予子段。
    invoke: Callable[["ToolExecutor", str, str, ToolInvocation], Awaitable[dict]]  # 适配器负责原参数审批和目标复核。


def configurable_tools(plan) -> list[dict[str, str]]:
    """返回 plan 已装配的可选工具及其来源；派生工具和宿主私有设置不公开。"""
    return [{"name": item.name, "label": item.label, "plugin": plan.owner("tools", item.name)}
            for item in plan.contributions("tools").values() if item.label is not None]


def validate_tools(plan) -> None:
    """在宿主启动前校验参数模型、来源键和保留名称，配置错误指出对应插件和工具。"""
    from agent_harness.kernel import CompositionError
    for name, item in plan.contributions("tools").items():
        valid = (isinstance(item, ToolDefinition) and name == item.name and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name)
                 and not name.startswith("mcp_") and name != "verification" and isinstance(item.arguments, type)
                 and issubclass(item.arguments, BaseModel) and callable(item.handler) and callable(item.enabled)
                 and isinstance(item.access, ToolAccess) and item.access.operation in {"read", "write", "command", "handle", "control"}
                 and item.access.roles <= CHILDREN
                 and (not item.access.roles.intersection({"explore", "review"}) or item.access.operation == "read"))
        if not valid:
            raise CompositionError(f"工具注册无效 {plan.owner('tools', name)}/{name}")


def tool_result(data: dict, *, truncated: bool = False) -> dict:
    """将成功的业务 data 包装为工具回执；truncated 指明输出是否需要分页。"""
    return {"ok": True, "data": data, "error": None, "truncated": truncated}


def tool_error(code: str, message: str) -> dict:
    """构造带稳定 code 和可公开 message 的失败回执，不序列化异常或输入正文。"""
    return {"ok": False, "data": None, "error": {"code": code, "message": message}, "truncated": False}


def group_tools(specs: Mapping, handler: Callable, enabled: Callable, rules: Mapping[str, ToolAccess],
                *, schema: Callable | None = None) -> tuple[ToolDefinition, ...]:
    """结合领域参数和逐项授权声明，生成同一控制器管理的贡献；漏配权限立即报错。"""
    if specs.keys() != rules.keys():
        raise ValueError(f"工具定义与权限分类不一致：{sorted(specs.keys() ^ rules.keys())}")
    return tuple(ToolDefinition(name, model, description, handler, rules[name], enabled=enabled, project_schema=schema)
                 for name, (model, description) in specs.items())


def tool_plugin(plugin_id: str, definitions: tuple[ToolDefinition, ...], *, requires: tuple[str, ...] = (), version: str = "1"):
    """将领域工具封装为插件；version 参与排队版本检查，requires 声明运行所需服务，缺失提供者时在资源启动前拒绝组合。"""
    from agent_harness.kernel import Plugin

    def setup(ctx, config) -> None:
        """将固定工具逐项贡献给当前 ctx；config 由内核预检，本插件无额外选项。"""
        for tool in definitions:
            ctx.contribute("tools", tool.name, tool)

    return Plugin(plugin_id, version, setup, requires=requires)
