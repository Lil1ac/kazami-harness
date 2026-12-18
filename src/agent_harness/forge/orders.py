"""自动接单的持久接力。每次只认领一项确定未执行的动作，复用人工提交的队列与验收事务。"""

import json
from uuid import UUID, uuid5

from agent_harness.issues.service import read_book
from agent_harness.schemas import IssueDraft
from agent_harness.work.tasks import TaskError
from .intake import authorize, check_preview
from .models import ImportRequest
from .store import get, notice, put


def guard(forge, db, order: dict) -> tuple[dict, dict]:
    """在 db 内核对 order 所属项目、授权、工单版本和操作归属，返回规则与工单，人工接手后拒绝。"""
    current = get(db, "intake_orders", order["issue"], True)
    rule = authorize(forge, db, order)
    book = read_book(db, order["issue"])
    forge.manager.issue_book.visible(db, book)
    latest = book["runs"][-1]["run_id"] if book["runs"] else None
    if (current != order or rule["intake"]["mode"] != "start" or book["state"] != "active"
            or book["project_id"] != order["project"] or book["base_commit"] != order["base"]
            or book["version"] != order["version"] or book["revisions"][-1]["revision"] != order["revision"]
            or latest != order.get("run") or get(db, "handoffs", order["issue"])):
        raise TaskError("intake_changed", "工单或接手状态已变化，请人工确认下一步。")
    return rule, book


def _checks(forge, rule: dict, snapshot: dict) -> bool:
    """检查 snapshot 全部绑定是否位于 rule 明确选定的集合，严格审批和逐项询问模式不得自动执行。"""
    config = forge.manager.run_config
    return bool(snapshot["commands"] and set(snapshot["commands"]) <= set(rule["intake"]["checks"])
                and config.permission_policy.verification == "allow" and config.permission_mode == "workspace_edit")


def bind(forge, db, job: dict, order: dict) -> None:
    """在写入 job 的同一 db 事务中消耗 order，固定作业、运行和下一版工单编号。回滚时两者均不生效。"""
    rule, book = guard(forge, db, order)
    verifying = job.get("kind") == "issue_validation"
    if verifying:
        if (order["stage"] != "await_checks" or order["run"] != job["run_id"]
                or not _checks(forge, rule, book["revisions"][-1])):
            raise TaskError("intake_checks", "自动验收条件已改变。")
    elif (order["stage"] not in {"ready", "repair"} or job["payload"]["issue_snapshot"] != book["revisions"][-1]
          or bool(job["payload"]["create"]) != (order["stage"] == "ready")):
        raise TaskError("intake_changed", "自动修复目标已改变。")
    job["intake"] = order["issue"]
    put(db, "intake_orders", order["issue"], dict(order, stage="checking" if verifying else "queued",
        job=job["id"], run=job["run_id"], version=book["version"] + int(not verifying)))


async def validate_start(forge, job: dict) -> None:
    """真实执行 job 之前从受信任来源重读，排队后转派、关闭、评论或基线发生变化均交回人工。"""
    with forge.store.transaction() as db:
        order = get(db, "intake_orders", job["intake"], True)
        rule, book = guard(forge, db, order)
        if (order.get("job") != job["id"] or order["stage"] not in {"queued", "checking"}
                or order["stage"] == "checking" and not _checks(forge, rule, book["revisions"][-1])):
            raise TaskError("intake_changed", "当前作业已失去自动处理授权。")
    source = forge.manager.plan.get("issue.source." + order["source"])(forge, order["project"])
    preview = await source.read(ImportRequest(url=order["url"], source=order["source"]))
    check_preview(dict(order, id=order["key"]), rule, preview)
    if preview.version != order["preview"]:
        raise TaskError("intake_changed", "来源内容或基线已变更，已停止自动处理，请核对后再修复。")
    with forge.store.transaction() as db:
        guard(forge, db, order)


def finish(forge, db, job: dict) -> None:
    """按 job 终态在 db 内决定是否允许下一步。等待输入、停止和未知结果都不自动续跑。"""
    order = get(db, "intake_orders", job["intake"])
    if not order or order.get("job") != job["id"] or order["stage"] not in {"queued", "checking"}:
        return
    stage, reason = "done", ""
    if job["status"] == "completed" and not job.get("stop_requested"):
        if order["stage"] == "queued":
            stage = "await_checks"
        elif job["payload"].get("repair_version") is not None:
            stage = "repair"
            order["repair_version"] = job["payload"]["repair_version"]
    elif job["status"] in {"failed", "needs_review"}:
        stage, reason = "blocked", job.get("error") or "自动处理未完成，请核对后接手。"
    put(db, "intake_orders", order["issue"], dict(order, stage=stage, reason=reason))
    if not (get(db, "repository_bindings", order["project"]) or {}).get("enabled") and job["status"] != "cancelled":
        notice(db, order["issue"], job["id"], "自动验收已结束" if job.get("kind") else "自动修复已结束",
               reason or job["title"], job["run_id"] if job["status"] == "completed" else None)


async def _dispatch(forge, order: dict) -> None:
    """把一项 order 转成内部请求。超时单位秒，预算只缩小，禁用任意命令、外部工具与隐式技能。"""
    from agent_harness.web.jobs import JobRequest
    from agent_harness.web.issues import CheckRequest
    from agent_harness.web.schemas import CreateRunRequest, FollowupRequest, RunConfigPatch
    manager = forge.manager
    with forge.store.transaction() as db:
        rule, book = guard(forge, db, order)
        policy = rule["intake"]
        snapshot = book["revisions"][-1]
        if order["stage"] == "await_checks" and not _checks(forge, rule, snapshot):
            put(db, "intake_orders", order["issue"], dict(order, stage="done", reason="请人工核对验收条件和执行权限。"))
            return
    key = UUID(order["request"])
    if order["stage"] == "await_checks":
        run = UUID(order["run"])
        request = CheckRequest(request_id=uuid5(key, "checks:" + str(run)), version=0)
        await manager.issues.check(run, request, wait=False, intake=order)
        return
    if order["stage"] == "repair":
        key = uuid5(key, "repair:" + order["run"])
        follow = FollowupRequest(request_id=key, prompt="根据已核对的失败证据返修。", repair_version=order["repair_version"])
        action = JobRequest(request_id=key, parent_run_id=UUID(order["run"]), followup=follow)
    else:
        config = manager.run_config
        limits = config.limits
        tools = [t for t in config.tools if t in {"read_file", "list_files", "search_files", "write_file", "edit_file"}]
        if not set(tools) & {"write_file", "edit_file"}:
            raise TaskError("intake_readonly", "项目没有启用文件编辑工具，请人工接手。")
        patch = RunConfigPatch(mcp_tools=[], skills=[], skill_auto=False, tools=tools, auto_repair=policy["repairs"] > 0,
            limits=dict(max_model_turns=min(limits.max_model_turns, policy["turns"]),
                        max_tool_calls=min(limits.max_tool_calls, policy["tools"]),
                        run_timeout_seconds=min(limits.run_timeout_seconds, policy["seconds"])))
        draft = IssueDraft.model_validate({name: snapshot[name] for name in IssueDraft.model_fields})
        create = CreateRunRequest(issue_id=UUID(book["id"]), project_id=book["project_id"], execution_mode="isolated",
                                  base_ref=book["base_commit"], prompt=snapshot["description"], issue=draft, config=patch)
        action = JobRequest(request_id=key, create=create)
    await manager.jobs.enqueue(action, wait_started=False, intake=order)


async def drain(forge) -> None:
    """扫描已提交且待派发的意图。空闲时不发请求，队列满留待下一轮，其他异常停在可见的人工处理状态。"""
    queue = forge.manager.jobs
    if forge.drain_lock.locked() or queue.paused or queue.closed or forge.manager._closing:
        return
    async with forge.drain_lock:
        with forge.store.transaction() as db:
            orders = [json.loads(row[0]) for row in db.execute(
                "SELECT body FROM intake_orders WHERE json_extract(body,'$.stage') IN ('ready','await_checks','repair') "
                "ORDER BY rowid LIMIT 20")]
        for order in orders:
            if queue.paused or queue.closed or forge.manager._closing:
                break
            try:
                await _dispatch(forge, order)
            except Exception as error:
                if isinstance(error, TaskError) and error.code in {"queue_full", "service_closing"}:
                    break
                # 接纳事务如果已经提交，绝不因后续响应异常把已接纳的作业改成未派发。
                message = error.message if isinstance(error, TaskError) else "无法接纳自动处理，请核对项目、模型配置和队列。"
                with forge.store.transaction() as db:
                    if get(db, "intake_orders", order["issue"]) == order:
                        put(db, "intake_orders", order["issue"], dict(order, stage="blocked", reason=message))
                        notice(db, order["issue"], order["request"], "自动处理暂停", message)
