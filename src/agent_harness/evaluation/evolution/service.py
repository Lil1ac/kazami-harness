"""自进化全程只占用一个评测作业。人工决策和新工单策略切换均在项目事务内进行。"""

from uuid import uuid4

from agent_harness.work.tasks import TaskError, now
from ..budget import validate_billing_config
from ..datasets import environment
from ..engine import fingerprint
from ..executors import composition, configure
from ..library import get, put, require, save_content
from ..protocol import Arm
from .evidence import available, check_source, evidence, exclude, profile
from .models import Command, Plan
from .state import (
    active_stamp, current, linked, pending_activation, policy_digest, prior, project_fingerprint, registry,
    usage, verdict, verify, winner,
)


def engine(lab, config):
    """按 lab 解析 config 固定的模型与可选费率，返回公开执行摘要、运行配置与费率。"""
    from .review.models import ReviewPlan
    if isinstance(config, ReviewPlan):
        from .review.evidence import review_engine
        return review_engine(lab, config)
    arm = Arm(id="generator")
    cfg = configure(lab.config, arm, "agent")
    tariff = None
    if config.max_cost_cents or config.max_cost_credits:
        tariff = validate_billing_config(cfg, credits=bool(config.max_cost_credits))
    identity = composition(lab.config, arm, "agent")
    if tariff:
        identity["pricing"] = fingerprint([tariff.unit, tariff.model, tariff.rates, tariff.reserve,
                                           sorted(tariff.response_ids or [])])
    return identity, cfg, tariff


def bindings(lab, config, env):
    """根据 config 和环境摘要 env 在 lab 查验两个分区的题目与证书，返回按分区保存的快照。"""
    return {split: lab.bindings(cases, split, "agent", env)
            for split, cases in (("dev", config.dev_cases), ("test", config.test_cases))}


def check_plan(lab, plan):
    """重新核对 lab 当前环境、题目、模型与 plan，恢复或启用前不允许悄悄换题、换模型或改变计价。"""
    if plan["target"] == "review":
        from .review.evidence import check_conditions
        return check_conditions(lab, plan)
    config = Plan.model_validate(plan["config"])
    require(environment() == plan["environment"] and engine(lab, config)[0] == plan["engine"]
            and lab.plan.snapshot()["services"] == plan["services"], "模型、插件或环境已变化，请重新评估。")
    require(bindings(lab, config, plan["environment"]) == plan["bindings"], "题目或预检证书已变化。")


def create(manager, config: Plan):
    """按 config 从 manager 冻结一个不发单的计划，返回可确认的详情。跨项目、同源题和失效证书都拒绝。"""
    lab = manager.lab
    from .feedback import source_proof
    require(not config.source.related or config.source.proof, "联合复盘需要先核对来源摘要。")
    project, runs, known = evidence(manager, config.source)
    analysis = profile(runs)
    env = environment()
    bound = bindings(lab, config, env)
    identity = engine(lab, config)[0]
    with lab.store.transaction() as db:
        request = config.model_dump(mode="json")
        check_source(manager, db, request["source"], for_evaluation=True)
        require(source_proof(db, request["source"]) == known.get("state"), "复盘来源已变化，请重新核对。")
        dev = [get(db, "case", key) for key in config.dev_cases]
        test = [get(db, "case", key) for key in config.test_cases]
        exclude(dev, known)
        require(all(c["project"] == project for c in dev) and all(available(c, project, known) for c in test),
                "开发集、留出集须与来源同项目，留出题不得与来源或开发题同源。")
        builtin = False
        if config.source.batch_id:
            origin = get(db, "batch", config.source.batch_id)
            builtin = all(b["builtin"] for b in origin["bindings"].values())
            require(all(b["builtin"] == builtin for b in origin["bindings"].values()), "来源不可混合演示和真实题。")
        require(all(("builtin" in c["artifacts"]) == builtin for c in dev + test), "来源和题目不能混用演示和真实项目。")
        state = current(db, project)
        path = None if builtin else manager.issue_book.preset(project).path
        base = None if builtin else active_stamp(db, project, path)
        require(base or not state["stack"], "项目目录与启用记录不同，请先回滚。")
        plan = dict(target="repair", config=request, project=project, epoch=state["epoch"], baseline=base["strategy"] if base else None,
                    workspace=None if builtin else project_fingerprint(path), environment=env, engine=identity,
                    bindings=bound, services=lab.plan.snapshot()["services"], evidence=save_content(db, runs),
                    analysis=analysis, source_state=known.get("state"))
        item = register_plan(db, plan)
    return detail(manager, item["id"])


def register_plan(db, plan):
    """在事务 db 冻结完整 plan，返回未获发单授权的初态，修复与审阅共用状态机。"""
    return put(db, "evolution", dict(
        plan=plan, digest=fingerprint(plan), version=1, status="ready", stage="generate", created=now(),
        best=0, stale=0, rounds=[], final=None, seconds=0, ledger=[], control=None, reason=None, job=None,
        history=[], active_digest=None, stop=None,
    ))


def pending(item):
    """返回 item 尚待运行或结算的配对引用，在生成阶段和终态返回 None。"""
    if item["stage"] == "test":
        return item["final"]
    if item["stage"] == "dev":
        return item["rounds"][-1]
    return None


def detail(manager, key):
    """读出 key 的审批证据和合并用量。若来源在回收站，仅保留当前策略撤销所必需的字段。"""
    with manager.lab.store.transaction() as db:
        item = get(db, "evolution", key)
        plan = item["plan"]
        epoch = current(db, plan["project"], plan["target"])["epoch"]
        if plan["target"] == "review":
            from .review.evidence import display
            return display(manager, db, item, epoch)
        try:
            check_source(manager, db, plan["config"]["source"])
        except TaskError as exc:
            if exc.code not in {"issue_hidden", "issue_missing"} or item["status"] not in {"active", "rolled_back"}:
                raise
            return dict(target="repair", id=item["id"], version=item["version"], digest=item["digest"], status=item["status"],
                        project=plan["project"], active_digest=item["active_digest"], current_epoch=epoch,
                        plan=None, history=[], rounds=[])
        spent = usage(db, item)
        final = verdict(db, item)
        progress = None
        ref = pending(item)
        if ref and ref.get("batch_id"):
            batch = linked(db, item, ref)
            progress = dict(done=len(batch["trials"]), total=len(batch["schedule"]), status=batch["status"])
        return dict(item, target="repair", project=plan["project"], current_epoch=epoch, usage=spent, progress=progress,
                    comparison=final, eligible=bool(
                        pending_activation(item, epoch) and not spent["pending"] and final and final["eligible"]
                    ))


def decide(manager, db, item, cmd: Command):
    """在 db 事务中按 cmd 对 item 作唯一决定。manager 提供来源授权，历史和项目指针一并写入。"""
    require(cmd.note.strip(), "请填写决定依据。")
    plan, action = item["plan"], cmd.action
    state = current(db, plan["project"], plan["target"])
    stack = state["stack"]
    if action == "reject":
        if plan["target"] == "repair":
            check_source(manager, db, plan["config"]["source"])
        require(item["status"] in {"ready", "completed", "blocked"}, "实验执行中或决定已生效。")
        item["status"] = "rejected"
    elif action == "activate":
        verify(manager, db, item)
        require(plan["workspace"] is not None and item["status"] == "completed" and item["best"]
                and item["final"] and item["final"].get("result_digest"), "仅已完成独立验收的真实项目可启用。")
        prior(db, item)
        require(verdict(db, item)["eligible"], "独立配对未通过完整性、质量或成本要求。")
        if stack:
            previous = get(db, "evolution", stack[-1])
            put(db, "evolution", dict(previous, status="superseded", version=previous["version"] + 1))
        stack.append(item["id"])
        item.update(status="active", active_digest=policy_digest(plan["target"], winner(item, plan["target"])))
    else:
        require(action == "rollback" and item["status"] == "active" and stack and stack[-1] == item["id"],
                "只能回滚当前项目正在使用的版本。")
        stack.pop()
        if stack:
            previous = get(db, "evolution", stack[-1])
            put(db, "evolution", dict(previous, status="active", version=previous["version"] + 1))
        item["status"] = "rolled_back"
    if action != "reject":
        state = put(db, registry(plan["target"]), dict(state, epoch=state["epoch"] + 1, stack=stack))
    item["history"].append(dict(action=action, note=cmd.note.strip(), at=now(), epoch=state["epoch"],
                                active=stack[-1] if stack else None))


def command(manager, key, cmd: Command):
    """执行 manager 下 key 的版本化 cmd，启动和继续均要求明确确认，暂停与取消传递到当前配对。"""
    lab, action = manager.lab, cmd.action
    if action in {"start", "resume", "activate"}:
        with lab.store.transaction() as db:
            plan = get(db, "evolution", key)["plan"]
        check_plan(lab, plan)
    with lab.store.transaction() as db:
        item = get(db, "evolution", key)
        require(item["version"] == cmd.version and item["digest"] == cmd.digest, "任务已更新，请刷新后确认。")
        if action in {"start", "resume"}:
            require(cmd.confirmed, "请确认模型调用和本轮总预算。" if plan["target"] == "review"
                    else "请确认模型调用、代码执行和本轮总预算。")
            require(item["status"] == ("ready" if action == "start" else "paused"), "当前任务不能启动或继续。")
            verify(manager, db, item)
            prior(db, item)
            if action == "start" and plan["target"] == "review":
                from .review.evidence import check_splits
                check_splits(db, plan["bindings"], register=True)
            item.update(status="queued", job=str(uuid4()), control=None, reason=None)
            title = "审阅进化 · " if plan["target"] == "review" else "自进化 · "
            lab.enqueue(db, manager.jobs, item, action, title + plan["project"], evolution=True)
        elif action in {"pause", "cancel"}:
            busy = item["status"] in {"queued", "running"}
            require((busy and item["control"] != "cancel") or
                    (action == "cancel" and item["status"] in {"ready", "paused", "blocked"}), "当前操作不可用。")
            if busy:
                item["control"] = action
            else:
                item.update(status="cancelled", reason="已终止。", control=None)
            ref = pending(item)
            if ref and ref.get("batch_id"):
                batch = linked(db, item, ref)
                if batch["status"] in {"running", "queued"}:
                    put(db, "batch", dict(batch, control=action))
                elif action == "cancel" and batch["status"] == "paused":
                    put(db, "batch", dict(batch, status="cancelled", control=None))
        else:
            decide(manager, db, item, cmd)
        put(db, "evolution", dict(item, version=item["version"] + 1))
    return detail(manager, key)


def reconcile(db, job):
    """在 db 收口中断的进化 job。未知请求或已执行却缺产物的试次不自动重发，安全边界可人工恢复。"""
    item = get(db, "evolution", job["evolution_id"], False)
    if not item or item["job"] != job["id"] or item["status"] not in {"queued", "running"}:
        return
    ref = pending(item)
    unsafe = any(r["status"] in {"reserved", "unknown"} for r in item["ledger"])
    state = "cancelled" if job["status"] == "cancelled" or item["control"] == "cancel" else "paused"
    if ref and ref.get("batch_id"):
        batch = get(db, "batch", ref["batch_id"])
        unsafe |= bool(batch["active"] and not batch["saved"]) or batch["status"] == "blocked"
        unsafe |= any(r["status"] in {"unknown", "reserved"} for r in batch["ledger"])
        if batch["status"] in {"queued", "running"}:
            put(db, "batch", dict(batch, status="blocked" if unsafe else state, control=None))
    if unsafe:
        state = "blocked"
    put(db, "evolution", dict(item, status=state, version=item["version"] + 1, control=None,
                              reason="队列中断，存在未核实的调用或产物。" if unsafe else "进化作业已中断。"))
