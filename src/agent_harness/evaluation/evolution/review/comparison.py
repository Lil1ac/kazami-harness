"""审阅配对以根因为主指标。无效试次不能删掉，重复题只在同一题族内重采样。"""

from collections import defaultdict
from random import Random

from ...library import require

ARMS = ("baseline", "candidate")  # 对照在开发阶段是父策略，在最终验收中是初始版本。


def ratio(numerator, denominator):
    """返回 numerator 占 denominator 的比例。无对应正例或负例时返回零，同时在报告单列样本数。"""
    return numerator / denominator if denominator else 0.0


def totals(trials):
    """汇总同组 trials 的微平均质量、误放误拒和真实费用；未计价时费用为空。"""
    result = {k: sum(row["metrics"][k] for row in trials)
              for k in ("root_hits", "location_hits", "findings", "defects", "false_positives", "false_negatives",
                        "pending_findings", "pending_defects")}
    hits, defects, findings = result["root_hits"], result["defects"], result["findings"]
    positive = [r["metrics"] for r in trials if r["metrics"]["defects"]]
    negative = [r["metrics"] for r in trials if not r["metrics"]["defects"]]
    result.update(precision=ratio(hits, findings), recall=ratio(hits, defects), f1=ratio(2 * hits, findings + defects),
                  location_f1=ratio(2 * result["location_hits"], findings + defects),
                  positives=len(positive), negatives=len(negative),
                  missed_rate=ratio(sum(not m["findings"] for m in positive), len(positive)),
                  false_alarm=ratio(sum(bool(m["findings"]) for m in negative), len(negative)),
                  cost=sum(t["cost"] for t in trials) if trials and trials[0]["cost"] is not None else None)
    for key in ("calls", "tokens", "elapsed_ms"):
        result[key] = sum(r[key] for r in trials)
    return result


def interval(pairs):
    """以 pairs 里的独立工单题族为单位做一千次配对重采样，返回根因 F1 差值的 95% 区间或 None。"""
    # 为每个新题族分别初始化两组的命中与分母，四个计数必须共同抽取。
    families = defaultdict(lambda: [0, 0, 0, 0])
    for row in pairs:
        entry = families[row["family"]]
        for index, arm in enumerate(ARMS):
            m = row[arm]["metrics"]
            entry[index * 2] += 2 * m["root_hits"]
            entry[index * 2 + 1] += m["defects"] + m["findings"]
    if len(families) < 2:
        return None
    random = Random(1216)
    values = list(families.values())
    deltas = []
    for _ in range(1000):
        a, b, c, d = map(sum, zip(*random.choices(values, k=len(values))))
        deltas.append(ratio(c, d) - ratio(a, b))
    deltas.sort()
    return [deltas[24], deltas[974]]


def compare(plan, split, trials):
    """按 plan 冻结的 split 校验 trials 完整性，输出同题差异、总分、置信区间和保留或拒绝原因。"""
    config, bindings = plan["config"], plan["bindings"]
    order = [(key, i) for key in config[split + "_cases"] for i in range(config["repeats"])]
    slots = {(r["sample"], r["repeat"], r["arm"]): r for r in trials}
    require(len(slots) == len(trials) == len(order) * 2
            and all((key, i, group) in slots for key, i in order for group in ARMS), "审阅配对存在缺项或重复。")
    pairs = [dict(sample=key, repeat=i, title=bindings[key]["title"], family=bindings[key]["family"],
                  **{arm: slots[key, i, arm] for arm in ARMS}) for key, i in order]
    groups = {arm: totals([row[arm] for row in pairs]) for arm in ARMS}
    before, after = groups["baseline"], groups["candidate"]
    families = len({row["family"] for row in pairs})
    reasons = []
    if any(g["pending_findings"] or g["pending_defects"] for g in groups.values()):
        reasons.append("存在影响配对的未决根因。")
    if after["f1"] <= before["f1"]:
        reasons.append("根因 F1 没有提升。")
    if any(after[key] > before[key] for key in ("missed_rate", "false_alarm")):
        reasons.append("错误放行或无缺陷样本误报增加。")
    if any(before[key] - after[key] > config["tolerance"] / 100 + 1e-12 for key in ("precision", "recall")):
        reasons.append("精确率或召回率超出退化限制。")
    if any(before[k] is not None and after[k] * 100 > before[k] * (100 + config["overhead"]) for k in ("tokens", "cost")):
        reasons.append("Token 或已计价费用增加超过限制。")
    if split == "test":
        dev = {bindings[k]["positive"] for k in config["dev_cases"]}
        if not before["positives"] or not before["negatives"] or len(dev) != 2 or families < config["min_families"]:
            reasons.append("开发或留出集正负样本不全，或独立题族不足，仅供探索。")
        if not plan["workspace"]:
            reasons.append("内置样本只能用于演练。")
    return dict(totals=groups, pairs=pairs, eligible=not reasons, reasons=reasons, families=families,
                interval=interval(pairs), delta=after["f1"] - before["f1"])
