"""本地工单的冻结、逐项验证和人工审阅。模型只能看到问题和条件，执行命令由宿主登记。"""

import asyncio
import json
from typing import Literal
from uuid import UUID, uuid4

from pydantic import Field, model_validator

from agent_harness.execution.python import PythonExecutionError, prepare_python_execution, python_command
from agent_harness.forge.store import get as forge_record
from agent_harness.issues.contract import checks_for, match_checks, needs_ack, violations
from agent_harness.issues.repair import classify
from agent_harness.issues.service import open_threads, read_book, write_book
from agent_harness.projects import ProjectError, ProjectPreset
from agent_harness.projects.issue_checks import candidate_identity, run_issue_checks
from agent_harness.schemas import DataModel, IssueDraft, IssueSnapshot, TaskSpec
from agent_harness.storage.sessions import payload_digest
from agent_harness.projects.issue_docker import IMAGE_ID
from agent_harness.work.tasks import TaskError, encode, now


class CheckRequest(DataModel):
    """用户在已展示的固定指令上发起一次检查。"""

    retry_transient: bool = False  # 仅本批允许对确定的瞬时错误追加一次执行。
    docker_image: str | None = Field(default=None, pattern=IMAGE_ID)  # 本机只读 Linux 镜像 ID，只有 None 表示宿主模式。
    version: int = Field(ge=0)  # 用户看到的审阅记录版本，初始为零。
    request_id: UUID = Field(strict=False)  # 网络重试沿用原请求，防止重复执行。

    @model_validator(mode="after")
    def check_network(self):
        """断网容器无法通过重试恢复外部依赖，拒绝互斥配置，返回通过校验的批次。"""
        if self.docker_image is not None and self.retry_transient:
            raise ValueError("Docker 断网验收不允许重试网络请求。")
        return self


class IssueDecision(DataModel):
    """仅对某一轮、某个验证版本作出的人工决定。"""

    version: int = Field(ge=0)  # 检查或其他决定已更新时拒绝旧页面。
    decision: Literal["approve", "return", "defer"]  # 分别表示接受、退回修改、暂缓。
    note: str = Field(default="", max_length=2000)  # 退回时必填，供下一轮修复参考。
    # 退回标签只用于离线复盘，需求变更和未分类意见不视作代码缺陷。
    category: Literal["验收遗漏", "交付越界", "回归问题", "实现质量", "需求变更"] | None = None
    accept_unverified: bool = False  # 仅普通修复批准时有效，表示人工接受缺少逐项差分证明的风险。


def freeze_issue(draft: IssueDraft, preset: ProjectPreset, description: str, previous: IssueSnapshot | None) -> IssueSnapshot:
    """按 preset 核对并冻结 draft，首次使用 description 作为原文，previous 非空时保留编号并按变化升版。

    只解析已登记的命令名与解释器，不执行程序。检查名失效、解释器缺失时抛受控错误。
    """
    commands = {}
    matched = match_checks(draft, list(preset.issue_argv)) if draft.verification_mode == "standard" else {}
    try:
        execution = prepare_python_execution(preset.path, preset.python_paths, python_executable=preset.python_executable)
        for item in draft.criteria:
            for name in ([matched[item.id]] if item.id in matched else item.checks):
                if name not in preset.issue_argv:
                    raise TaskError("issue_check_missing", f"项目未登记检查「{name}」，请重新选择。")
                commands[name] = python_command(preset.issue_argv[name], execution)
    except PythonExecutionError as error:
        raise TaskError("issue_environment_invalid", str(error)) from None
    data = draft.model_dump(include=set(IssueDraft.model_fields))
    snapshot = IssueSnapshot(
        **data, matched=matched, id=previous.id if previous else uuid4(), revision=previous.revision if previous else 1,
        description=previous.description if previous else description, commands=commands,
        timeout_seconds=preset.test_timeout_seconds,
        environment_digest=payload_digest({"python": execution.model_dump(mode="json"), "regression": preset.test_argv}),
    )
    if previous and snapshot != previous:
        snapshot.revision += 1
    return snapshot


def issue_bindings(issue: IssueSnapshot) -> list[tuple[str, str | None]]:
    """按 issue 的展示顺序展开全部条件及其检查。空条件以 None 占位，不能从批准判定中消失。"""
    return [(item.id, name) for item in issue.criteria for name in (checks_for(issue, item.id) or [None])]


def attach_issue(task: TaskSpec, job: dict) -> TaskSpec:
    """从入队的 job 还原已确认工单，返回本轮 task。中断接续复用原快照，普通续轮清除旧退回意见。"""
    if job.get("recovery_from"):
        return task
    payload = job["payload"]
    if "issue_snapshot" not in payload:
        return task
    issue = IssueSnapshot.model_validate_json(encode(payload["issue_snapshot"]))
    from agent_harness.schemas import GuidanceStamp
    guidance = GuidanceStamp.model_validate(job["guidance"]) if job.get("guidance") else None
    return task.model_copy(update={"issue": issue, "issue_feedback": payload.get("issue_feedback", ""),
                                   "guidance": guidance,
                                   "issue_repair_spent": payload.get("issue_repair_spent", 0),
                                   "issue_context": payload.get("issue_context", "")})


class IssueService:
    """使用会话和项目的真实归属管理工单证据，审阅与模型运行各有独立版本。"""

    def __init__(self, manager):
        """绑定当前 Web 宿主 manager 的受保护存储及项目管理器，无磁盘副作用。"""
        self.manager = manager  # 复用宿主的状态、项目权限和资源调度。
        self.store = manager.management.store  # 由会话管理统一清理的 SQLite 事实源。
        self._active: dict[UUID, asyncio.Task] = {}  # 正在执行的检查，按运行编号管理取消与关停。

    async def shutdown(self) -> None:
        """停止在途检查，等待子进程、临时目录和审阅记录全部收尾。"""
        tasks = list(self._active.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def read(self, run_id: UUID) -> dict:
        """返回 run_id 最新的审阅事实；初次打开时返回零版本，读取不会运行检查。"""
        with self.store.transaction() as db:
            row = db.execute("SELECT body FROM issue_reviews WHERE run_id=? ORDER BY version DESC LIMIT 1",
                             (str(run_id),)).fetchone()
        state = json.loads(row[0]) if row else {
            "version": 0, "checks": [], "decision": None, "note": "", "patch_sha256": None,
            "status": "idle", "error": None, "checking": False,
        }
        if state.get("check_request_id"):
            job = self.manager.jobs.get(state["check_request_id"])
            state.update(job_status=job["status"], phase=job.get("phase"), steps=job["payload"].get("steps", []))
        return state

    def _previous_result(self, run_id: UUID, body: CheckRequest) -> dict | None:
        """按 body 的请求编号读取 run_id 原始终态，未执行返回 None，冲突或先前失败抛出受控错误。"""
        with self.store.transaction() as db:
            old = db.execute("SELECT run_id, version FROM issue_reviews WHERE request_id=?",
                             (str(body.request_id),)).fetchone()
            if not old:
                return None
            stored = db.execute("SELECT body FROM jobs WHERE id=?", (str(body.request_id),)).fetchone()
            if (old[0] != str(run_id) or old[1] != body.version + 1 or not stored
                    or json.loads(stored[0])["digest"] != payload_digest([str(run_id), body.model_dump(mode="json")])):
                raise TaskError("request_conflict", "工单检查编号已用于另一次请求。")
            row = db.execute("SELECT body FROM issue_reviews WHERE run_id=? AND version=?",
                             (str(run_id), old[1] + 1)).fetchone()
        if not row:
            return self.read(run_id)
        result = json.loads(row[0])
        if result.get("check_request_id") != str(body.request_id) or result.get("status") not in {"complete", "failed"}:
            raise TaskError("issue_interrupted", "上次验收未完整结束，请核对后重新验收。")
        if result["status"] == "failed":
            raise TaskError(result["error_code"], result["error"])
        job = self.manager.jobs.get(str(body.request_id))
        return {**result, "job_status": job["status"], "phase": job.get("phase"), "steps": job["payload"].get("steps", [])}

    def _save(self, run_id: UUID, state: dict, request_id: UUID | None = None, db=None) -> dict:
        """以 state 版本追加 run_id 的审阅事实。request_id 绑定验收，db 允许和作业同事务提交。"""
        if db is None:
            with self.store.transaction() as conn:
                return self._save(run_id, state, request_id, conn)
        # 阶段输出只保存在持久作业，人工决定避免重复序列化完整日志。
        state = {k: v for k, v in state.items() if k not in {"job_status", "phase", "steps"}}
        updated = {**state, "version": state["version"] + 1, "updated_at": now()}
        current = db.execute("SELECT coalesce(max(version),0) FROM issue_reviews WHERE run_id=?", (str(run_id),)).fetchone()[0]
        if current != state["version"]:
            raise TaskError("issue_stale", "验收结果已变化，请刷新后再决定。")
        db.execute("INSERT INTO issue_reviews VALUES (?,?,?,?)",
                   (str(run_id), updated["version"], str(request_id) if request_id else None, encode(updated)))
        return updated

    def _editable(self, run_id: UUID, version: int) -> tuple:
        """核对 run_id 的终态、会话最新轮和审阅 version，返回视图与记录；须已持有工作区租约。"""
        view = self.manager.integrations.source(str(run_id))
        if view.issue is None or view.project.status == "discarded":
            raise TaskError("issue_unavailable", "请选择仍可审阅的工单工作树。")
        if self.manager.conversations.store.read(view.session_id).run_ids[-1] != run_id:
            raise TaskError("issue_historical", "历史工单只读，请打开最新一轮。")
        state = self.read(run_id)
        if state["version"] != version:
            raise TaskError("issue_stale", "验收结果已变化，请刷新后再操作。")
        return view, state

    def _preset(self, view) -> ProjectPreset:
        """核对 view 固定的命令、解释器与项目身份。配置变化时要求通过修订确认新的参数。"""
        preset = next((p for p in self.manager.catalog.project_presets() if p.id == view.project.project_id), None)
        if (preset is None or str(preset.path) != view.project.repository
                or freeze_issue(view.issue, preset, view.issue.description, view.issue) != view.issue):
            raise TaskError("issue_settings_changed", "工单检查设置已变化，请在下一轮修订并确认工单。")
        return preset

    def _authorize(self, view) -> ProjectPreset:
        """每次接纳和启动前核对 view 的当前宿主权限、工单状态和受信任命令。"""
        policy = self.manager.run_config.permission_policy
        strict = view.issue.verification_mode == "strict"
        if (strict and policy.verification == "deny") or policy.read != "allow" or "." not in policy.read_roots:
            raise TaskError("permission_denied", "工单验收需要完整项目读取和项目测试权限。")
        if strict and not view.issue.commands:
            raise TaskError("issue_no_checks", "请先为工单条件绑定已登记的检查。")
        if self.manager.issue_book.get(view.issue.id)["state"] != "active":
            raise TaskError("issue_inactive", "请先恢复工单。")
        return self._preset(view)

    async def check(self, run_id: UUID, body: CheckRequest, wait: bool, *, intake: dict | None = None) -> dict:
        """为 run_id 原子入队 body 指定的验收。wait 为真时等已接纳的执行，不因 HTTP 断线取消。intake 仅供宿主关联无人值守授权。"""
        self.manager.get_run(run_id)
        queue = self.manager.jobs
        if self.manager.worker:
            image = self.manager.worker.sandbox.image
            if body.retry_transient or body.docker_image not in {None, image}:
                raise TaskError("worker_image", "执行节点使用固定的断网镜像，不接受切换或联网重试。")
            body = body.model_copy(update={"docker_image": image})
        previous = self._previous_result(run_id, body)
        if previous is not None:
            return previous
        view, state = self._editable(run_id, body.version)
        if not view.issue.commands:
            raise TaskError("issue_no_checks", "没有匹配的检查，请登记同名检查或在严格模式手动绑定。")
        if self.manager.run_config.permission_policy.verification == "deny":
            raise TaskError("permission_denied", "宿主已禁止执行项目测试。")
        preset = self._authorize(view)
        key = str(body.request_id)
        session = str(view.session_id)
        if queue.closed or self.manager._closing:
            raise TaskError("service_closing", "本地服务正在关闭。")
        job = dict(id=key, kind="issue_validation", run_id=str(run_id), session_id=session,
                   title="工单验收 · " + view.issue.title, project_id=preset.id, project_label=preset.label,
                   status="queued", source_path=str(preset.path), digest=payload_digest([str(run_id), body.model_dump(mode="json")]),
                   docker_image=body.docker_image,
                   validation_status="unverified", execution_status=None, created_at=now(), error=None,
                   payload={"steps": [], "retry_transient": body.retry_transient, "auto_repair": preset.issue_auto_repair, "issue_id": str(view.issue.id),
                            "commands": view.issue.commands, "base": view.project.base_commit, "environment": view.issue.environment_digest,
                            "check_timeout": view.issue.timeout_seconds, "deadline_seconds": view.config.limits.run_timeout_seconds, "version": body.version + 1, "snapshot": payload_digest(view.issue.model_dump(mode="json")),
                            "tree": self.manager.projects._ownership(run_id)["snapshot_tree"],
                            "policy": self.manager.run_config.permission_policy.model_dump(mode="json")})
        job["resources"] = queue.scope(job)
        with self.store.transaction() as db:
            if db.execute("SELECT 1 FROM jobs WHERE id=?", (key,)).fetchone():
                raise TaskError("request_conflict", "请求编号已被使用。")
            # 原 Run 可能已落盘而队列正在收尾，允许等候其释放资源。
            if db.execute("SELECT 1 FROM jobs WHERE json_extract(body,'$.session_id')=? AND "
                          "json_extract(body,'$.status') IN ('queued','preparing','running','needs_review') "
                          "AND (json_extract(body,'$.run_id')!=? OR json_extract(body,'$.kind') IS NOT NULL)",
                          (session, str(run_id))).fetchone():
                raise TaskError("session_job_pending", "本会话已有待处理的作业。")
            if db.execute("SELECT count(*) FROM jobs WHERE json_extract(body,'$.status') IN ('queued','preparing','running')").fetchone()[0] >= 100:
                raise TaskError("queue_full", "请等待队列释放容量。")
            if intake:
                from agent_harness.forge.orders import bind
                bind(self.manager.forge, db, job, intake)
            elif job["payload"]["auto_repair"]:
                # 人工验收授权只覆盖本批。接手后依旧可跑检查，但不接续自动写入。
                handoff = forge_record(db, "handoffs", view.issue.id) or {}
                job["payload"]["auto_repair"] = handoff.get("action") != "take"
                job["payload"]["handoff_version"] = handoff.get("version", "0")
            self._save(run_id, {"version": state["version"], "checks": [], "patch_sha256": None, "decision": None,
                                "note": "", "check_request_id": key, "status": "running", "checking": True,
                                "docker_image": body.docker_image, "error": None}, body.request_id, db)
            queue.save(job, db)
        queue.kick()
        if wait:
            while not queue.paused and not queue.closed:
                current = queue.get(key)
                if current["status"] not in {"queued", "preparing", "running"} or current.get("blocked_reason"):
                    break
                await asyncio.sleep(.1)
        return self._previous_result(run_id, body)

    def save_failure(self, db, job: dict) -> None:
        """与 job 的取消、失败或重启对账共用 db，撤销批准并保留已发生的阶段回执。"""
        row = db.execute("SELECT body FROM issue_reviews WHERE run_id=? ORDER BY version DESC LIMIT 1",
                         (job["run_id"],)).fetchone()
        current = json.loads(row[0]) if row else {}
        if current.get("checking") and current.get("check_request_id") == job["id"]:
            self._save(UUID(job["run_id"]), {**current, "checking": False, "status": "failed",
                       "error_code": job.get("error_code") or "issue_interrupted",
                       "error": job.get("error") or "验收已取消。"}, db=db)

    async def run_job(self, job: dict) -> None:
        """在调度器已认领的租约内执行 job。每次进程前后均写回，未知副作用保留待核对租约。"""
        queue = self.manager.jobs
        if self.manager.worker:
            from agent_harness.execution.containers import active_sandbox
            if active_sandbox.get() is not self.manager.worker.sandbox:
                raise TaskError("worker_scope", "节点验收未进入指定的执行环境，已停止。")
        if job.get("intake"):
            from agent_harness.forge.orders import validate_start
            await validate_start(self.manager.forge, job)
        run_id, request = UUID(job["run_id"]), UUID(job["id"])
        data = job["payload"]
        view, current = self._editable(run_id, data["version"])
        preset = self._authorize(view)
        if (self.manager.run_config.permission_policy.verification == "deny"
                or current["check_request_id"] != job["id"] or data["tree"] != self.manager.projects._ownership(run_id)["snapshot_tree"]
                or data["snapshot"] != payload_digest(view.issue.model_dump(mode="json"))
                or data["policy"] != self.manager.run_config.permission_policy.model_dump(mode="json")):
            raise TaskError("issue_stale", "排队期间验收权限或候选发生变化。")
        if queue.get(job["id"]).get("stop_requested"):
            job.update(status="cancelled", finished_at=now())
            queue.save(job)
            return
        job.update(status="running", phase="准备固定版本", execution_status="running")
        queue.save(job)
        self._active[run_id] = asyncio.current_task()

        captures = set()  # 仅本批次实际落盘的末次截图可证明相同命令和执行侧，重试会清除旧凭据。

        def progress(name, side, result, image=None):
            """为 name 在 side 副本记入启动或 result 终态；可选 image 仅绑定本次检查。"""
            key = (tuple(view.issue.commands[name]), side)
            captures.discard(key)
            if image:
                import hashlib
                item = str(uuid4())
                criteria = [cid for cid, check in issue_bindings(view.issue) if view.issue.commands.get(check) == view.issue.commands[name]]
                with self.store.transaction() as db:
                    current_book = read_book(db, view.issue.id)
                    if len(current_book["materials"]) < 100 and sum(m["bytes"] for m in current_book["materials"]) + len(image) <= 32 * 1024**2:
                        db.execute("INSERT INTO issue_materials VALUES (?,?,?)", (item, current_book["id"], image))
                        current_book["materials"].append(dict(id=item, kind="image", name=name, side=side, at=now(),
                            check_request_id=job["id"], run_id=str(run_id), criterion_id=criteria[0], criteria=criteria,
                            base=view.project.base_commit, revision=view.issue.revision,
                            patch=self.manager.projects._ownership(run_id)["patch_sha256"], share=False, preview="",
                            locations=[], signals=[], sha256=hashlib.sha256(image).hexdigest(), bytes=len(image),
                            mime="image/png" if image.startswith(b"\x89PNG") else "image/jpeg"))
                        write_book(db, current_book, "登记检查截图", item)
                        captures.add(key)
                        if job.get("intake"):
                            # 有意保留由人或其他入口产生的版本冲突，只跟进本次验收自身写入的证据。
                            from agent_harness.forge.store import get, put
                            order = get(db, "intake_orders", job["intake"])
                            if order and order.get("job") == job["id"] and order["version"] + 1 == current_book["version"]:
                                put(db, "intake_orders", order["issue"], dict(order, version=current_book["version"]))
            job["phase"] = name + (" · 原版本" if side == "baseline" else " · 候选")
            data["steps"].append({"name": name, "side": side, "at": now(),
                                  "result": result.model_dump(mode="json") if result else None})
            queue.save(job)

        try:
            async with asyncio.timeout(view.config.limits.run_timeout_seconds):
                results = await run_issue_checks(self.manager.projects, view.project, preset,
                                                 view.config.limits, view.issue.commands, request, progress,
                                                 data["retry_transient"], docker_image=None if self.manager.worker else job["docker_image"])
            for row in results["checks"]:
                argv = tuple(view.issue.commands[row["check"]])
                if (row["status"] != "blocked" and any("{screenshot}" in arg for arg in argv)
                        and any((argv, side) not in captures for side in ("baseline", "candidate"))):
                    row.update(status="blocked", reason="screenshot_missing")
            by_name = {row["check"]: row for row in results["checks"]}
            by_name[None] = {"check": None, "argv": [], "status": "unverified",
                             "reason": "not_configured", "baseline": None, "candidate": None}
            results["checks"] = [{**by_name[name], "criterion_id": cid} for cid, name in issue_bindings(view.issue)]
            book = self.manager.issue_book.get(view.issue.id)
            earlier = [self.read(UUID(x["run_id"])) for x in book["runs"] if x["run_id"] != str(run_id)]
            previous = [s["repair"] for s in earlier if s.get("repair")]
            spent = self.manager.issue_book.spent(book)
            results["repair"] = classify(results["checks"], previous, spent, preset.issue_repeat_limit, view.issue.repair_limit)
            passed = not results["repair"]["failures"]
            job.update(status="completed", execution_status="completed", validation_status="passed" if passed else "unverified",
                       phase="对照完成", finished_at=now())
            with self.store.transaction() as db:
                saved = self._save(run_id, {**current, **results, "status": "complete", "checking": False}, db=db)
                if job.get("intake") and data["auto_repair"] and results["repair"]["eligible"]:
                    # 自动验收也必须在再次派单前重查许可，不能走人工确认过的快捷路径。
                    data["repair_version"] = saved["version"]
                queue.save(job, db)
            if not job.get("intake") and data["auto_repair"] and results["repair"]["eligible"] and not queue.closed:
                from agent_harness.web.jobs import JobRequest
                from agent_harness.web.schemas import FollowupRequest
                # 每次人工验收只允许产生一轮，不替用户授权运行下一批检查。
                key = uuid4()
                try:
                    await queue.enqueue(JobRequest(request_id=key, parent_run_id=run_id, followup=FollowupRequest(
                        request_id=key, prompt="依据失败断言修复工单。", repair_version=saved["version"])),
                        wait_started=False, repair_authority=data["handoff_version"])
                except (Exception, asyncio.CancelledError) as error:
                    job["phase"] = (error.message if isinstance(error, TaskError) and error.code == "repair_revoked"
                                    else "验收完成，自动返修未接纳，请核对队列")
                    queue.save(job)
        except (Exception, asyncio.CancelledError) as error:
            if isinstance(error, TaskError):
                code, message = error.code, error.message
            elif isinstance(error, asyncio.CancelledError):
                code, message = "issue_interrupted", "验收已中断，请核对后重新验收。"
            elif isinstance(error, TimeoutError):
                code, message = "issue_deadline", "本批验收超时，已保留完成的检查。"
            else:
                code, message = "issue_check_failed", "验收未完成，请核对环境与项目配置。"
            job.update(status="needs_review" if code == "issue_cleanup_unknown" else
                       "cancelled" if code == "issue_interrupted" else "failed", error=message,
                       execution_status="cancelled" if code == "issue_interrupted" else "failed",
                       error_code=code, finished_at=now())
            queue.save(job)
        finally:
            self._active.pop(run_id, None)

    def _approved_patch(self, view, state: dict) -> None:
        """核对 view 的补丁、回归与 state 分项证据；条件未覆盖或版本变化时抛 TaskError。"""
        book = self.manager.issue_book.get(view.issue.id)
        if book["state"] != "active" or any(t["blocking"] for t in open_threads(book)):
            raise TaskError("issue_blocked", "请先恢复工单并处理阻塞意见。")
        if not view.project.files or not view.project.patch_available:
            raise TaskError("issue_patch_required", "需要包含实际修改并可读取的补丁。")
        outside = violations(view.issue, view.project.files)
        if outside:
            raise TaskError("issue_out_of_scope", "补丁超出交付范围，请返修并重新验收：" + "、".join(outside[:5]))
        strict = view.issue.verification_mode == "strict"
        if strict or view.issue.commands:
            expected = issue_bindings(view.issue)
            actual = [(row["criterion_id"], row["check"]) for row in state["checks"]]
            if actual != expected or any(row["status"] != "passed" for row in state["checks"] if strict or row["check"]):
                raise TaskError("issue_not_verified", "已绑定的工单检查须全部通过，严格验收还须覆盖每项条件。")
        if needs_ack(view.issue) and not state.get("accept_unverified"):
            raise TaskError("issue_risk_required", "请先确认已审阅未逐项验证的行为与风险。")
        if not state.get("patch_sha256"):
            raise TaskError("issue_patch_required", "缺少已核对的补丁指纹，请重新验证。")
        if view.issue_workflow and view.issue_workflow.build:
            attempts = view.result.issue_build_attempts
            if (not attempts or attempts[-1].repair_attempt != view.result.repair_attempts
                    or attempts[-1].result.status != "passed" or not state.get("candidate_digest")
                    or attempts[-1].result.code_before != state["candidate_digest"]
                    or attempts[-1].result.code_after != state["candidate_digest"]):
                raise TaskError("issue_build_failed", "项目构建须在当前候选代码上通过，请核对构建回执。")
        verification = view.result.verification
        empty = (view.issue_workflow and view.issue_workflow.source == "discovered" and verification
                 and verification.status == "error" and verification.reason == "no_tests")
        if view.verification_kind and (
            verification is None or (verification.status != "passed" and not empty) or not state.get("candidate_digest")
            or verification.code_before != state["candidate_digest"] or verification.code_after != state["candidate_digest"]
        ):
            raise TaskError("issue_regression_failed", "项目回归必须在本次验收的同一份代码上通过。")
        self._authorize(view)
        try:
            self.manager.projects.patch_path(view.run_id)
            owned = self.manager.projects._ownership(view.run_id)
            if state["patch_sha256"] != owned["patch_sha256"] or state["snapshot_tree"] != owned["snapshot_tree"]:
                raise TaskError("issue_stale", "工单对应的补丁发生变化，请重新核对。")
        except (ProjectError, KeyError):
            raise TaskError("issue_snapshot_unavailable", "无法核对工单固定补丁，请刷新后检查。") from None

    def _candidate(self, view, state: dict) -> dict:
        """按照 view 所选模式准备 state 的待审副本，校验最新补丁与实测证据，不写批准记录。"""
        pending = dict(state)
        if view.issue.verification_mode == "standard":
            preset = self._authorize(view)
            identity = candidate_identity(self.manager.projects, view.project, preset)
            if view.issue.commands and state.get("status") == "complete" and any(
                state.get(k) != value for k, value in identity.items()
            ):
                raise TaskError("issue_stale", "验收证据与当前候选不一致，请重新验收。")
            pending.update(identity)
        self._approved_patch(view, pending)
        return pending

    def report(self, run_id: UUID) -> dict:
        """投影 run_id 的真实证据与模型说明，按当前版号预检批准条件，保留历史报告只读。"""
        from agent_harness.issues.report import report
        view = self.manager.get_run(run_id)
        if view.issue is None:
            raise TaskError("issue_unavailable", "此运行没有关联工单。")
        state = self.read(run_id)
        blocked = ""
        try:
            if state["checking"]:
                raise TaskError("issue_busy", "验收正在进行，请等待结束。")
            self._editable(run_id, state["version"])
            # 只读预检回答“人工确认后能否批准”，不伪造用户的决定或保存确认位。
            self._candidate(view, {**state, "accept_unverified": True})
        except TaskError as error:
            blocked = error.message
        return report(view, state, self.manager._read_history(run_id).events, blocked)

    async def decide(self, run_id: UUID, body: IssueDecision) -> dict:
        """为 run_id 落盘 body 的批准、暂缓或退回意见，只有已复验的当前补丁可以批准。"""
        self.manager.get_run(run_id)
        async with self.manager.workspace_action(run_id):
            view, state = self._editable(run_id, body.version)
            if state["checking"]:
                raise TaskError("issue_busy", "验收正在进行，请等待或取消。")
            if body.decision == "return" and not body.note.strip():
                raise TaskError("issue_feedback_required", "请填写退回原因。")
            if body.category and body.decision != "return":
                raise TaskError("issue_feedback_invalid", "仅退回返修时可填写退回类型。")
            state["category"] = body.category
            state["accept_unverified"] = needs_ack(view.issue) and body.decision == "approve" and body.accept_unverified
            if body.decision == "approve":
                state = await asyncio.to_thread(self._candidate, view, state)
            with self.store.transaction() as db:
                book = read_book(db, view.issue.id)
                if body.decision == "approve" and (book["state"] != "active" or any(t["blocking"] for t in open_threads(book))):
                    raise TaskError("issue_blocked", "工单或阻塞意见在批准期间已变化。")
                self._save(run_id, {**state, "decision": body.decision, "note": body.note.strip()}, db=db)
                write_book(db, book, {"approve": "批准候选", "return": "退回返修", "defer": "暂缓审阅"}[body.decision],
                           body.note.strip() or str(run_id))
            return self.read(run_id)

    def require_approval(self, run_id: str) -> None:
        """顶层采纳前检查 run_id 的最新工单决定和原始补丁；普通代码运行沿用既有采纳流程。"""
        view = self.manager.get_run(UUID(run_id))
        if not view.issue:
            return
        state = self.read(view.run_id)
        if state["decision"] != "approve" or self.manager.conversations.store.read(view.session_id).run_ids[-1] != view.run_id:
            raise TaskError("issue_approval_required", "请先在工单验收中批准最新一版补丁。")
        self._approved_patch(view, state)


def install_issue_routes(app, manager) -> None:
    """给 app 挂载 manager 的工单审阅接口，共用现有同源及桌面认证。"""
    from agent_harness.issues.routes import install
    install(app, manager)

    @app.get("/api/runs/{run_id}/issue")
    async def review(run_id: UUID) -> dict:
        """返回 run_id 已保存的分项证据和人工决定，历史轮同样可读。"""
        if manager.get_run(run_id).issue is None:
            raise TaskError("issue_unavailable", "此运行没有关联工单。")
        return manager.issues.read(run_id)

    @app.get("/api/runs/{run_id}/issue/report")
    async def repair_report(run_id: UUID) -> dict:
        """返回 run_id 的只读报告，按需核验本地固定版本；不执行命令或请求模型。"""
        return await asyncio.to_thread(manager.issues.report, run_id)

    @app.post("/api/runs/{run_id}/issue/checks")
    async def checks(run_id: UUID, body: CheckRequest, wait: bool = True) -> dict:
        """明确确认 run_id 当前验收版本 body 后执行对照，页面断开仍等待清理和落盘。"""
        return await asyncio.shield(asyncio.create_task(manager.issues.check(run_id, body, wait)))

    @app.post("/api/runs/{run_id}/issue/decision")
    async def decision(run_id: UUID, body: IssueDecision) -> dict:
        """把人工决定 body 绑定到 run_id 的证据版本，写回目标目录仍需单独确认。"""
        return await manager.issues.decide(run_id, body)
