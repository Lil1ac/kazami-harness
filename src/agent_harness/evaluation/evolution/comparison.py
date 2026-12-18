"""开发集择优和独立留出准入共用的配对计分。仅宿主可读取和核验完整回执。"""

from collections import defaultdict


def comparison(batch: dict) -> dict:
    """逐对核对 batch 的试次、有效性和计量，返回可展示的差异与阻止采用的理由。

    不把遗漏、未结算请求或无费用口径补作零。没有计价表时仍比较已结算的请求数和 token，
    只允许交付数量有净增、原有通过项无退化且资源不增加的候选进入人工确认。
    """
    def denied(reason: str) -> dict:
        """为无法配对的批次返回空明细和阻断原因 reason，禁止据此采用。"""
        return {"eligible": False, "reasons": [reason], "pairs": [], "totals": {}}

    if batch["status"] != "completed":
        return denied("请等待全部试次和独立评分结束。")
    slots = {r["run_id"]: r for r in batch["schedule"]}
    trials = batch["trials"]
    if (not slots or len(trials) != len(slots) or len(slots) != len(batch["schedule"])
            or {t["run_id"] for t in trials} != set(slots)):
        return denied("试次缺失或重复。")
    receipts = defaultdict(list)
    settled = set()  # 同一执行段、同一轮只允许一份已结算回执。
    units = set()  # 未计价用 None，禁止将不同币种或未计价请求相加。
    for rec in batch["ledger"]:
        if rec["slot"] not in slots or rec["status"] not in {"settled", "not_sent"}:
            return denied("存在未结算模型请求。")
        if rec["status"] == "settled":
            identity = rec["run_id"], rec["turn"]
            if identity in settled or rec["arm"] != slots[rec["slot"]]["strategy"]:
                return denied("请求重复结算或所属分组不符。")
            settled.add(identity)
            units.add(rec.get("unit"))
            receipts[rec["slot"]].append(rec)
    paired = defaultdict(dict)
    priced = {r.get("cost") is not None for r in trials}
    if len(priced) != 1 or len(units) != 1 or (True in priced) != (None not in units):
        return denied("两组计价口径不同。")
    quality = ("delivery", "truth", "regression")
    resources = ["tokens", "calls"] + (["cost"] if True in priced else [])
    metrics = [*quality, *resources]
    for row in trials:
        key, arm = row["run_id"], row["strategy"]
        if (any(row[field] != slots[key][field] for field in ("case_id", "repeat", "strategy"))
                or arm not in {"baseline", "candidate"}):
            return denied("试次与冻结计划不符。")
        if (row.get("valid") is not True or row.get("changed_check")
                or any(type(row.get(k)) is not bool for k in quality)
                or any(type(row.get(k)) is not int or row[k] < 0 for k in resources)
                or type(row.get("guidance_applied")) is not bool):
            return denied("存在无效评分、被改动的检查或缺失回执。")
        records = receipts[key]
        if (not records or len(records) != row["calls"]
                or any(type(r.get("tokens")) is not int or r["tokens"] < 0 for r in records)
                or sum(r["tokens"] for r in records) != row["tokens"]
                or ("cost" in metrics and (any(type(r.get("charge")) is not int or r["charge"] < 0 for r in records)
                                           or sum(r["charge"] for r in records) != row["cost"]))):
            return denied("试次与实际请求账本不符。")
        pair = paired[(row["case_id"], row["repeat"])]
        if arm in pair:
            return denied("同一题同一轮的实验组重复。")
        pair[arm] = row
    totals = {arm: {metric: 0 for metric in metrics} for arm in ("baseline", "candidate")}
    pairs, losses, triggered, improved, corrected = [], 0, 0, 0, 0
    for (case_id, repeat), group in sorted(paired.items()):
        if group.keys() != totals.keys():
            return denied("缺少同题同轮的完整对照。")
        base, candidate = group["baseline"], group["candidate"]
        models = {r.get("model") for r in receipts[base["run_id"]]}
        if not all(models) or models != {r.get("model") for r in receipts[candidate["run_id"]]}:
            return denied("同一题两组的模型回执不同。")
        loss = any(base[k] and not candidate[k] for k in quality)
        losses += int(loss)
        triggered += int(bool(candidate.get("guidance_applied")))
        # 候选在甲题触发、乙题自然波动增益时，不能把乙题归为候选的改进证据。
        if candidate.get("guidance_applied") and candidate["delivery"] and not base["delivery"]:
            improved += 1
        if candidate.get("guidance_applied") and candidate["truth"] and not base["truth"]:
            corrected += 1
        item = dict(case_id=case_id, repeat=repeat, loss=loss, triggered=bool(candidate.get("guidance_applied")))
        for arm, row in group.items():
            item[arm] = {k: row[k] for k in ["run_id", *metrics]}
            for k in metrics:
                totals[arm][k] += row[k]
        pairs.append(item)
    reasons = []
    before, after = totals["baseline"], totals["candidate"]
    if not triggered:
        reasons.append("候选策略未在实际请求中触发。")
    elif not improved and after["delivery"] > before["delivery"]:
        reasons.append("新增交付均来自未触发策略的试次。")
    if losses:
        reasons.append("已通过的题出现交付、补丁或回归退化。")
    if after["delivery"] <= before["delivery"]:
        reasons.append("完整交付数没有增加。")
    if any(after[k] > before[k] for k in resources):
        reasons.append("请求次数、token 或可计费用增加。")
    # 调优允许保留修正了补丁但暂未改善交付的中间版本；最终启用仍要求交付净增、资源不增。
    keep = not losses and (improved > 0 or corrected > 0)
    return dict(eligible=not reasons, keep=keep, reasons=reasons, pairs=pairs, totals=totals, triggered=triggered,
                improved=improved, unit=next(iter(units)))
