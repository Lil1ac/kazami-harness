"""审阅实验按单个无工具请求推进。审阅和可选的根因复核各自结算，暂停时不丢已完成意见。"""

import asyncio
import time
from uuid import NAMESPACE_URL, uuid5

from agent_harness.review.analysis import _structured_reply, review_messages
from agent_harness.review.strategy import ReviewStrategy, digest
from agent_harness.work.tasks import TaskError
from ...engine import fingerprint
from ...library import content, get, put, require, save_content
from ...review_routes import blind_request, decisions_for, file_info, judge_request, load_material, valid_position
from ...review_scoring import Findings, score
from ..generator import request
from ..runner import advance, owned
from ..service import pending
from ..state import verify, winner
from .clustering import record, signals
from .comparison import ARMS, compare
from .evidence import reserve_test, review_engine, sample_case
from .models import ReviewPlan


def screen_review(item, row):
    """对 item 本代 row 重新编译策略，剔除无效、重复以及与基线相同的候选，记录变动字段。"""
    if not row["proposal"]:
        row["reason"] = "未得到合法的结构化审阅策略。"
        return
    policy = row["proposal"]["strategy"]
    row["digest"] = digest(ReviewStrategy.model_validate(policy))
    previous = {r["digest"] for r in item["rounds"]}
    previous.add(digest(ReviewStrategy.model_validate(item["plan"]["baseline"])))
    if row["digest"] in previous:
        row["reason"] = "有效审阅指令与已有版本重复。"
    parent = winner(item, "review")
    row["changes"] = {k: [parent[k], v] for k, v in policy.items() if parent[k] != v}


def schedule(item, split, generation):
    """为 item 的 split 分区和 generation 代次构造稳定的配对顺序；同题重复时交换先后。"""
    config = item["plan"]["config"]
    result = []
    for repeat in range(config["repeats"]):
        for index, sample in enumerate(config[split + "_cases"]):
            for arm in (ARMS if (index + repeat) % 2 == 0 else reversed(ARMS)):
                key = str(uuid5(NAMESPACE_URL, f"{item['id']}/{generation}/{split}/{sample}/{repeat}/{arm}"))
                result.append(dict(sample=sample, repeat=repeat, arm=arm, slot=key))
    return result


def policies(item, split, ref):
    """返回 item 的 ref 配对两份校验后策略。开发使用直接父代，独立验收只使用初始基线和胜出版本。"""
    baseline = item["plan"]["baseline"]
    if split == "test":
        require(item["best"] and ref["parent"] == item["best"], "入选代次不符。")
        candidate = winner(item, "review")
    else:
        parent = ref["parent"]
        baseline = item["rounds"][parent - 1]["proposal"]["strategy"] if parent else baseline
        candidate = ref["proposal"]["strategy"]
        require(ref["digest"] == digest(ReviewStrategy.model_validate(candidate)), "审阅候选被修改。")
    return {arm: ReviewStrategy.model_validate(policy) for arm, policy in zip(ARMS, (baseline, candidate))}


def evidence_digest(item, split, ref):
    """把 item 当前 split 的 ref 策略、试次、计量与方案绑定，独立验收时还覆盖所有先前开发证据。"""
    prior = [r["result_digest"] for r in item["rounds"] if r.get("result_digest")] if split == "test" else []
    return fingerprint([item["digest"], split, prior, ref["parent"], ref["trials"],
                        [digest(p) for p in policies(item, split, ref).values()], item["ledger"][:ref["entries"]]])


def trial(slot, policy, report, artifact, receipts, elapsed):
    """将 slot 的 policy 与 report、内容地址 artifact、receipts 及累计 elapsed 毫秒合成可比且无源码的结果。"""
    charges = [r["charge"] for r in receipts if r["unit"]]
    require(receipts and all(r["model"] and r["status"] == "settled" for r in receipts), "缺少审阅模型回执。")
    return dict(**slot, digest=digest(policy), artifact=artifact, metrics=report["metrics"],
                signals=list(dict.fromkeys(v["reason"] for v in signals(report))),
                tokens=sum(r["tokens"] for r in receipts), cost=sum(charges) if charges else None,
                calls=len(receipts), elapsed_ms=elapsed)


def audit(db, item):
    """在 db 重新核对 item 的每代试次和留出结论。版本、回执、有效费用或评分不一致时不允许发布。"""
    final = item["final"]
    if not final or not final.get("result_digest"):
        return None
    require(final["entries"] == len(item["ledger"]) and item["digest"] == fingerprint(item["plan"]),
            "进化总账或计划不完整。")
    by_slot = {}
    for entry in item["ledger"]:
        if entry["status"] == "not_sent":
            continue
        require(entry["status"] == "settled" and not entry["error"], "请求未结算。")
        by_slot.setdefault(entry["slot"], []).append(entry)
    require(len({c["model"] for c in item["ledger"] if c["status"] == "settled" and c["model"]}) <= 1,
            "审阅模型回执不一致。")
    parent = 0
    for ref in [*item["rounds"], final]:
        split = "test" if ref is final else "dev"
        require(ref["parent"] == parent, "策略父版本异常。")
        if not ref.get("result_digest"):
            require(ref["status"] == "discarded", "缺少已保留策略的证据。")
            continue
        require(ref["result_digest"] == evidence_digest(item, split, ref), "配对证据已变化。")
        arms = policies(item, split, ref)
        order = schedule(item, split, ref.get("number", parent))
        require(len(ref["trials"]) == len(order), "审阅试次数量与计划不符。")
        for slot, row in zip(order, ref["trials"]):
            calls = by_slot.get(slot["slot"], [])
            report = content(db, row["artifact"])
            require([c["purpose"] for c in calls] == (["review", "judge"] if report["decisions"] else ["review"])
                    and all(c["arm"] == slot["arm"] for c in calls)
                    and trial(slot, arms[slot["arm"]], report, row["artifact"], calls, row["elapsed_ms"]) == row,
                    "审阅回执与实际执行策略不符。")
        result = compare(item["plan"], split, ref["trials"])
        require(result == ref["comparison"], "晋升结论已变化。")
        if split == "test":
            return result
        require(result["eligible"] == (ref["status"] == "kept"), "开发配对结论不一致。")
        if result["eligible"]:
            parent = ref["number"]


def finish(db, item, ref):
    """从 db 结算 item 的完整 ref 配对并推进状态。只把开发候选的匿名观察保留给下一代。"""
    split = item["stage"]
    result = compare(item["plan"], split, ref["trials"])
    ref.update(comparison=result, entries=len(item["ledger"]))
    ref["result_digest"] = evidence_digest(item, split, ref)
    kept = result["eligible"]
    ref["reason"] = "根因 F1 提升且满足限制。" if kept else " ".join(result["reasons"])
    if split == "test":
        ref.update(status="accepted" if kept else "failed")
        item.update(stage="done", reason=None if kept else ref["reason"])
        return
    ref["status"] = "kept" if kept else "discarded"
    examples = [record(content(db, row["artifact"]), item["plan"]["bindings"][row["sample"]]["family"])
                for row in ref["trials"] if row["arm"] == "candidate"]
    item["recent"] = save_content(db, examples)
    advance(item, kept)


async def review_step(lab, item):
    """对 lab 持有的 item 推进一步。每次只执行一个已授权请求，意见与裁判之间可安全暂停或恢复。"""
    plan, split = item["plan"], item["stage"]
    config = ReviewPlan.model_validate(plan["config"])
    with lab.store.transaction() as db:
        item = owned(db, item["id"], item["job"])
        if item["control"]:
            return
        verify(lab.manager, db, item)
        if split == "test" and not item["final"]:
            reserve_test(db, item)
            item["final"] = dict(parent=item["best"], status="testing")
        ref = pending(item)
        if "trials" not in ref:
            ref.update(trials=[], status="testing")
            put(db, "evolution", item)
        order = schedule(item, split, ref.get("number", item["best"]))
        if len(ref["trials"]) == len(order):
            finish(db, item, ref)
            put(db, "evolution", item)
            return
        slot = order[len(ref["trials"])]
        sample, case = sample_case(lab.manager, db, slot["sample"])
        partial = ref.get("partial")
        findings = content(db, partial["artifact"]) if partial else None
        policy = policies(item, split, ref)[slot["arm"]]
    case, bundle, changes = await asyncio.to_thread(load_material, lab.manager, case["id"])
    require(fingerprint(changes) == plan["bindings"][slot["sample"]]["patch"], "待审阅差异已变化。")
    labels = sample["defects"]
    if partial:
        require(partial["slot"] == slot["slot"] and partial["digest"] == digest(policy), "已保存的审阅意见不属于当前试次。")
        edges, instruction, facts = judge_request(labels, findings, bundle)
        require(bool(facts), "根因候选关系过多或不完整。")
    else:
        instruction, facts = blind_request(case, changes, policy)
    cfg = review_engine(lab, config)[1]
    messages = review_messages(cfg, instruction, facts)
    started = time.monotonic()

    def consume(db, latest, response):
        """在 db 将 response 与 latest 请求同时保存，错误格式只阻断实验，不伪造成成功或空意见。"""
        current = pending(latest)
        elapsed = round((time.monotonic() - started) * 1000) + (partial["elapsed"] if partial else 0)
        try:
            models = {r["model"] for r in latest["ledger"] if r["status"] == "settled" and r["model"]}
            if len(models) > 1 or not response.response_model:
                latest.update(status="blocked", control=None, version=latest["version"] + 1, reason="实际模型已变化或回执缺失，配对不可比。")
                current.update(status="invalid", reason=latest["reason"])
                return
            data = _structured_reply(response)
            if partial:
                opinions = findings
                decisions = decisions_for(edges, data)
            else:
                available = {r["path"]: r for r in file_info(bundle, changes)}
                opinions = Findings.model_validate(data).model_dump()["findings"]
                opinions = [dict(r, valid_position=valid_position(r, available)) for r in opinions]
                overlap, _, _ = judge_request(labels, opinions, bundle)
                require(len(overlap) <= 64, "待复核关系过多。")
                if overlap:
                    current["partial"] = dict(slot=slot["slot"], digest=digest(policy), elapsed=elapsed,
                                              artifact=save_content(db, opinions))
                    return
                decisions = []
        except (TaskError, ValueError):
            latest.update(status="blocked", control=None, version=latest["version"] + 1,
                          reason="根因复核无效，未作判定。" if partial else "审阅输出无效或超限，未计为空意见。")
            current.update(status="invalid", reason=latest["reason"])
            return
        verdicts = {(v["finding"], v["defect"]): v["verdict"] for v in decisions}
        report = dict(decisions=decisions, **score(labels, opinions, verdicts))
        receipts = [r for r in latest["ledger"] if r["slot"] == slot["slot"] and r["status"] == "settled"]
        current.pop("partial", None)
        current["trials"].append(trial(slot, policy, report, save_content(db, report), receipts, elapsed))

        metrics = report["metrics"]
        if metrics["pending_findings"] or metrics["pending_defects"]:
            # 保留该次真实回执和未决数量，不向下一代发送结论不明的案例。
            latest.update(status="blocked", control=None, version=latest["version"] + 1,
                          reason="存在未决根因，停止配对，未用于后续生成或启用。")
            current.update(status="invalid", reason=latest["reason"])

    await request(lab, item, config, messages, None, slot["slot"], 2 if partial else 1,
                  slot["arm"], "judge" if partial else "review", consume)
