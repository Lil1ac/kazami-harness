"""一个队列作业串行推进提议、回放、开发配对和一次独立验收。每个阶段都从数据库重新领取。"""

import asyncio

from agent_harness.guidance import Strategy, digest
from agent_harness.runtime.runner import AgentStopped
from agent_harness.work.tasks import TaskError
from ..library import get, put, require, save_content
from ..protocol import Arm, Protocol
from .comparison import comparison
from .evidence import development_records, feedback, replay_report
from .generator import generate, records_for_round
from .service import check_plan, pending
from .state import linked, prior, result_digest, verify, winner


def owned(db, key, job):
    """在 db 领取 key 最新状态，仅允许仍持有 job 的消费者写入，避免旧作业越过暂停或恢复。"""
    item = get(db, "evolution", key)
    require(item["job"] == job and item["status"] == "running", "进化作业已失去执行权。")
    return item


def advance(item, kept):
    """按 kept 更新 item。None 表示没有真实触发的开发证据，仅占一代，不增加或清零连续未提升次数。"""
    config = item["plan"]["config"]
    if kept:
        item.update(best=len(item["rounds"]), stale=0)
    elif kept is False:
        item["stale"] += 1
    if item["stale"] >= config["patience"]:
        item["stop"] = "连续未提升，已结束调优。"
    elif len(item["rounds"]) >= config["rounds"]:
        item["stop"] = "已达到最大代数。"
    if not item["stop"]:
        item["stage"] = "generate"
    elif item["best"]:
        item["stage"] = "test"
    else:
        item.update(stage="done", reason="开发集没有可保留的策略，未使用留出题。")


def screen(item, records, *, target="repair"):
    """按 target 对 item 的提议去重，默认在修复轨迹 records 上回放，审阅仅校验有效指令。筛选不通过只占代数。"""
    draft = item.pop("draft")
    proposal = draft["proposal"]
    row = dict(**draft, number=len(item["rounds"]) + 1, parent=item["best"], status="screened",
               digest=None, replay=None, reason=None, batch_id=None)
    if target == "review":
        from .review.experiment import screen_review
        screen_review(item, row)
    elif not proposal:
        row["reason"] = "提议不符合策略格式或包含未允许的动作。"
    else:
        strategy = Strategy.model_validate(proposal["strategy"])
        row["digest"] = digest(strategy)
        seen = {r["digest"] for r in item["rounds"]}
        if item["plan"]["baseline"]:
            seen.add(digest(Strategy.model_validate(item["plan"]["baseline"])))
        if row["digest"] in seen:
            row["reason"] = "与已有策略重复。"
        else:
            row["replay"] = replay_report(records, strategy, row["analysis"])
            if not row["replay"]["failed_hits"]:
                row["reason"] = "在失败轨迹上没有可触发的执行请求。"
    item["rounds"].append(row)
    if row["reason"]:
        row["status"] = "discarded"
        advance(item, None)
    else:
        item["stage"] = "dev"


def protocol(item):
    """从 item 冻结当代对照。开发时比较直接父策略，最终对照始终使用最初项目版本。"""
    plan, split = item["plan"], item["stage"]
    config = plan["config"]
    if split == "dev":
        row = item["rounds"][-1]
        base, test = winner(item), row["proposal"]["strategy"]
        name = f"自进化 · 第 {row['number']} 代"
        require(row["digest"] == digest(Strategy.model_validate(test)), "待测策略摘要不符。")
    else:
        base, test, name = plan["baseline"], winner(item), "自进化 · 独立验收"
    return Protocol(name=name, mode="agent", split=split, cases=config[split + "_cases"],
                    groups=[Arm(id="baseline", guidance=base), Arm(id="candidate", guidance=test)],
                    **{k: config[k] for k in ("repeats", "max_seconds", "max_known_tokens", "max_model_calls",
                                               "max_cost_cents", "max_cost_credits")})


def bind(lab, item, prepared):
    """将 prepared 新配对或可恢复批次绑定到 item 的当前作业，返回批次号。控制请求已到达时返回 None。"""
    with lab.store.transaction() as db:
        latest = owned(db, item["id"], item["job"])
        if latest["control"]:
            return None
        verify(lab.manager, db, latest)
        plan = latest["plan"]
        ref = pending(latest)
        if prepared:
            require(latest["stage"] == item["stage"] and (not ref or not ref.get("batch_id")),
                    "这一代已绑定配对。")
            require(prepared["bindings"] == plan["bindings"][item["stage"]]
                    and prepared["environment"] == plan["environment"] and prepared["services"] == plan["services"]
                    and all(all(v[k] == plan["engine"][k] for k in ("config", "plugins", "provider", "model"))
                            for v in prepared["plans"].values()), "评测条件与批准的方案不同。")
            batch = put(db, "batch", dict(prepared, status="queued", job=latest["job"],
                                          evolution_id=latest["id"], prior=prior(db, latest)))
            if item["stage"] == "test":
                ref = latest["final"] = dict(parent=latest["best"])
            ref.update(batch_id=batch["id"], batch_digest=batch["digest"], status="testing")
            put(db, "evolution", latest)
        else:
            batch = linked(db, latest, ref)
            if batch["status"] == "completed":
                return batch["id"]  # 在结算与择优之间中断，直接核对已有成绩。
            require(batch["status"] == "paused", "该配对不可重复启动。")
            prior(db, latest)
            put(db, "batch", dict(batch, status="queued", job=latest["job"], control=None, reason=None))
        return batch["id"]


def settle(db, item, batch):
    """把已完成 batch 的结果交给宿主判定，并将开发反馈保存在 db。留出成绩只用于决策，不再回到生成。"""
    ref = pending(item)
    result = comparison(batch)
    ref["result_digest"] = result_digest(batch)
    if item["stage"] == "test":
        ref.update(status="accepted" if result["eligible"] else "failed")
        item.update(stage="done", reason=None if result["eligible"] else "独立验收未达到启用要求。")
        return
    if not result["pairs"]:
        item.update(status="blocked", reason="开发配对不可比较。" + " ".join(result["reasons"]))
        ref.update(status="invalid", reason=item["reason"])
        return
    records = development_records(db, batch)
    rank_development(item, result, records)
    item["recent"] = save_content(db, records)


def rank_development(item, result, records):
    """依同一规则用有效开发配对 result 更新 item；向 records 补充同题退化标记供下一代聚类。"""
    ref = item["rounds"][-1]
    kept = result["keep"]
    reason = "实际触发后新增交付，且无逐题退化。" if result["improved"] else "补丁正确数增加，继续验证交付。"
    if not kept:
        reason = " ".join(result["reasons"]) or "未观察到触发后的质量提升。"
    ref.update(status="kept" if kept else "discarded", reason=reason, feedback=feedback(result, records))
    advance(item, kept if result["triggered"] else None)


async def pair(lab, item):
    """为 item 当前阶段在 lab 运行或恢复一次配对。暂停保留试次，不能对账时禁止下一代。"""
    ref = pending(item)
    prepared = None
    if not ref or not ref.get("batch_id"):
        prepared = await asyncio.to_thread(lab.build, protocol(item))
    key = bind(lab, item, prepared)
    if key is None:
        return
    with lab.store.transaction() as db:
        batch = get(db, "batch", key)
    if batch["status"] != "completed":
        await lab.run(key, item["job"])
    with lab.store.transaction() as db:
        latest = owned(db, item["id"], item["job"])
        batch = linked(db, latest, pending(latest))
        if batch["status"] == "completed":
            settle(db, latest, batch)
        else:
            require(batch["status"] in {"cancelled", "paused", "blocked"}, "实验终态异常。")
            latest.update(status=batch["status"], reason=batch["reason"])
            if latest["control"] == "cancel":
                latest.update(status="cancelled", reason="用户终止。")
        if latest["status"] != "running":
            latest.update(control=None, version=latest["version"] + 1)
        put(db, "evolution", latest)


async def run(lab, key, job):
    """执行 lab 中 key 绑定的 job，按阶段保存结果。返回暂停或终态记录；未结算的请求由恢复逻辑隔离。"""
    with lab.store.transaction() as db:
        item = get(db, "evolution", key)
        require(item["status"] == "queued" and item["job"] == job, "任务已有消费者。")
        put(db, "evolution", dict(item, status="running"))
    try:
        await asyncio.to_thread(check_plan, lab, item["plan"])
        while True:
            with lab.store.transaction() as db:
                item = get(db, "evolution", key)
                if item["status"] != "running" or item["job"] != job:
                    return item
                if item["control"] or item["stage"] == "done":
                    state = {"pause": "paused", "cancel": "cancelled", None: "completed"}[item["control"]]
                    return put(db, "evolution", dict(item, status=state, version=item["version"] + 1, control=None))
                verify(lab.manager, db, item)
                if item["stage"] == "screen":
                    screen(item, records_for_round(db, item), target=item["plan"]["target"])
                    put(db, "evolution", item)
                    continue
            if item["stage"] == "generate":
                await generate(lab, item)
            elif item["plan"]["target"] == "review":
                from .review.experiment import review_step
                await review_step(lab, item)
            else:
                await pair(lab, item)
    except (TaskError, AgentStopped, ValueError, OSError, RuntimeError) as exc:
        reason = exc.message if isinstance(exc, TaskError) else (
            exc.reason if isinstance(exc, AgentStopped) else "进化任务异常，已停止后续调用。")
        with lab.store.transaction() as db:
            item = owned(db, key, job)
            ref = pending(item)
            if ref and ref.get("batch_id"):
                batch = get(db, "batch", ref["batch_id"])
                if batch["status"] in {"queued", "running"}:
                    put(db, "batch", dict(batch, status="blocked", reason=reason, control=None))
            return put(db, "evolution", dict(item, status="blocked", version=item["version"] + 1,
                                             reason=reason, control=None))
