"""同题聚合。缺失或无效样本保留分母，重复运行不扩大题目数。"""

from collections import Counter
from itertools import combinations
from statistics import mean
import random

from .report import quantile


def ratio(numerator, denominator):
    """返回 numerator / denominator，分母为零时返回 None。"""
    return round(numerator / denominator, 5) if denominator else None


def localization(hits, draft, source):
    """将 hits 按文件去重保序，用 draft 的独立位置标注计算检索效果。"""
    targets = {p.partition(":")[0] for p in draft["targets"]}
    predicted = list(dict.fromkeys(h["path"] for h in hits))
    lines = {p for p in draft["targets"] if ":" in p}
    recognized = {h["path"] + ":" + str(h["line_number"]) for h in hits}
    # 符号只按独立标注的定义位置计分。引用同名标识符不能充当定义。
    expected = set(draft["symbols"])
    markers = {h["path"] for h in hits if h["path"].endswith(".py")}
    from agent_harness.intelligence.symbols import parse_python

    definitions = {
        (path, line): name
        for path in markers
        for line, kind, name, *_ in parse_python(source[path])["rows"]
        if kind == "definition"
    }
    found = {(h["path"], h["line_number"]) for h in hits if (h["path"], h["line_number"]) in definitions}
    correct = {
        key
        for key in found
        if definitions[key] in expected
        and (key[0] + ":" + str(key[1]) in lines if lines else key[0] in targets)
    }
    return dict(
        hit1=bool(predicted and predicted[0] in targets),
        recall=ratio(len(targets.intersection(predicted[:3])), len(targets)),
        precision=ratio(len(recognized & lines), len(recognized)) if lines else None,
        line_recall=ratio(len(recognized & lines), len(lines)),
        line_iou=ratio(len(recognized & lines), len(recognized | lines)) if lines else None,
        symbol_precision=ratio(len(correct), len(found)) if expected else None,
        symbol_recall=ratio(len({definitions[key] for key in correct}), len(expected)),
        matches=len(hits),
        files=predicted[:10],
        hits=hits[:30],
    )


def summarize(protocol, trials):
    """按 protocol 统计 trials 的分组、分母、耗时、费用及完整配对的题级差值。"""
    groups, pairs = [], []
    metric = {"search": "recall", "validation": "correct", "agent": "truth"}[protocol.mode]
    valid = [row for row in trials if row["valid"]]
    for arm in protocol.groups:
        started = [r for r in trials if r["strategy"] == arm.id]
        data = [r for r in valid if r["strategy"] == arm.id]
        durations = [r["ms"] for r in started]
        values = {}
        for key in (
            "recall",
            "hit1",
            "precision",
            "line_recall",
            "line_iou",
            "symbol_precision",
            "symbol_recall",
            "correct",
            "target",
            "regression",
            "coverage",
            "truth",
            "delivery",
            "patch",
            "policy_ms",
            "grading_ms",
            "model_ms",
            "tool_ms",
            "first_write_ms",
        ):
            items = [float(r[key]) for r in data if r.get(key) is not None]
            values[key] = round(mean(items), 5) if items else None
        if protocol.mode != "agent":
            values["truth"] = None  # 固定候选的正确占比不是验收器解决率。
        successes = sum(bool(r.get("delivery")) for r in data)
        solved = sum(r.get("truth") is True for r in data)
        planned = len(protocol.cases) * protocol.repeats
        known = sum(r.get("cost") or 0 for r in started)
        complete = all(r.get("cost") is not None for r in started)
        groups.append(
            dict(
                id=arm.id,
                planned=planned,
                pending=planned - len(started),
                solved=solved,
                delivered=successes,
                changed_checks=sum(bool(r.get("changed_check")) for r in data),
                finished=len(started),
                valid=len(data),
                invalid=len(started) - len(data),
                p50=quantile(durations, 0.5),
                p95=quantile(durations, 0.95),
                missed=sum(r.get("allowed") is True and r.get("truth") is False for r in data),
                rejected=sum(r.get("allowed") is False and r.get("truth") is True for r in data),
                calls=sum(r.get("calls", 0) for r in started),
                tokens=sum(r.get("tokens", 0) for r in started),
                known_cost=known,
                cost_complete=complete,
                per_success=ratio(known, successes) if complete else None,
                **values
            )
        )
    indexed = {(r["strategy"], r["case_id"], r["repeat"]): r for r in valid}
    for a, b in combinations(protocol.groups, 2):
        delta, outcomes = [], {}
        for case in protocol.cases:
            members = [
                (indexed.get((a.id, case, i)), indexed.get((b.id, case, i))) for i in range(protocol.repeats)
            ]
            if not all(x and y and x.get(metric) is not None and y.get(metric) is not None for x, y in members):
                continue
            diff = mean(y[metric] - x[metric] for x, y in members)
            outcomes[case] = "win" if diff > 0 else "loss" if diff < 0 else "tie"
            delta.append(diff)
        ci = None
        if len(delta) == len(protocol.cases) and len(delta) >= 2:
            rng = random.Random(protocol.seed)
            samples = [mean(rng.choices(delta, k=len(delta))) for _ in range(2000)]
            ci = [quantile(samples, 0.025), quantile(samples, 0.975)]
        pairs.append(
            dict(
                a=a.id,
                b=b.id,
                metric=metric,
                changes=protocol.changes(a, b),
                valid=len(delta),
                planned=len(protocol.cases),
                outcomes=outcomes,
                ci=ci,
                delta=mean(delta) if delta else None,
            )
        )
    reasons = Counter(r["failure"] for r in trials if r.get("failure"))
    return dict(groups=groups, pairs=pairs, failures=dict(reasons))
