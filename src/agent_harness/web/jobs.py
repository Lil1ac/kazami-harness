"""单机作业接纳与持久排队；只调度现有 Runner，不把工作项拆成独立运行。"""

import asyncio
import json
from pathlib import Path
from uuid import UUID, uuid4

from pydantic import Field, ValidationError

from agent_harness.schemas import ContextPolicy, DataModel, ProjectFileSnapshot
from agent_harness.storage.sessions import payload_digest, SessionError
from agent_harness.storage.runs import RunStore, StorageError
from agent_harness.work.tasks import WorkStore, TaskError, ExecutionLease, encode, now
from agent_harness.web.schemas import CreateRunRequest, FollowupRequest
from agent_harness.web.conversations import requires_original_composition
from agent_harness.composition import check_snapshot, resolve
from agent_harness.kernel import CompositionError
from agent_harness.web.file_references import FileReferenceSource, check_reference_budget
from agent_harness.config import load_config, prepare_task, ConfigurationError
from agent_harness.projects import ProjectError
from agent_harness.schemas import RunConfig, RunManifest
from agent_harness.runtime.runner import validate_execution, validate_auto_repair
from agent_harness.runtime.control import ControlStore
from agent_harness.work.planning import continue_planning, planning_from_history
from agent_harness.execution.python import prepare_python_execution, PythonExecutionError
from agent_harness.permissions.store import PermissionStore
from agent_harness.execution.scheduling import resources, host_limits
from agent_harness.web.recovery import CrashRecovery
from agent_harness.web.project_catalog import project_config
from agent_harness.web.issues import freeze_issue


def directory_identity(path: Path) -> list[int]:
    """返回已由宿主核对归属的 path 目录身份；允许会话工作树，替换/链接抛 TaskError。"""
    try:
        if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_dir() or path.is_symlink() or path.is_junction():
            raise OSError
        stat = path.stat()
        return [stat.st_dev, stat.st_ino]
    except OSError:
        raise TaskError("workspace_changed", "排队目录不可用或已被替换，请核对后重新打开。") from None


def source_policy(source) -> dict:
    """固定宿主登记 source 的解释器、源码范围及公开测试设置，返回可比较快照，不含密钥。"""
    return {"python_executable": source.python_executable, "python_paths": source.python_paths,
            "test_argv": getattr(source, "test_argv", []), "test_timeout_seconds": getattr(source, "test_timeout_seconds", None),
            "issue_commands_digest": payload_digest(getattr(source, "issue_argv", {})),
            "search_provider": getattr(source, "search_provider", None)}


class JobRequest(DataModel):
    """统一接纳请求；parent_run_id 非空时按续轮核验，首次请求使用 create。"""

    request_id: UUID = Field(strict=False)  # 客户端重试必须保留的唯一编号。
    create: CreateRunRequest | None = None  # 首次运行参数；与 followup 二选一。
    parent_run_id: UUID | None = Field(default=None, strict=False)  # 续轮绑定的最新父记录，HTTP 使用 UUID 文本。
    followup: FollowupRequest | None = None  # 用户回答、决定或普通接续。


class JobQueue:
    """宿主唯一队列；排队状态和请求内容事务保存，失联运行需要人工核对。"""

    def __init__(self, manager):
        """绑定 manager；构造不恢复执行，已有队列默认暂停等待用户明确恢复。"""
        self.manager = manager  # 复用现有工作区准备、会话和 Runner。
        self.store = manager.management.store  # 会话、任务与队列共用事务，避免删除与接纳竞态。
        self.worker: asyncio.Task | None = None  # 唯一宿主调度循环，实际执行各有独立任务。
        self.executing: dict[str, asyncio.Task] = {}  # 已认领作业的执行句柄，单项取消不影响其他项目。
        self.wake = asyncio.Event()  # 新请求、资源释放或人工核对后唤醒调度。
        self.auto_resume = self.settings()  # 启动时只自动调度已授权且尚未开始的请求。
        # 已经终止的待核对作业由资源租约单独阻塞；没有遗留活动或排队任务时，
        # 复核后的首条新消息无需再去后台手动恢复空队列。
        self.paused = not self.auto_resume and any(job["status"] in {"queued", "preparing", "running"} for job in self.list())
        self.closed = False  # 正在退出时停止出队。
        self._ready: dict[str, asyncio.Event] = {}  # 新提交首项建立 Run 前的响应同步。
        self.recovery = CrashRecovery(self)  # 中断核对和接续仍占用现有调度槽及资源。
        self.reconcile()

    def settings(self) -> bool:
        """返回持久的启动后继续队列偏好；没有记录默认 False，不写入或启动工作。"""
        if not self.store.path.exists():
            return False
        with self.store.transaction() as db:
            row = db.execute("SELECT body FROM scheduler_settings WHERE id='queue'").fetchone()
        return bool(json.loads(row[0])["resume_on_start"]) if row else False

    def configure(self, resume_on_start: bool) -> dict:
        """保存 resume_on_start 明确选择并返回调度快照；不解除当前暂停或批准任何旧动作。"""
        with self.store.transaction() as db:
            db.execute("INSERT OR REPLACE INTO scheduler_settings VALUES ('queue',?)", (encode({"resume_on_start": resume_on_start}),))
            self.store.event(db, "scheduler", {"type": "scheduler_settings", "resume_on_start": resume_on_start})
        self.auto_resume = resume_on_start
        return self.snapshot()

    def snapshot(self) -> dict:
        """返回宿主容量、活动作业和启动恢复设置；只观察，不修改租约或恢复未知执行。"""
        return {"max_concurrent_runs": self.manager.coordinator.maximum,
                "active_jobs": list(self.manager.coordinator.owned),
                "resume_on_start": self.auto_resume, "paused": self.paused,
                "model_limit": self.manager.web_config.max_model_requests,
                "process_limit": self.manager.web_config.max_processes}

    def scope(self, job: dict) -> dict:
        """按 job 实际来源计算资源；集成额外占来源仓库和内部串行通道，避免共享集成控制器串线。"""
        if job.get("kind") == "memory_consolidation":
            if self.manager.memory_jobs is None:
                raise TaskError("plugin_unavailable", "当前宿主未启用登记此作业的项目记忆插件。")
            return self.manager.memory_jobs.scope(job)
        paths = [Path(job["source_path"])]
        if job.get("kind") == "integration":
            history = self.manager._read_history(UUID(job["run_id"]))
            paths.append(history.manifest.origin.registered_path if history.manifest.origin else history.manifest.task.workspace)
        scope = resources(paths, self.manager.web_config.serial_resource_groups)
        if job.get("kind") == "integration":
            scope["groups"].append("__integration_engine__")
        return scope

    def list(self) -> list[dict]:
        """返回按接纳时间排序的作业副本；不启动执行，最多展示最近五百项。"""
        if not self.store.path.exists():
            return []
        with self.store.transaction() as db:
            rows = db.execute("SELECT body FROM jobs WHERE id IN (SELECT id FROM jobs ORDER BY rowid DESC LIMIT 500) OR json_extract(body,'$.status') IN ('queued','preparing','running','needs_review') ORDER BY rowid DESC").fetchall()
        return [json.loads(row[0]) for row in rows]

    def get(self, identifier: str) -> dict:
        """读取 identifier 作业；不存在抛 TaskError，不回显内部请求载荷。"""
        with self.store.transaction() as db:
            row = db.execute("SELECT body FROM jobs WHERE id=?", (identifier,)).fetchone()
        if row is None:
            raise TaskError("job_not_found", "后台作业不存在。")
        return json.loads(row[0])

    def public(self, job: dict, db=None) -> dict:
        """返回 job 可展示字段；排除固定内部提交参数，保留归属、结果和错误。"""
        value = {key: value for key, value in job.items() if key not in {"payload", "digest", "memory_policy", "resources", "automation_stop_requested", "model_versions", "model_config", "composition",
                 "memory_draft", "memory_config", "memory_run_ids", "memory_scope", "memory_cutoff",
                 "recovery_observed_at", "recovery_revision", "recovery_phase", "stop_requested"}}
        if job.get("guidance"):
            # 面向列表仅公开版本身份；私有快照保留在入队记录和运行清单中。
            value["guidance"] = {k: job["guidance"][k] for k in ("epoch", "digest", "evolution")}
        if job.get("kind") == "memory_consolidation":
            result = job.get("memory_draft") or {}
            value.update(memory_state=job.get("memory_review_state") or result.get("state", job["status"]), memory_usage=result.get("usage", {}),
                         memory_usage_complete=result.get("usage_complete", True))
        if job.get("waiting_action_id"):
            value["approval_status"] = PermissionStore(self.manager.runs_root).get(job["waiting_action_id"], db)["status"]
        session = job.get("session_id")
        if session:
            record = self.manager.management.stored(session, db)
            if record is None:
                # 未人工整理的续轮也使用首条需求标题，不能把本轮输入当成会话名。
                from agent_harness.web.conversation_management import ConversationError
                try:
                    record = self.manager.management.record(session, db)
                except ConversationError as error:
                    if error.code != "conversation_not_found":
                        raise
                    # 首轮尚在排队准备、尚无Run时，只展示接纳时固定的作业输入。
            if record:
                if record["state"] in {"trashed", "purging", "purged"}:
                    return {key: value for key, value in {**value, "title": "已删除对话", "project_id": "", "project_label": "已删除对话", "assigned_project": None, "source_path": None, "error": None}.items() if key not in {"source_policy", "workspace_identity"}}
                value.update(conversation_title=record["title_override"] or record["default_title"], assigned_project=self.manager.management.project(record))
        # 工单和作业在同一事务接纳。即使还未创建运行，也能凭权威编号返回工单跟进。
        if issue := job.get("payload", {}).get("issue_snapshot"):
            value["issue_id"] = issue["id"]
        elif job.get("kind") == "issue_validation":
            value["issue_id"] = job["payload"]["issue_id"]
        return value

    def save(self, job: dict, db=None) -> None:
        """原子保存 job 并提交状态事件。db 为 None 时自建事务，非空时复用调用者事务。"""
        if db is None:
            with self.store.transaction() as connection:
                self.save(job, connection)
            return
        existing = db.execute("SELECT body FROM jobs WHERE id=?", (job["id"],)).fetchone()
        if existing is None and getattr(self.manager, "worker", None):
            job.update(worker_id=self.manager.worker.name, sandbox_image=self.manager.worker.sandbox.image)
        if existing is not None and json.loads(existing[0]).get("stop_requested"):
            job["stop_requested"] = True  # 持久停止意图不能被正在收尾的内存副本覆盖。
        if job.get("kind") == "evaluation" and job["status"] in {"cancelled", "failed", "needs_review"}:
            self.manager.lab.reconcile(db, job)
        if job["status"] in {"failed", "completed", "waiting_input", "needs_review", "cancelled"} and hasattr(self.manager, "forge"):
            self.manager.forge.notify_run(db, job)
        if job.get("kind") == "issue_validation" and job["status"] in {"cancelled", "failed", "needs_review"}:
            self.manager.issues.save_failure(db, job)
        db.execute("INSERT OR REPLACE INTO jobs VALUES (?,?)", (job["id"], encode(job)))
        self.store.event(db, job.get("session_id") or job["id"], {"type": "job_updated", "job": self.public(job, db)})

    def mark_stop(self, identifier: str) -> None:
        """在向活动作业发取消前保存用户或服务的停止意图，避免崩溃后继续已停止的任务。"""
        with self.store.transaction() as db:
            row = db.execute("SELECT body FROM jobs WHERE id=?", (identifier,)).fetchone()
            if row is not None:
                job = json.loads(row[0])
                job["stop_requested"] = True
                self.save(job, db)

    def interrupted_job(self, run_id: str) -> dict | None:
        """返回 run_id 的中断作业，供会话与运行详情展示。缺少记录时返回 None。"""
        if not self.store.path.exists():
            return None
        with self.store.transaction() as db:
            row = db.execute("SELECT body FROM jobs WHERE json_extract(body,'$.run_id')=? AND "
                             "json_extract(body,'$.status') IN ('needs_review','interrupted') LIMIT 1", (run_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def reconcile(self, pause_on_busy: bool = True) -> None:
        """无其他宿主时核对遗留归属；pause_on_busy 默认暂停，调度探测传 False 不改用户暂停选择。"""
        if not any(job["status"] in {"preparing", "running", "needs_review"} for job in self.list()) and not PermissionStore(self.manager.runs_root).has_executing() and not self.manager.integrations.has_orphans() and not self.manager.coordinator.records():
            return
        lease = ExecutionLease(self.manager.runs_root)
        try:
            lease.acquire()
        except TaskError:
            if pause_on_busy:
                self.paused = True
            return
        try:
            self._reconcile_unowned()
            with self.store.transaction() as db:
                self.manager.coordinator.reconcile(db)
                for record in self.manager.coordinator.records(db):
                    exists = db.execute("SELECT 1 FROM jobs WHERE id=?", (record["id"],)).fetchone()
                    if exists is None and record["status"] == "unknown":
                        job = {"id": record["id"], "run_id": record.get("run_id") or record["id"], "session_id": record["session_id"],
                               "status": "needs_review", "title": "中断的本机执行", "project_id": "", "project_label": "本机执行",
                               "source_path": record["resources"]["paths"][0], "resources": record["resources"], "created_at": now(),
                               "execution_status": "failed", "validation_status": "unverified", "error": "执行结果无法确认，请先核对进程和工作区。"}
                        db.execute("INSERT INTO jobs VALUES (?,?)", (job["id"], encode(job)))
                        self.store.event(db, record["session_id"] or record["id"], {"type": "job_updated", "job": {key: value for key, value in job.items() if key != "resources"}})
            self.manager.integrations.reconcile_orphans()
            PermissionStore(self.manager.runs_root).reconcile()
        finally:
            lease.release()

    def _reconcile_unowned(self) -> None:
        """启动时将已领作业与 RunStore 核对；无可信终态标待核对，不调用模型或旧工具。"""
        for job in self.list():
            if job["status"] not in {"preparing", "running"}:
                continue
            if job.get("recovery_phase") == "claimed" and self._restore_unstarted_recovery(job):
                continue
            if job.get("kind") == "evaluation":
                job.update(status="failed", error_code="evaluation_interrupted", error="宿主中断，请在实验中核对。", finished_at=now())
                self.save(job)
                continue
            if job.get("kind") == "forge":
                job.update(status="failed", error_code="forge_interrupted",
                           error="远端作业中断，请在工单中核对发布回执或重新同步。", finished_at=now())
                self.save(job)
                continue
            if job.get("kind") == "issue_validation":
                job.update(status="needs_review", error="宿主中断，检查进程及已留存回执需要核对，未自动重放。",
                           error_code="issue_interrupted")
                self.save(job)
                continue
            if job.get("kind") == "integration":
                self.manager.integrations.reconcile_job(job)
                self.save(job)
                continue
            if job.get("kind") == "memory_consolidation":
                if self.manager.memory_jobs is None:
                    job.update(status="needs_review", error="处理上次作业的记忆插件已停用，请核对该作业。")
                else:
                    self.manager.memory_jobs.reconcile(job)
                self.save(job)
                continue
            try:
                history = RunStore.read(self.manager.runs_root, job["run_id"])
                if history.result is not None:
                    self.finish(job, history.result)
                    continue
            except StorageError:
                pass
            job.update(status="needs_review", error="上次执行中断，请先确认进程已停止并核对工作区。")
            self._assess_interruption(job)
            self.save(job)

    def _assess_interruption(self, job: dict) -> None:
        """只为持有完整手动隔离协议的运行提供恢复。损坏记录仍保留原待核对状态。"""
        try:
            history = RunStore.read(self.manager.runs_root, job["run_id"])
        except StorageError:
            return
        if history.manifest.crash_recovery:
            self.recovery.assess(job)

    def _restore_unstarted_recovery(self, job: dict) -> bool:
        """持有宿主锁时退回尚未进入准备的接管，恢复相同请求编号与原未知租约。"""
        source = self.get(job["recovery_from"])
        with self.store.transaction() as db:
            row = db.execute("SELECT body FROM execution_claims WHERE id=?", (job["id"],)).fetchone()
            if row is None or source["recovery"].get("next_job_id") != job["id"]:
                return False
            lease = json.loads(row[0])
            if lease["run_id"] != job["run_id"] or (self.manager.runs_root / job["run_id"]).exists():
                return False
            lease.update(id=source["id"], run_id=source["run_id"], status="unknown")
            db.execute("DELETE FROM execution_claims WHERE id=?", (job["id"],))
            db.execute("INSERT INTO execution_claims VALUES (?,?)", (source["id"], encode(lease)))
            source.update(status="needs_review", recovery={**source["recovery"], "state": "queued"})
            job.pop("recovery_phase")
            job["status"] = "queued"
            self.save(source, db)
            self.save(job, db)
        return True

    async def enqueue(self, request: JobRequest, *, automation: dict | None = None, wait_started: bool = True, ci: dict | None = None,
                      route=None, intake: dict | None = None, repair_authority: str | None = None) -> dict:
        """持久接纳 request 并返回作业，automation 仅宿主注入。工单提交后直接返回绑定回执。

        wait_started 只控制普通会话是否等待准备，默认等到首个可观察状态，传 False 立即返回。

        自动化触发和新作业在同一事务关联；ci 为宿主核对的远端失败证据，HTTP 请求不可指定。
        intake 是已冻结的自动接单意图，只有宿主调度器可提供。
        repair_authority 仅供人工验收后的自动返修，值为接手版本，None 表示不使用这条授权。
        route 是宿主内部的工单投递对象，非空时在绑定作业前于同一事务核对目标并记录回执。
        """
        if self.closed or self.manager._closing:
            raise TaskError("service_closing", "服务正在关闭。")
        if (request.create is None) == (request.followup is None) or (request.followup is not None and request.parent_run_id is None) or (request.create is not None and request.parent_run_id is not None):
            raise TaskError("job_invalid", "首次和追加运行参数必须二选一。")
        if getattr(self.manager, "worker", None):
            self.manager.worker.validate_request(request)
        payload = request.model_dump(mode="json")
        if request.create is not None:
            payload["create"]["config"] = request.create.config.model_dump(mode="json", exclude_none=True, exclude_unset=True)
        elif request.followup is not None:
            payload["followup"]["config"] = request.followup.config.model_dump(mode="json", exclude_none=True, exclude_unset=True)
        identifier, digest = str(request.request_id), payload_digest(payload)
        old = None
        if self.store.path.exists():
            with self.store.transaction() as db:
                old = db.execute("SELECT body FROM jobs WHERE id=?", (identifier,)).fetchone()
        if old:
            value = json.loads(old[0])
            if value["digest"] != digest:
                raise TaskError("request_conflict", "请求编号已用于其他内容。")
            return self.public(value)
        session = None
        if request.followup is not None:
            if request.followup.request_id != request.request_id:
                raise TaskError("request_conflict", "作业和续轮请求编号必须一致。")
            self.manager.get_run(request.parent_run_id)  # 统一不存在与损坏运行的 HTTP 语义。
            parent = self.manager._read_history(request.parent_run_id)
            if parent.result is not None and parent.result.stop_reason == "user_paused" and not request.followup.resume:
                raise TaskError("execution_resume_required", "当前执行已暂停，请使用恢复入口沿用剩余预算。")
            if request.followup.resume and (parent.result is None or parent.result.stop_reason != "user_paused"):
                raise TaskError("execution_not_paused", "只有可信安全暂停的执行可以恢复。")
            session = str(parent.manifest.session_id or request.parent_run_id)
            self.manager.management.require_active(session)
            intent_digest = payload_digest({'parent_run_id': str(request.parent_run_id), **request.followup.model_dump(mode='json', exclude={'request_id'})})
            intent = self.manager.conversations.store.lookup(UUID(session), request.request_id, intent_digest)
            if intent is not None:
                if intent.state == 'failed':
                    raise SessionError(intent.error_code or 'request_failed', intent.error_message or '原请求准备失败，请核对。')
                raise SessionError('request_uncertain', '原请求已登记但作业归属无法核对，不会自动重放。')
            if request.parent_run_id in self.manager.active_run_ids:
                raise TaskError("session_busy", "当前会话仍在执行，请结束后发送。")
            if self.manager.conversations.store.read(UUID(session)).run_ids[-1] != request.parent_run_id:
                raise TaskError("session_stale_parent", "请从最新一轮继续。")
            self.manager.conversations._ready(parent)
            pending = PermissionStore(self.manager.runs_root).waiting(parent)
            if request.followup.action_decision is not None:
                if pending is None or pending["id"] != request.followup.action_decision.action_id:
                    raise TaskError("permission_stale", "只能处理最新一轮实际等待的动作。")
                PermissionStore(self.manager.runs_root).validate(request.followup.action_decision, str(request.parent_run_id))
            elif pending is not None:
                raise TaskError("permission_pending", "请先批准、拒绝或取消当前动作；普通消息不会授予权限。")
            continue_planning(planning_from_history(parent), request.followup.decision, request.followup.prompt, parent.manifest.task.workspace, request.followup.mode)
        # 入队只冻结公开配置及目录身份，项目准备和预算计时留到真正出队。
        if request.create is not None:
            selected = next((item for item in [*self.manager.catalog.project_presets(), *self.manager.catalog.workspace_presets()] if item.id == (request.create.project_id or request.create.workspace_id)), None)
            if selected is None:
                raise TaskError("unknown_workspace", "请选择已登记的项目目录。")
            identity = directory_identity(selected.path)
            source_path = str(selected.path.resolve())
            overrides = self.manager.run_config.model_dump(mode="json", include={"provider", "requested_model", "role_models", "tools", "limits", "context", "memory", "skills", "auto_repair", "permission_mode"})
            patch = payload["create"]["config"]
            standard = request.create.issue and request.create.issue.verification_mode == "standard"
            if standard and patch.get("auto_repair") is None:
                # 仅本次普通修复的公开回归使用自动返修，不授予后续严格验收或 CI 的无人值守权限。
                overrides["auto_repair"] = True
            for section in ("limits", "context", "memory"):
                overrides[section].update(patch.get(section) or {})
            overrides.update({key: value for key, value in patch.items() if key not in {"limits", "context", "memory"} and value is not None})
            payload["create"]["config"] = {**overrides, "memory": {key: overrides["memory"][key] for key in ("use", "capture")}}
            config_data = self.manager.run_config.model_dump(mode="python")
            config_data.update(overrides)
            config = project_config(load_config(overrides=config_data).inherit_generation(self.manager.run_config), selected)
            if automation is not None:
                approved = self.manager.automations.read(automation["rule_id"])["environment"]["config"]
                config = config.inherit_generation(RunConfig.model_validate_json(encode(approved)))
            self.manager.check_model_versions(config.model_versions())
            if request.create.model_versions is not None and request.create.model_versions != config.model_versions():
                raise TaskError("model_provider_changed", "模型连接已变更，请刷新后重新提交。")
            verifier = None
            if request.create.verifier_id is not None:
                verifier = next((item.path for item in self.manager.web_config.verifiers if item.id == request.create.verifier_id), None)
                if verifier is None:
                    raise TaskError("unknown_verifier", "请选择已登记的验收器。")
            task = prepare_task(request.create.prompt, selected.path, verifier, config.limits.verifier_timeout_seconds, python_paths=selected.python_paths, python_executable=selected.python_executable)
            if request.create.issue is not None:
                previous = self.manager.issue_book.initial(request.create, selected)
                issue = freeze_issue(request.create.issue, selected, task.prompt, previous)
                if previous:
                    payload["issue_context"] = self.manager.issue_book.context(previous.id)
                payload["issue_snapshot"] = issue.model_dump(mode="json")
                task = task.model_copy(update={"issue": issue, "issue_context": payload.get("issue_context", "")})
                check_reference_budget(task, config.context.max_input_bytes)
            manifest = RunManifest(run_id=uuid4(), task=task, config=config)
            validate_execution(manifest, self.manager.api_key(config))
            if config.auto_repair and not standard and not getattr(selected, "test_argv", None):
                validate_auto_repair(manifest)
            commit = None  # 原目录不绑定 Git 提交，引用按真实文件版本固定。
            if request.create.execution_mode == "isolated":
                if request.create.project_id is None:
                    raise TaskError("workspace_copy_not_supported", "普通目录直接在原目录执行。")
                _, commit, _ = await asyncio.to_thread(self.manager.projects._inspect_base, selected, request.create.base_ref)
                payload["create"]["base_ref"] = commit  # 队列期间分支移动不会改变已选隔离基线。
            if request.create.file_references:
                source = FileReferenceSource(self.manager, selected.path, selected.id, commit)
                snapshots = await asyncio.to_thread(source.freeze, request.create.file_references)
                check_reference_budget(task.model_copy(update={"file_references": snapshots}), config.context.max_input_bytes)
                payload["file_reference_snapshots"] = [item.model_dump(mode="json") for item in snapshots]
        else:
            config = self.manager.conversations.resolve_models(parent, request.followup)
            if requires_original_composition(request.followup):
                self.check_composition(parent.manifest.composition, config)
            validate_execution(parent.manifest.model_copy(update={"config": config}), self.manager.api_key(config))
            source_path = str(parent.manifest.task.workspace)
            identity = directory_identity(parent.manifest.task.workspace)
            projects, workspaces, _ = self.manager.catalog.snapshot()
            selected = next((item for item in [*projects, *workspaces] if item.id == parent.manifest.origin.preset_id), None)
            if selected is None:
                raise TaskError("unknown_workspace", "原项目已不在登记列表中，请重新打开项目。")
            issue = parent.manifest.task.issue
            repair = request.followup.repair_version
            if repair is not None and (not issue or request.followup.issue or request.followup.resume
                                       or request.followup.action_decision or request.followup.decision):
                raise TaskError("repair_invalid", "返修必须沿用原工单和已确认的执行状态。")
            if request.followup.issue is not None:
                if issue is None or parent.interrupted:
                    raise TaskError("issue_revision_invalid", "请在现有工单正常结束后修订验收条件。")
                if issue.verification_mode == "strict" and request.followup.issue.verification_mode != "strict":
                    raise TaskError("issue_mode", "已启动的严格工单不能降级为普通修复。")
                issue = freeze_issue(request.followup.issue, selected, issue.description, issue)
            if issue is not None:
                payload["issue_snapshot"] = issue.model_dump(mode="json")
                review = self.manager.issues.read(request.parent_run_id)
                spent = self.manager.issue_book.spent(self.manager.issue_book.get(issue.id))
                if (request.followup.action_decision or request.followup.resume) and parent.result:
                    # 审批与暂停恢复携带本段累计次数，前序消耗中剔除这一份以免重复扣减。
                    payload["inherited_repairs"] = parent.result.repair_attempts
                    spent = max(0, spent - parent.result.repair_attempts)
                if repair is not None:
                    if (review["version"] != repair or not (review.get("repair") or {}).get("eligible")
                            or spent >= issue.repair_limit or review["decision"] in {"approve", "defer"}):
                        raise TaskError("repair_invalid", "当前失败不适合自动返修或预算已用完。")
                    self.manager.issues._authorize(self.manager.get_run(request.parent_run_id))
                    payload["issue_feedback"] = "根据已核对的失败断言返修，保留其他通过行为。"
                if ci and (spent >= issue.repair_limit or ci["run"] != str(request.parent_run_id) or str(issue.id) != ci["issue"]):
                    raise TaskError("forge_budget", "返修预算已用完或原运行已变化，请人工接手。")
                payload["issue_repair_spent"] = spent + int(repair is not None or ci is not None)
                payload["issue_context"] = self.manager.issue_book.context(issue.id, review)
                if review["decision"] == "return" and not (request.followup.resume or request.followup.action_decision or request.followup.decision):
                    payload["issue_feedback"] = review["note"]
            try:
                prepare_python_execution(parent.manifest.task.workspace, selected.python_paths, python_executable=selected.python_executable)
            except PythonExecutionError as error:
                raise SessionError('invalid_run', str(error)) from None  # 已知无效配置在入队前拒绝，允许更正后用新请求重试。
            if request.followup.file_references or issue:
                snapshots = []
                if request.followup.file_references:
                    source = FileReferenceSource(self.manager, parent.manifest.task.workspace, str(request.parent_run_id))
                    snapshots = await asyncio.to_thread(source.freeze, request.followup.file_references)
                try:
                    policy = ContextPolicy.model_validate({**config.context.model_dump(), **(request.followup.config.context or {})})
                except ValidationError:
                    raise TaskError("invalid_run", "本轮上下文预算配置无效。") from None
                task = parent.manifest.task.model_copy(update={
                    "prompt": request.followup.prompt.strip(), "file_references": snapshots,
                    "issue": issue, "issue_feedback": payload.get("issue_feedback", ""),
                      "issue_context": payload.get("issue_context", ""),
                })
                check_reference_budget(task, policy.max_input_bytes)
                payload["file_reference_snapshots"] = [item.model_dump(mode="json") for item in snapshots]
        if session:
            # Runner 已落盘结束、队列回调尚未执行的短窗口内，先对账旧作业再接纳续轮。
            for previous in self.list():
                if previous.get('kind') not in {'integration', 'issue_validation', 'forge', 'evaluation'} and previous['session_id'] == session and previous['status'] == 'running' and UUID(previous['run_id']) not in self.manager.active_run_ids:
                    history = RunStore.read(self.manager.runs_root, previous['run_id'])
                    if history.result is not None:
                        self.finish(previous, history.result)
        title = (request.create.prompt if request.create else request.followup.prompt)[:200]
        if request.create and request.create.issue:
            title = request.create.issue.title
        job = {"id": identifier, "status": "queued", "run_id": str(uuid4()), "session_id": session,
               "title": title, "project_id": request.create.project_id or request.create.workspace_id if request.create else parent.manifest.origin.preset_id,
               "created_at": now(), "payload": payload, "digest": digest, "source_path": source_path, "workspace_identity": identity,
               "model_versions": config.model_versions(), "composition": resolve(config).snapshot(),
               "model_config": config.freeze_models().model_dump(mode="json", include={"provider", "requested_model", "role_models", "custom_providers", "generation"}),  # 模型、采样参数及公开连接在接纳时冻结；凭据在执行时单独取得。
               "memory_policy": config.memory.model_dump() if request.create is not None else {**parent.manifest.config.memory.model_dump(), **(request.followup.config.memory.model_dump(exclude_unset=True) if request.followup.config.memory else {})},
               "project_label": selected.label, "source_policy": source_policy(selected), "error": None, "validation_status": "unverified", "execution_status": None}
        if getattr(self.manager, "worker", None):
            job.update(worker_id=self.manager.worker.name, sandbox_image=self.manager.worker.sandbox.image)
        job["resources"] = self.scope(job)  # 接纳时冻结仓库及共享资源身份，排队期间不可悄然换源。
        if automation is not None:
            job["automation"] = automation
        elif request.followup is not None and parent.manifest.automation is not None:
            job["automation"] = parent.manifest.automation.model_dump()
        with self.store.transaction() as db:
            old = db.execute("SELECT body FROM jobs WHERE id=?", (identifier,)).fetchone()
            if old:
                value = json.loads(old[0])
                if value["digest"] != digest:
                    raise TaskError("request_conflict", "请求编号已用于其他内容。")
                return self.public(value, db)
            if session:
                self.manager.management.require_active(session, db)
            count = db.execute("SELECT count(*) FROM jobs WHERE json_extract(body,'$.status') IN ('queued','preparing','running')").fetchone()[0]
            if count >= 100:
                raise TaskError("queue_full", "后台队列最多接纳一百个未结束请求，请先完成或取消已有工作。")
            if session and any(item["session_id"] == session and item["status"] in {"queued", "preparing", "running", "needs_review"} for item in (json.loads(row[0]) for row in db.execute("SELECT body FROM jobs"))):
                raise TaskError("session_job_pending", "会话已有待处理作业，请先处理或取消。")
            if request.followup is not None and request.followup.action_decision is not None:
                PermissionStore(self.manager.runs_root).decide(request.followup.action_decision, str(request.parent_run_id), identifier, db)
            if automation is not None:
                self.manager.automations.bind_job(db, job, automation)
            if intake:
                from agent_harness.forge.orders import bind
                bind(self.manager.forge, db, job, intake)
            if ci:
                from agent_harness.forge.sync import guard
                guard(self.manager.forge, db, ci)
                job["ci"] = ci  # 由宿主注入，禁止客户端伪造跨工单证据。
            if route is not None:
                route.record(self.manager, db, job["run_id"], session or job["run_id"])
            if payload.get("issue_snapshot"):
                from agent_harness.evaluation.evolution.state import active_stamp
                # 首次入队才领取项目策略。返修、补充消息、审批与暂停恢复均沿用工单的原始快照。
                if request.followup is not None:
                    original = parent.manifest.task.guidance
                    job["guidance"] = original.model_dump(mode="json") if original else None
                else:
                    job["guidance"] = active_stamp(db, job["project_id"], selected.path)
            if repair_authority is not None:
                job["repair_authority"] = repair_authority
            self.manager.issue_book.bind(db, job)
            db.execute("INSERT INTO jobs VALUES (?,?)", (identifier, encode(job)))
            self.store.event(db, session or identifier, {"type": "job_updated", "job": self.public(job, db)})
        # 工单和作业已有同事务写入的稳定编号，立即返回，避免 Git 工作树和修前检查阻塞建单请求。
        wait = wait_started and not self.paused and not payload.get("issue_snapshot")
        if wait:
            self._ready[identifier] = asyncio.Event()
        self.kick()
        if wait:
            try:
                await self._ready[identifier].wait()
            finally:
                self._ready.pop(identifier, None)
        return self.public(self.get(identifier))

    def kick(self) -> None:
        """唤醒或启动唯一调度循环；暂停/关停不出队，已有执行继续负责收尾。"""
        self.wake.set()
        if not self.closed and not self.paused and (self.worker is None or self.worker.done()):
            self.worker = asyncio.create_task(self.run(), name="harness-job-queue")
            self.worker.add_done_callback(self.observe_worker)

    def observe_worker(self, task: asyncio.Task) -> None:
        """读取 task 调度故障并暂停出队、解除 HTTP 等待；存储损坏不继续执行或伪造终态。"""
        if task.cancelled() or task.exception() is not None:
            self.paused = True
            for ready in self._ready.values():
                ready.set()

    def fail_unstarted(self, job: dict, code: str, message: str) -> None:
        """将尚未认领 job 以 code/message 标记失败；先撤销原动作许可，避免页面停留在已批准待执行。"""
        action = ((job.get("payload") or {}).get("followup") or {}).get("action_decision")
        action_id = job.get("action_id") or (action["action_id"] if action is not None else None)
        if action_id is not None:
            PermissionStore(self.manager.runs_root).invalidate(action_id, code)
        (job.get("payload") or {}).pop("file_reference_snapshots", None)
        job.update(status="failed", error=message, error_code=code, error_status=409)
        with self.store.transaction() as db:
            if job.get("recovery_from"):
                row = db.execute("SELECT body FROM jobs WHERE id=?", (job["id"],)).fetchone()
                if row is None or json.loads(row[0])["status"] != "queued":
                    return
                self._release_queued_recovery(job, db, message)
            self.save(job, db)

    def _release_queued_recovery(self, job: dict, db, error: str | None = None) -> None:
        """后继未认领即取消或失败时，恢复原作业入口。error 非空表示需重新核对原因。"""
        row = db.execute("SELECT body FROM jobs WHERE id=?", (job["recovery_from"],)).fetchone()
        source = json.loads(row[0]) if row else {}
        recovery = source.get("recovery") or {}
        if recovery.get("state") != "queued" or recovery.get("next_job_id") != job["id"]:
            return
        if error is None:
            recovery["state"] = "ready"
            recovery.pop("next_job_id", None)
            recovery.pop("next_run_id", None)
        else:
            source["recovery"] = {"state": "blocked", "reason": error}
        self.save(source, db)

    async def run(self) -> None:
        """按接纳顺序选择可执行作业；跳过资源阻塞项，容量和归属在同一事务认领。"""
        while not self.closed and not self.paused:
            self.wake.clear()
            if not self.manager.coordinator.owned and any(record["status"] == "active" for record in self.manager.coordinator.records()):
                self.reconcile(pause_on_busy=False)
            candidates = [job for job in reversed(self.list()) if job["status"] == "queued"]
            candidates.sort(key=lambda job: job.get("kind") == "memory_consolidation")  # 有前台作业时优先分配运行槽。
            if not candidates and not self.executing:
                if self.manager.memory_jobs is not None and self.manager.memory_jobs.idle():
                    continue
                return
            for job in candidates:
                reason, blocked_by = None, None
                try:
                    if self.closed or self.paused:
                        break
                    scope = job["resources"]
                    blocker = self.manager.coordinator.blocker(scope, job.get("session_id"), owner=job.get("recovery_from"))
                    if blocker is not None:
                        reason = "相关工作结果待核对" if blocker["status"] == "unknown" else "等待相关项目或共享资源"
                        blocked_by = blocker["id"]
                    elif len(self.manager.coordinator.owned) >= self.manager.coordinator.maximum:
                        reason = "等待运行槽位"
                    else:
                        if self.scope(job) != scope:
                            raise TaskError("job_source_changed", "排队期间仓库或共享资源身份发生变化，请重新提交。")
                        job["resources"] = scope
                        independent = job.get("kind") in {"integration", "memory_consolidation", "issue_validation", "forge", "evaluation"}
                        run_id = None if independent else job["run_id"]
                        # 首轮的会话编号就是预分配的 Run ID，租约在建立工作树前即绑定该会话。
                        self.manager.coordinator.acquire(job["id"], scope, job.get("session_id") or run_id, run_id, job)
                        task = asyncio.create_task(self.run_one(job), name="harness-job-" + job["id"])
                        self.executing[job["id"]] = task
                        continue
                except TaskError as error:
                    if error.code in {"execution_busy", "resource_busy", "resource_uncertain", "run_capacity"}:
                        reason = error.message
                    else:
                        self.fail_unstarted(job, error.code, error.message)
                except (OSError, ValueError, StorageError):
                    self.fail_unstarted(job, "workspace_changed", "执行来源或资源身份无法核对，请重新打开项目。")
                if job["status"] == "queued" and (job.get("blocked_reason"), job.get("blocked_by")) != (reason, blocked_by):
                    job.update(blocked_reason=reason, blocked_by=blocked_by)
                    self.save(job)
                self._ready.get(job["id"], asyncio.Event()).set()
            try:
                # 外部宿主退出无法在本进程发事件，有限超时用于重新申请操作系统锁。
                await asyncio.wait_for(self.wake.wait(), timeout=.5)
            except TimeoutError:
                pass

    def guard_launch(self, job: dict) -> None:
        """在耗时的 Git 准备结束、会话正式启动前，复核 job 的本地授权。遇到撤销由调用方回收工作树。"""
        repair = (job["payload"].get("followup") or {}).get("repair_version")
        if not (job.get("intake") or job.get("ci") or repair is not None):
            return
        with self.store.transaction() as db:
            if job.get("intake"):
                from agent_harness.forge.orders import guard
                from agent_harness.forge.store import get
                order = get(db, "intake_orders", job["intake"], True)
                guard(self.manager.forge, db, order)
                if order.get("job") != job["id"] or order["stage"] != "queued":
                    raise TaskError("intake_changed", "自动处理授权已失效。")
            if job.get("ci"):
                from agent_harness.forge.sync import guard
                guard(self.manager.forge, db, job["ci"])
                if job["ci"].get("rule") and not self.manager.issue_book.preset(job["project_id"]).issue_auto_repair:
                    raise TaskError("forge_revoked", "项目已关闭自动返修。")
            if repair is not None:
                self.manager.issue_book.guard_repair(db, job)

    async def run_one(self, job: dict) -> None:
        """执行已认领 job 并固定结果；只释放本作业资源，未知动作不重放、不暂停其他项目。"""
        from agent_harness.execution.containers import active_sandbox
        worker = getattr(self.manager, "worker", None)
        box = active_sandbox.set(worker.sandbox if worker else None)
        token = host_limits.set(self.manager.coordinator.limits)
        try:
            if worker and (job.get("worker_id") != worker.name or job.get("sandbox_image") != worker.sandbox.image
                           or job.get("project_id") not in worker.projects):
                raise TaskError("worker_scope", "作业所属节点、登记项目或隔离镜像已变化。")
            if self.closed:
                if job.get("recovery_from"):
                    job.update(status="needs_review", error="接续尚未建立，请核对工作区。")
                else:
                    job.update(status="queued", execution_status=None)
                self.save(job)
                return
            if job.get("session_id"):
                self.manager.management.require_active(job["session_id"])
            if job.get("kind") == "evaluation":
                await self.manager.lab.run_job(job)
                return
            if job.get("kind") == "forge":
                await self.manager.forge.run(job)
                return
            if job.get("kind") == "integration":
                await self.manager.integrations.run_job(job)
                return
            if job.get("kind") == "issue_validation":
                await self.manager.issues.run_job(job)
                return
            if job.get("kind") == "memory_consolidation":
                if self.manager.memory_jobs is None:
                    raise TaskError("plugin_unavailable", "当前宿主无法执行已停用插件的整理作业。")
                await self.manager.memory_jobs.run(job)
                return
            if job.get("intake"):
                from agent_harness.forge.orders import validate_start
                await validate_start(self.manager.forge, job)
            if job.get("ci"):
                from agent_harness.forge.sync import validate_start
                await validate_start(self.manager.forge, job["ci"])
            if (job["payload"].get("followup") or {}).get("repair_version") is not None:
                with self.store.transaction() as db:
                    self.manager.issue_book.guard_repair(db, job)
            self.manager.check_model_versions(job.get("model_versions", {}))
            if job.get("automation") and job["payload"].get("create") is not None:
                self.manager.automations.validate_start(job["automation"])
            if directory_identity(Path(job["source_path"])) != job["workspace_identity"]:
                raise TaskError("workspace_changed", "排队期间目录身份发生变化，请重新打开项目。")
            if self.scope(job) != job["resources"]:
                raise TaskError("workspace_changed", "排队期间仓库或资源身份发生变化，请重新提交。")
            selected = next((item for item in [*self.manager.catalog.project_presets(), *self.manager.catalog.workspace_presets()] if item.id == job["project_id"]), None)
            if selected is None or source_policy(selected) != job["source_policy"]:
                raise TaskError("job_source_changed", "排队期间项目解释器、检索器或测试设置已变化，请重新提交。")
            self.check_composition(job["composition"], project_config(self.manager.run_config, selected))
            stored = dict(job["payload"])
            # 工单快照和退回意见只由宿主在入队时填入，网页请求模型拒绝直接提交这些字段。
            stored.pop("issue_snapshot", None)
            stored.pop("issue_feedback", None)
            stored.pop("issue_context", None)
            stored.pop("issue_repair_spent", None)
            stored.pop("inherited_repairs", None)
            snapshots = [ProjectFileSnapshot.model_validate(item) for item in stored.pop("file_reference_snapshots", [])]
            payload = JobRequest.model_validate(stored)
            if worker:
                worker.validate_request(payload)
            request = payload.create if payload.create is not None else payload.followup
            if request and [item.reference() for item in snapshots] != request.file_references:
                raise TaskError("reference_unverified", "排队引用快照无法核对，请重新提交。")
            if snapshots:
                commit = payload.create.base_ref if payload.create and payload.create.execution_mode == "isolated" else None
                source = FileReferenceSource(self.manager, Path(job["source_path"]), str(payload.parent_run_id or job["project_id"]), commit)
                source.check_access(snapshots)
            options = {"run_id": UUID(job["run_id"]), "job_id": job["id"], "memory_policy": job["memory_policy"], "file_references": snapshots}
            if job.get("recovery_from"):
                source = self.get(job["recovery_from"])
                job["recovery_phase"] = "preparing"
                self.save(job)
                options["crash_source"] = source
            view = await self.manager.submit(payload.create, **options) if payload.create is not None else await self.manager.conversations.submit(payload.parent_run_id, payload.followup, **options)
            # 运行清单已保存引用正文，作业列表只需保留原请求摘要供幂等核对。
            job["payload"].pop("file_reference_snapshots", None)
            job.update(status="running", run_id=str(view.run_id), session_id=str(view.session_id or view.run_id), execution_status="running")
            self.save(job)
            self._ready.get(job["id"], asyncio.Event()).set()
            await self.manager.wait_idle(view.run_id)
            view = self.manager.get_run(view.run_id)
            if view.interrupted:
                job.update(status="needs_review", error="运行缺少可信终态，请确认进程已停止并核对工作区。")
                self._assess_interruption(job)
                self.save(job)
            else:
                self.finish(job, view.result)
                if view.result.execution_status == "completed" and view.result.cleanup_status in {"complete", "not_needed"}:
                    from agent_harness.web.runtime import dispatch_next_input
                    await dispatch_next_input(self.manager, str(view.session_id or view.run_id), str(view.run_id))
        except asyncio.CancelledError:
            if job.get("kind") == "memory_consolidation":
                job.update(status="cancelled", execution_status="cancelled", error="整理已停止。", finished_at=now())
                self.save(job)
                return
            job.update(status="needs_review", error="执行中断，请核对进程和工作区。")
            self.save(job)
            raise
        except Exception as error:
            if job.get("kind") == "evaluation":
                job.update(status="failed", execution_status="failed", finished_at=now(),
                           error=getattr(error, "message", "评测中断，请核对协议和记录。"),
                           error_code=getattr(error, "code", "evaluation_failed"))
                self.save(job)
                return
            if job.get("kind") == "forge":
                job.update(status="failed", execution_status="failed", finished_at=now(),
                           error=error.message if isinstance(error, TaskError) else "远端操作中断，请核对远端状态。",
                           error_code=getattr(error, "code", "forge_failed"))
                self.save(job)
                return
            if job.get("kind") == "issue_validation":
                job.update(status="failed", error=getattr(error, "message", "验收准备失败，请核对配置。"),
                           error_code=getattr(error, "code", "issue_check_failed"), finished_at=now())
                self.save(job)
                return
            if job.get("kind") == "memory_consolidation":
                job.update(status="failed", execution_status="failed", error=getattr(error, "message", "整理作业无法继续。"),
                           error_code=getattr(error, "code", "memory_job_failed"), finished_at=now())
                self.save(job)
                return
            started = (self.manager.runs_root / job["run_id"] / "run.json").exists()
            (job.get("payload") or {}).pop("file_reference_snapshots", None)
            action = (job.get("payload", {}).get("followup") or {}).get("action_decision")
            if action is not None and not started:
                PermissionStore(self.manager.runs_root).invalidate(action["action_id"], getattr(error, "code", "job_prepare_failed"))
            job.update(status="needs_review" if started or job.get("recovery_from") else "failed", error=getattr(error, "message", "准备或记录未能确认，请核对后重新提交。"), error_code=getattr(error, "code", "job_prepare_failed"), error_status=getattr(error, "status", 409))
            self._assess_interruption(job)
            self.save(job)
        finally:
            active_sandbox.reset(box)
            host_limits.reset(token)
            self.manager.coordinator.release(job["id"], job["status"] == "needs_review")
            self.executing.pop(job["id"], None)
            if self.manager.memory_jobs is not None:
                self.manager.memory_jobs.stop_requested.discard(job["id"])
            self._ready.get(job["id"], asyncio.Event()).set()
            self.kick()

    def finish(self, job: dict, result) -> None:
        """用可信 result 固定 job 展示状态；等待用户和检查结果分别记录，返回 None。"""
        (job.get("payload") or {}).pop("file_reference_snapshots", None)  # 重启对账时也保留唯一的运行证据。
        status = "needs_review" if result.cleanup_status in {"unknown", "incomplete"} else "waiting_input" if result.execution_status == "waiting_input" else "cancelled" if result.execution_status == "cancelled" else "completed" if result.execution_status == "completed" else "failed"
        job.update(status=status, repair_attempts=result.repair_attempts, execution_status=result.execution_status, validation_status=result.validation_status,
                   wait_reason=result.stop_reason if status == "waiting_input" else None,
                   waiting_action_id=result.permissions.pending["id"] if result.permissions.pending else None, finished_at=now())
        if status == "needs_review":
            job["error"] = "进程清理无法确认，请先核对相关进程和工作区。"
        self.save(job)

    async def cancel(self, identifier: str) -> dict:
        """取消 identifier 的排队或活动作业；活动项等待 Runner 清理，不回滚已有项目修改。"""
        job = self.get(identifier)
        if job.get("kind") == "issue_validation" and job["status"] in {"preparing", "running"}:
            self.mark_stop(identifier)
            task = self.executing.get(identifier)
            if task and job["status"] == "running":
                task.cancel()
            if task:
                await asyncio.gather(asyncio.shield(task), return_exceptions=True)
            return self.public(self.get(identifier))
        if job.get("kind") == "memory_consolidation" and job["status"] in {"preparing", "running"}:
            if self.manager.memory_jobs is None:
                raise TaskError("plugin_unavailable", "记忆插件已停用，需先核对中断作业。")
            task = self.manager.memory_jobs.stop(job)
            if task is not None:
                await asyncio.shield(task)
            return self.public(self.get(identifier))
        if job.get("kind") == "evaluation" and job["status"] in {"preparing", "running"}:
            raise TaskError("evaluation_busy", "请在评测页暂停或取消批次。")
        if job.get("kind") == "forge" and job["status"] in {"preparing", "running"}:
            raise TaskError("forge_busy", "已发出的远端操作无法撤回，请等待回执后核对。")
        if job.get("kind") == "integration" and job["status"] in {"preparing", "running"}:
            self.manager.integrations.cancel(identifier)
            while self.manager.integrations.active_job == identifier:
                await asyncio.sleep(.02)
            return self.public(self.get(identifier))
        if job["status"] == "preparing":
            raise TaskError("job_preparing", "正在准备执行目录，请稍后停止运行。")
        if job["status"] == "running":
            await self.manager.cancel(UUID(job["run_id"]))
            await self.manager.wait_idle(job["run_id"])
            return self.public(self.get(identifier))
        if job["status"] == "waiting_input":
            raise TaskError("job_waiting_decision", "请进入会话取消当前问题或拒绝计划，宿主需要保存明确决定。")
        if job["status"] == "queued":
            with self.store.transaction() as db:
                current = json.loads(db.execute("SELECT body FROM jobs WHERE id=?", (identifier,)).fetchone()[0])
                if current["status"] != "queued":
                    raise TaskError("job_changed", "作业已开始准备，请刷新后停止运行。")
                if job.get("recovery_from"):
                    self._release_queued_recovery(job, db)
                action = (job.get("payload", {}).get("followup") or {}).get("action_decision")
                if job.get("action_id"):
                    permissions = PermissionStore(self.manager.runs_root)
                    value = permissions.get(job["action_id"], db)
                    if value["status"] == "approved":
                        value.update(status="cancelled")
                        permissions.save(value, db)
                if action is not None:
                    permissions = PermissionStore(self.manager.runs_root)
                    value = permissions.get(action["action_id"], db)
                    if value["status"] == "approved":
                        value.update(status="cancelled")
                        permissions.save(value, db)
                (job.get("payload") or {}).pop("file_reference_snapshots", None)
                job.update(status="cancelled", finished_at=now())
                if job.get("kind") == "integration" and job.get("operation") == "prepare":
                    value = self.manager.integrations.store.get(job["integration_id"], db)
                    value.update(status="cancelled", revision=value["revision"] + 1, error="准备作业已取消，目标代码未修改。")
                    self.manager.integrations.store.save(value, db)
                # 统一收尾更新工单验收、自动接单和事件，避免取消后规则仍等待已终止的作业。
                self.save(job, db)
            self._ready.get(identifier, asyncio.Event()).set()
        self.kick()
        return self.public(job)

    def _review_command(self, job: dict, db) -> None:
        """为已终结的会话命令核对 job 和租约；db 为解除占用事务，其他类型沿用各自核对入口。"""
        if job.get("kind") or not job.get("session_id") or not job.get("payload"):
            return
        run_id = UUID(job["run_id"])
        state = ControlStore(self.manager.runs_root)
        control = state.get(job["run_id"], db)
        if not control or control["status"] != "needs_review":
            return
        history = self.manager._read_history(run_id)
        if not state.command_reviewable(history):
            return
        session = history.manifest.session_id or run_id
        self.manager.management.require_active(str(session), db)
        record = self.manager.conversations.store.read(session)
        claim = next((row for row in self.manager.coordinator.records(db) if row["id"] == job["id"]), None)
        if (str(session) != job["session_id"] or record.run_ids[-1] != run_id
                or any(item.state == "preparing" for item in record.requests.values())
                or self.manager.active_for_session(str(session)) or job["id"] in self.executing
                or not claim or claim["status"] != "unknown" or claim["run_id"] != job["run_id"]
                or claim["session_id"] != job["session_id"]):
            raise TaskError("cleanup_stale", "执行归属已变化或正在收尾，请刷新后核对最新轮。")
        self.manager.conversations.check_source(history)
        state.review_cleanup(history, job, db)

    def resolve(self, identifier: str) -> dict:
        """记录用户已核对 identifier 的进程和工作区；不重放作业，只解除该项待核对阻塞。"""
        job = self.get(identifier)
        if job["status"] != "needs_review":
            raise TaskError("job_not_uncertain", "该作业不处于待核对状态。")
        if job.get("kind") == "integration":
            self.manager.integrations.resolve_interruption(job)
        if job.get("recovery_from") and not (self.manager.runs_root / job["run_id"]).exists():
            self._resolve_unstarted_recovery(job)
        with self.store.transaction() as db:
            row = db.execute("SELECT body FROM jobs WHERE id=?", (identifier,)).fetchone()
            job = json.loads(row[0])
            if job["status"] != "needs_review" or (job.get("recovery") or {}).get("state") == "queued":
                raise TaskError("recovery_stale", "已有接续请求，请先处理该作业。")
            self._review_command(job, db)
            self.manager.coordinator.resolve(identifier, db)
            job.pop("recovery", None)
            job.update(status="failed", error="用户已确认进程停止并核对工作区；原请求不重放。", finished_at=now())
            self.save(job, db)
        self.kick()
        return self.public(job)

    def _resolve_unstarted_recovery(self, job: dict) -> None:
        """用户已核对时结束未建 Run 的接续准备，撤回本次的会话和工作树登记。"""
        run_id = UUID(job["run_id"])
        with self.store.transaction() as db:
            lease = db.execute("SELECT body FROM execution_claims WHERE id=?", (job["id"],)).fetchone()
            if lease is None or json.loads(lease[0])["status"] != "unknown":
                raise TaskError("resource_busy", "接续准备的资源尚未处于待核对状态。")
        try:
            if self.manager.projects.get(run_id) is not None:
                self.manager.projects.abandon_turn(run_id)
            self.manager.conversations.store.fail(UUID(job["session_id"]), UUID(job["id"]),
                "recovery_cancelled", "用户核对后结束了未启动的接续准备。", rollback_unstarted=True)
        except (OSError, StorageError, SessionError, ProjectError) as error:
            raise TaskError("recovery_prepare_unverified", "未完成的会话登记暂时无法核对。") from error
        with self.store.transaction() as db:
            row = db.execute("SELECT body FROM jobs WHERE id=?", (job["recovery_from"],)).fetchone()
            source = json.loads(row[0])
            if (source.get("recovery") or {}).get("next_job_id") == job["id"]:
                source.update(status="failed", error="用户核对后结束了未启动的接续准备。")
                source.pop("recovery", None)
                self.save(source, db)

    def resume(self) -> None:
        """用户明确恢复未执行队列；未知资源继续局部阻塞，不恢复旧工具。"""
        self.paused = False
        self.kick()

    @staticmethod
    def check_composition(expected: dict, config: RunConfig) -> None:
        """用当前宿主 config 对照接纳时的 expected；变化时在启动或批准动作之前返回冲突。"""
        try:
            check_snapshot(expected, resolve(config).snapshot())
        except CompositionError as error:
            raise TaskError("composition_changed", str(error)) from None
