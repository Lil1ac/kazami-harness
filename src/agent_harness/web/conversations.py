"""串行会话的读取、追加准备与幂等调度；每次执行仍交给已有 WebRunManager/Runner。"""

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

from pydantic import ValidationError

from agent_harness.config import ConfigurationError, load_config, prepare_task
from agent_harness.composition import resolve, tool_catalog
from agent_harness.projects import ProjectError
from agent_harness.runtime.runner import validate_auto_repair, validate_execution
from agent_harness.execution.python import PythonExecutionError, prepare_python_execution
from agent_harness.schemas import HistorySource, RunConfig, RunManifest, RunOrigin, VerifierSpec, ExecutionResume, ProjectFileSnapshot
from agent_harness.web.file_references import check_reference_budget
from agent_harness.web.project_catalog import project_config
from agent_harness.web.issues import attach_issue
from agent_harness.runtime.control import ControlStore
from agent_harness.storage.sessions import SessionError, SessionStore, history_messages, payload_digest
from agent_harness.storage.snapshots import SnapshotError
from agent_harness.storage.runs import StorageError
from agent_harness.work.planning import PlanningError, continue_planning, planning_from_history
from agent_harness.web.schemas import ConversationDelivery, ConversationTurn, ConversationView, FollowupRequest, RunView
from agent_harness.permissions.models import PermissionResume
from agent_harness.permissions.store import PermissionStore
from agent_harness.work.tasks import TaskError

if TYPE_CHECKING:
    from agent_harness.web.service import WebRunManager
    from agent_harness.storage.runs import RunHistory


def requires_original_composition(request: FollowupRequest) -> bool:
    """判断本轮是否将沿用获批动作或暂停执行；拒绝和取消只结束等待，允许在新组合下提交。"""
    decisions = (request.action_decision, request.decision)
    return request.resume or any(item is not None and item.action == "approve" for item in decisions)


def _delivery(view: RunView) -> ConversationDelivery | None:
    """从 view 已有的快照投影文件数和检查入口；运行未结束时返回 None，不重新扫描目录。"""
    if view.active:
        return None
    changed_files = None
    if view.local_changes is not None:
        if view.local_changes.status == "ready":
            changed_files = len(view.local_changes.files)
    elif view.project is not None and view.project.snapshot_status == "ready":
        changed_files = len(view.project.files)
    return ConversationDelivery(
        changed_files=changed_files,
        artifacts=len(view.result.artifacts),
        has_verification=bool(view.result.verification or view.result.verification_attempts),
    )


class ConversationService:
    """在独立运行生命周期内组织串行会话；不改写旧轮事件、测试或补丁。"""

    def __init__(self, manager: 'WebRunManager') -> None:
        """绑定 manager 及其受保护存储；构造不创建目录、复制文件或调用模型。"""
        self.manager = manager  # 唯一执行调度器，负责后台任务、取消和收尾。
        self.store = SessionStore(manager.runs_root)  # 会话线性关系与请求幂等。
        self.submission_digests: dict[tuple[UUID, UUID], str] = {}  # 每个会话请求独立保留摘要，避免并行准备串线。

    def _base_config(self, parent: 'RunHistory') -> RunConfig:
        """沿用前轮用户选择；宿主换组合时仅保留仍可用的基础工具和读取能力，显式新请求另行校验。"""
        host = self.manager.run_config
        origin = parent.manifest.origin
        if origin is not None and origin.kind == "project":
            preset = next((item for item in self.manager.catalog.project_presets() if item.id == origin.preset_id), None)
            host = project_config(host, preset)
        previous = parent.manifest.config
        plan = resolve(host)
        if parent.manifest.composition.get("fingerprint") == plan.snapshot()["fingerprint"]:
            return previous
        available = {row["id"] for row in tool_catalog(host)}
        tools = [name for name in previous.tools if name in available]
        updates = {"plugins": host.plugins, "tools": tools or list(host.tools)}
        if not plan.contributions("tool_sources").get("mcp"):
            updates["mcp_tools"] = []
        if "read_context" not in plan.contributions("tools"):
            updates["context"] = previous.context.model_copy(update={"compression": host.context.compression})
        return previous.model_copy(update=updates)

    def resolve_models(self, parent: 'RunHistory', request: FollowupRequest) -> RunConfig:
        """返回本次入队应冻结的模型配置。parent 是可信父轮，request 是用户续轮提交。

        没有选模字段时继承原端点。显式选择使用当前目录，必须核对页面见到的所有目标连接版本；
        未重新选择的角色继续绑定父轮端点。中断恢复只使用父轮快照，冲突时在入队前拒绝。
        """
        previous = self._base_config(parent)
        patch = request.config.model_dump(include={"provider", "requested_model", "role_models"}, exclude_none=True)
        config = previous
        if patch:
            if parent.interrupted or (parent.result is not None and parent.result.planning.pending is not None):
                # 计划待处理时输入普通文字也会被解释成回答或修改意见。
                raise SessionError("session_model_locked", "请先用原模型完成中断恢复或处理当前计划，再在普通消息中切换模型。")
            if request.model_versions is None:
                raise SessionError("model_provider_changed", "切换模型需要确认目标连接版本，请刷新后重新提交。")
            # 只换主模型时，独立角色仍绑定原地址；只换角色时，也不能让主模型跟随被编辑的新地址。
            inherited = {item.provider for item in previous.role_models.values()} if "role_models" not in patch else set()
            if "requested_model" not in patch and previous.provider is not None:
                inherited.add(previous.provider)
            self.manager.check_model_versions({key: previous.custom_providers[key].version for key in inherited})
            candidate = load_config(overrides={**previous.model_dump(), **patch, "custom_providers": self.manager.run_config.custom_providers})
            config = candidate.inherit_generation(previous, self.manager.run_config).freeze_models()
        versions = config.model_versions()
        self.manager.check_model_versions(versions)
        if request.model_versions is not None and request.model_versions != versions:
            raise SessionError("model_provider_changed", "所选模型的连接版本已变化，请刷新后重新提交。")
        return config

    def _origin(self, history: 'RunHistory') -> RunOrigin:
        """核对history的固定宿主来源并返回；缺失或登记变化时抛SessionError，无副作用。"""
        origin = history.manifest.origin
        if origin is None:
            raise SessionError('continuation_source_missing', '运行记录缺少明确的工作区来源。')
        presets = self.manager.catalog.project_presets() if origin.kind == 'project' else self.manager.catalog.workspace_presets()
        preset = next((item for item in presets if item.id == origin.preset_id), None)
        if preset is None or preset.path.resolve() != origin.registered_path.resolve():
            raise SessionError('continuation_source_changed', '宿主工作区登记与前轮来源不一致，请核对配置。')
        return origin

    def _ready(self, history: 'RunHistory') -> RunOrigin:
        """核对可信终态或完整中断前缀并返回来源；当前代码内容在提交准备时核验。"""
        interrupted = history.result is None and history.interrupted
        if history.warnings or (history.result is None and not interrupted):
            raise SessionError('continuation_unverified', '前轮事件无法完整核对，不能直接继续。')
        if (not interrupted and history.result.cleanup_status not in ('not_needed', 'complete')
                and not ControlStore(self.manager.runs_root).reviewed(history)):
            raise SessionError('continuation_cleanup', '请先核对前轮进程与工作区，确认清理后才能继续。')
        return self.check_source(history)

    def check_source(self, history: 'RunHistory') -> RunOrigin:
        """核验 history 消息配对和来源；返回固定来源，复核和续轮共用同样的目录限制。"""
        interrupted = history.result is None and history.interrupted
        history_messages(history, allow_interrupted=interrupted)
        origin = self._origin(history)
        if origin.execution_mode == 'local':
            try:
                self.manager.local_changes.verify(origin, history.manifest.task.workspace)
            except SnapshotError as error:
                raise SessionError(error.code, error.message) from None
            return origin
        if origin.kind == 'project':
            review = self.manager.projects.get(history.manifest.run_id)
            if review is None or (not interrupted and (review.snapshot_status != 'ready' or not review.patch_available)):
                raise SessionError('project_snapshot_required', '前轮代码快照尚未完整可用，不能继续。')
            if review.status == 'discarded':
                raise SessionError('project_already_decided', '最新一轮工作树已经丢弃，不能继续修改。')
        return origin

    def view(self, run_id: UUID) -> ConversationView:
        """只读加载 run_id 所属线性会话与可继续条件，不访问模型或重新捕获代码。"""
        current = self.manager.get_run(run_id)
        session_id = current.session_id or run_id
        record = self.store.read(session_id)
        if run_id not in record.run_ids:
            raise SessionError('session_unreadable', '本轮与会话关联不一致，请检查运行记录。')
        turns: list[ConversationTurn] = []
        latest_history = None
        source = None  # 根运行缺失时不从后续工作树猜测项目来源。
        blocked = None
        for index, identifier in enumerate(record.run_ids):
            expected_parent = record.run_ids[index - 1] if index else None
            ordinal = index + 1
            intent = next((item for item in record.requests.values() if item.run_id == identifier), None)
            try:
                history = self.manager._read_history(identifier)
                manifest = history.manifest
                if index == 0:
                    source = self.manager.conversation_index.source_for(history)
                if (
                    manifest.parent_run_id != expected_parent
                    or (manifest.session_id or identifier) != session_id
                    or manifest.turn_index != ordinal
                ):
                    raise SessionError('session_unreadable', '会话运行顺序与用户轮次不一致。')
                view = self.manager.get_run(identifier)
                turn = ConversationTurn(
                    run_id=identifier, parent_run_id=expected_parent, turn_index=ordinal,
                    prompt=view.prompt, final_answer=view.result.final_answer,
                    execution_status=view.result.execution_status,
                    stop_reason=view.result.stop_reason,
                    validation_status=view.result.validation_status,
                    created_at=view.created_at, interrupted=view.interrupted,
                    delivery=_delivery(view),
                    file_references=[item.reference() for item in manifest.task.file_references],
                    recovery_source_id=manifest.crash_resume.source_run_id if manifest.crash_resume else None,
                )
                if identifier == record.run_ids[-1]:
                    latest_history = history
            except StorageError:
                if intent is not None and intent.parent_run_id != expected_parent:
                    raise SessionError('session_unreadable', '准备遗留请求与会话执行顺序不一致。') from None
                turn = ConversationTurn(
                    run_id=identifier, parent_run_id=expected_parent, turn_index=ordinal,
                    prompt=intent.prompt if intent else '运行记录不可用', interrupted=True,
                )
                blocked = SessionError('continuation_unverified', '已登记的后续运行尚无可信记录，请核对准备状态；不会自动重放。')
            turns.append(turn)
        active = self.manager.active_for_session(str(session_id))
        busy = active.manifest.run_id if active else None
        preparing = any(key[0] == session_id for key in self.manager._submissions)
        if busy is not None or preparing:
            blocked = SessionError('run_busy', '已有任务正在准备、运行或保存快照，请等待完成或取消。')
        elif any(item.state == 'preparing' for item in record.requests.values()):
            blocked = SessionError('request_uncertain', '上次追加准备尚未确认，请核对本地状态；不会自动重新执行。')
        elif blocked is None and latest_history is not None:
            job = self.manager.jobs.interrupted_job(str(latest_history.manifest.run_id)) if latest_history.interrupted else None
            if job is not None:
                blocked = SessionError("interrupted_job_pending", "请先在运行队列继续或核对中断作业。")
            else:
                try:
                    self._ready(latest_history)
                except (SessionError, SnapshotError, ProjectError) as error:
                    blocked = SessionError(error.code, error.message)
        management = self.manager.management.view(str(session_id))
        if management.state != "active":
            blocked = SessionError("conversation_inactive", "请先恢复会话，再继续发送或处理计划。")
        return ConversationView(title=management.title, management=management, source=source, session_id=session_id, latest_run_id=record.run_ids[-1], turns=turns, can_continue=blocked is None and latest_history is not None, blocked_code=blocked.code if blocked else None, blocked_reason=blocked.message if blocked else None, active_run_ids=[busy] if busy is not None else [], continuation_notice='前轮中断。可直接发送“继续”，继承已保存记录和当前代码；结果不明的工具需要先核对，本轮重新测试。' if blocked is None and latest_history is not None and latest_history.interrupted else None)

    async def submit(self, parent_id: UUID, request: FollowupRequest, *, run_id: UUID, job_id: str, memory_policy: dict, file_references: list[ProjectFileSnapshot], crash_source: dict | None = None):
        """准备已接纳的续轮并返回运行视图。crash_source 仅由已接管资源的队列提供。"""
        parent = self.manager._read_history(parent_id)
        session_id = parent.manifest.session_id or parent_id
        self.manager.management.require_active(str(session_id))
        digest = payload_digest({'parent_run_id': str(parent_id), **request.model_dump(mode='json', exclude={'request_id'})})
        key = (session_id, request.request_id)
        preparation = self.manager._submissions.get(key)
        if preparation is not None and not preparation.done():
            if self.submission_digests.get(key) != digest:
                raise SessionError('request_conflict', '该请求编号已用于不同内容。')
            return await asyncio.shield(preparation)
        intent = self.store.lookup(session_id, request.request_id, digest)
        if intent is not None:
            if intent.state == 'committed':
                try:
                    return self.manager.get_run(intent.run_id)
                except Exception:
                    raise SessionError('request_uncertain', '原请求已接纳但记录尚未完整建立，请核对；不会重复执行。') from None
            if intent.state == 'failed':
                raise SessionError(intent.error_code or 'request_failed', intent.error_message or '原请求准备失败，请核对后重新提交。')
            if preparation is not None:
                return await asyncio.shield(preparation)
            raise SessionError('request_uncertain', '原追加请求准备状态尚未确认，不会自动重放。')
        if self.manager._closing:
            raise SessionError('service_closing', '本地服务正在关闭。')
        if self.manager.active_for_session(str(session_id)) is not None or any(item[0] == session_id for item in self.manager._submissions):
            raise SessionError('run_busy', '当前会话正在准备或运行，请等待完成或取消。')
        task = asyncio.create_task(self._start(parent_id, session_id, request, digest, run_id, job_id, memory_policy, file_references, crash_source), name='harness-followup-prepare')
        self.manager._submissions[key] = task
        self.submission_digests[key] = digest

        def observe(task: asyncio.Task) -> None:
            """取回准备异常供断开连接的请求收尾；正常返回值仍由 shield 原样交付。"""
            self.manager._submissions.pop(key, None)
            self.submission_digests.pop(key, None)
            if not task.cancelled():
                task.exception()
        task.add_done_callback(observe)
        return await asyncio.shield(task)

    async def _start(self, parent_id: UUID, session_id: UUID, request: FollowupRequest, digest: str, identifier: UUID, owner: str, memory_policy: dict, file_references: list[ProjectFileSnapshot], crash_source: dict | None = None):
        """核验父轮归属并准备新段。crash_source 非空时重核已接管的工作树及原预算。"""
        async with self.manager._lock:
            if self.manager._closing:
                raise SessionError('service_closing', '本地服务正在关闭。')
            if self.manager.active_for_session(str(session_id)) is not None:
                raise SessionError('run_busy', '当前会话仍在运行。')
            parent = self.manager._read_history(parent_id)
            if self.store.read(session_id).run_ids[-1] != parent_id:
                raise SessionError('session_stale_parent', '只能从会话最新一轮继续，请先打开最新运行。')
            origin = self._ready(parent)
            crash_resume = None
            if crash_source is not None:
                crash_resume, revision = self.manager.jobs.recovery.checkpoint(crash_source)
                if revision != self.manager.jobs.get(owner)["recovery_revision"]:
                    raise SessionError("recovery_stale", "恢复证据已变化，未开始接续。")
            resume = None
            execution_resume = None
            if request.resume or (parent.result is not None and parent.result.stop_reason == "user_paused"):
                control = ControlStore(self.manager.runs_root).get(str(parent_id))
                if not request.resume or control is None or control["status"] != "paused" or parent.result is None or parent.result.stop_reason != "user_paused":
                    raise SessionError("execution_resume_required", "请使用恢复暂停入口接续，原预算不会重置。")
                checkpoint = dict(control["checkpoint"])
                checkpoint["source_run_id"] = UUID(checkpoint["source_run_id"])
                execution_resume = ExecutionResume.model_validate(checkpoint)
                info = parent.manifest.task.workspace.stat()
                if execution_resume.workspace_identity != [info.st_dev, info.st_ino]:
                    raise SessionError("workspace_changed", "暂停后的目录身份已变化，不能恢复。")
            pending = parent.result.permissions.pending if request.action_decision is not None and parent.result is not None else PermissionStore(self.manager.runs_root).waiting(parent)
            if request.action_decision is not None:
                if pending is None or pending["id"] != request.action_decision.action_id:
                    raise SessionError("permission_stale", "当前轮没有匹配的动作审批。")
                try:
                    PermissionStore(self.manager.runs_root).validate(request.action_decision, str(parent_id), request_id=str(request.request_id))
                except TaskError as error:
                    raise SessionError(error.code, error.message) from None
                previous = parent.result.permissions
                resume = PermissionResume(action_id=pending["id"], decision=request.action_decision.action,
                    spent_model_turns=previous.spent_model_turns + parent.result.model_turns,
                    spent_tool_calls=previous.spent_tool_calls + parent.result.tool_calls,
                    spent_seconds=previous.spent_seconds + parent.result.active_duration_seconds,
                    spent_usage={key: previous.spent_usage.get(key, 0) + getattr(parent.result.usage, key) for key in ("prompt_tokens", "completion_tokens", "total_tokens")},
                    spent_usage_complete=previous.spent_usage_complete and parent.result.usage_complete,
                    repair_attempts=parent.result.repair_attempts,
                    delegation_used=bool(parent.result.subagents) or bool(parent.manifest.permission_resume and parent.manifest.permission_resume.delegation_used),
                    child_parent_id=pending.get("child_parent_id"), child_run_id=pending.get("child_run_id"))
            elif pending is not None:
                raise SessionError("permission_pending", "请先处理当前动作审批，普通消息不会批准动作。")
            try:
                planning = continue_planning(planning_from_history(parent), request.decision, request.prompt.strip(),
                                             parent.manifest.task.workspace, request.mode)
            except PlanningError as error:
                raise SessionError(error.code, error.message) from None
            interrupted = parent.result is None and parent.interrupted
            inherited = history_messages(parent, allow_interrupted=interrupted,
                                         recovered=crash_resume.tool_results if crash_resume else None)
            merged = self._base_config(parent).model_dump(mode='python')
            # 宿主系统规则重新生成；网页可编辑部分默认沿用前轮，覆盖仍严格校验。
            merged['system_prompt'] = self.manager.run_config.system_prompt
            merged['planning_policy'] = self.manager.run_config.planning_policy  # 权限策略始终取当前宿主，旧轮配置不能绕过强制规划。
            merged['permission_policy'] = self.manager.run_config.permission_policy.model_dump()  # 宿主收紧立即应用于接续，不能从旧轮继承放宽。
            merged['hooks'] = self.manager.run_config.hooks.model_dump()  # 后续运行统一读取当前宿主扩展策略，旧轮只保留阅读快照。
            merged['skill_roots'] = list(self.manager.run_config.skill_roots)  # 技能来源使用当前宿主登记，选择默认沿用前轮。
            patch = request.config.model_dump(exclude_none=True, exclude_unset=True)
            if (request.issue and request.issue.verification_mode == "strict" and parent.manifest.task.issue_workflow
                    and "auto_repair" not in patch):
                # 提升到严格验收后不再使用普通模式的默认选测与返修开关。逐项返修依照项目授权。
                merged["auto_repair"] = False
            for section in ('limits', 'context', 'memory'):
                if section in patch:
                    merged[section] = {**merged[section], **patch.pop(section)}
            merged.update(patch)
            if memory_policy is not None:
                merged["memory"] = memory_policy
            try:
                if crash_resume is None:
                    # 主模型、角色及凭据来源已在入队时绑定，出队时验证当前端点仍匹配。
                    merged.update(self.manager.jobs.get(owner)["model_config"])
                config = parent.manifest.config if crash_resume is not None else load_config(overrides=merged)
                self.manager.jobs.check_composition(self.manager.jobs.get(owner)["composition"], config)
                if crash_resume is not None or requires_original_composition(request):
                    self.manager.jobs.check_composition(parent.manifest.composition, config)
                self.manager.check_model_versions(config.model_versions())
                if (resume is not None or execution_resume is not None) and config.limits != parent.manifest.config.limits:
                    raise SessionError("permission_stale", "动作审批接续不能修改原预算，请先处理等待再提交新要求。")
                if config.planning_policy == "required" and not (planning.plans and planning.plans[-1].status == "approved"):
                    planning.phase, planning.reason = "planning", "宿主要求先批准计划"
                prompt = request.prompt.strip()
                if not prompt:
                    raise SessionError('invalid_prompt', '追加要求不能为空白。')
                # 历史输入随既有消息继承，当前轮展示与提交只携带本次显式选择的引用。
                task = parent.manifest.task.model_copy(update={'prompt': prompt, 'file_references': file_references})
                task = attach_issue(task, self.manager.jobs.get(owner))
                check_reference_budget(task, config.context.max_input_bytes)
                manifest = RunManifest(run_id=identifier, session_id=session_id, parent_run_id=parent_id, turn_index=parent.manifest.turn_index + 1, task=task, config=config, origin=origin, automation=parent.manifest.automation, planning=planning, human_decision=request.decision, permission_resume=resume, execution_resume=execution_resume, crash_resume=crash_resume, history_source=HistorySource(last_seq=parent.events[-1].seq, messages_sha256=payload_digest(inherited), interrupted=interrupted))
                api_key = self.manager.api_key(config)
                validate_execution(manifest, api_key)
            except (ConfigurationError, ValidationError) as error:
                raise SessionError('invalid_run', str(error) if isinstance(error, ConfigurationError) else '追加任务配置无效。') from None
            self.store.begin(session_id, request.request_id, parent_id, identifier, digest, prompt)
            try:
                sources = self.manager.catalog.project_presets() if origin.kind == 'project' else self.manager.catalog.workspace_presets()
                current_source = next(item for item in sources if item.id == origin.preset_id)
                if origin.execution_mode == 'local':
                    root = self.manager.local_changes.verify(origin, parent.manifest.task.workspace)
                    if origin.kind == 'project':
                        preset = next(item for item in self.manager.catalog.project_presets() if item.id == origin.preset_id)
                        await asyncio.to_thread(self.manager.projects.inspect, preset)
                        verifier = self.manager.project_verifier(preset, root)
                    else:
                        verifier_path = None
                        if origin.verifier_id is not None:
                            selected = next((item for item in self.manager.web_config.verifiers if item.id == origin.verifier_id), None)
                            if selected is None:
                                raise SessionError('continuation_verifier_missing', '前轮验收预设已移除，请核对宿主配置。')
                            verifier_path = selected.path
                        verifier = prepare_task(prompt, root, verifier_path, config.limits.verifier_timeout_seconds, python_paths=current_source.python_paths, python_executable=current_source.python_executable).verifier
                else:  # 来源模型保证隔离执行只能属于 Git 项目。
                    preset = next(item for item in self.manager.catalog.project_presets() if item.id == origin.preset_id)
                    def prepare_project():
                        """复用会话工作树；中断源仅在明确提交时固定证据，不重放旧补丁。"""
                        if crash_source is not None:
                            checkpoint, current_revision = self.manager.jobs.recovery.checkpoint(crash_source, clean=True)
                            if checkpoint != crash_resume or current_revision != revision:
                                raise SessionError("recovery_stale", "保存工作树前恢复证据已变化。")
                        if interrupted:
                            self.manager.projects.capture(parent_id)
                        return self.manager.projects.prepare_turn(preset, parent_id, identifier)
                    preparation = asyncio.create_task(asyncio.to_thread(prepare_project))
                    try:
                        review = await asyncio.shield(preparation)
                    except asyncio.CancelledError:
                        await asyncio.shield(preparation)
                        raise
                    root = Path(review.worktree)
                    verifier = self.manager.project_verifier(preset, root)
                execution = prepare_python_execution(root, current_source.python_paths, python_executable=current_source.python_executable)
                task = task.model_copy(update={'workspace': root, 'verifier': verifier, 'python_execution': execution})
                if task.issue:
                    from agent_harness.issues.discovery import discover
                    # 同一缺陷的后续修改不能通过修改项目配置来替换已冻结的自动回归入口。
                    if task.issue.verification_mode == "strict":
                        task = task.model_copy(update={"issue_workflow": None, "issue_build": None})
                    elif (parent.manifest.task.issue_workflow and parent.manifest.task.issue_workflow.source != "registered"
                          and parent.manifest.task.issue.environment_digest == task.issue.environment_digest and verifier is None):
                        task = task.model_copy(update={"verifier": parent.manifest.task.verifier})
                    else:
                        task = await asyncio.to_thread(discover, task, config, preset.issue_repeat_limit)
                manifest = manifest.model_copy(update={'task': task})
                validate_auto_repair(manifest)
                from agent_harness.web.service import WebServiceError
                try:
                    self.manager.check_model_versions(config.model_versions())
                except WebServiceError as error:
                    raise SessionError(error.code, error.message) from None
                self.manager.jobs.guard_launch(self.manager.jobs.get(owner))
                self.store.commit(session_id, request.request_id)
                return await self.manager._launch(manifest, api_key, owner)
            except (SessionError, TaskError, SnapshotError, ProjectError, ConfigurationError, StorageError, ValidationError, PythonExecutionError, OSError) as error:
                code = error.code if isinstance(error, (SessionError, TaskError, SnapshotError, ProjectError)) else 'followup_prepare_failed'
                message = error.message if isinstance(error, (SessionError, TaskError, SnapshotError, ProjectError)) else str(error) if isinstance(error, (ConfigurationError, PythonExecutionError)) else '后续运行准备失败，已有父结果保持不变。'
                self.store.fail(session_id, request.request_id, code, message, rollback_unstarted=True)
                if not (self.manager.runs_root / str(identifier) / 'run.json').exists() and self.manager.projects.get(identifier) is not None:
                    try:
                        await asyncio.to_thread(self.manager.projects.abandon_turn, identifier)
                    except (ProjectError, OSError):
                        message += ' 新建工作树保留供核对。'
                raise SessionError(code, message) from None
