"""只读已发布的 study-v5 回执，生成逐批脱敏统计。无发单、评分或解封入口。"""

import argparse
import csv
from collections import defaultdict
import io
import json
import math
import os
from pathlib import Path
import random
import re
from statistics import median
import sys
from tempfile import NamedTemporaryFile

# 支持 Python 隔离模式，不依赖启动目录或用户的模块搜索路径。
sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry as r

sys.path.insert(0, str(r.ROOT / "src"))
from agent_harness.evaluation import study_versions as study


DRAWS = 5000  # 固定配对自助抽样次数，每次抽题并带上该题全部同轮配对。
PLANNED_STABLE = 6  # Goal 第三节预选题数，实际合格数按协议中的稳定性子集计算。
METRICS = {"delivered": "正常交付", "resolved": "独立评分通过"}  # 后者为各执行器共同标准。
PRIMARY = {
    "dev1": ("duplicate_rate", "已覆盖字节占成功读取字节比例"),
    "dev2": ("invalid_per_start", "每次启动的无效复现调用数"),
    "dev3": ("exhausted_failure_rate", "因工具耗尽未交付的启动比例"),
}  # 三项均以降低为改善。执行期间不从结果中选择指标。
COUNTS = (
    "read_bytes", "duplicate_bytes", "reads", "returns", "closeout_calls", "first_write_turn",
    "input_tokens", "output_tokens", "valid_reproductions", "invalid_reproductions", "first_reproduction_seq",
    "fingerprint_count", "model_turns",
)  # 只导出非负整数；未采集、非适用与观测到零分开。
TIMES = ("model_seconds", "tool_seconds", "preparation_seconds", "grading_seconds", "queue_seconds")  # 各阶段秒数。
TOTALS = (
    "calls", "reconnects", "tools", "input_tokens", "output_tokens", "cached", "uncached",
    "tokens", "seconds", "rereads", "reads", "read_bytes", "duplicate_bytes", "returns",
    "valid_reproductions", "invalid_reproductions", "closeout_calls", "coverage_pages", "coverage_full",
    "fingerprint_count", *TIMES,
)  # 可相加的用量，峰值、比率、首次写入轮次均不累加。


def ratio(numerator, denominator):
    """返回分子 numerator 与分母 denominator 之比；缺测或零分母返回 None。"""
    return numerator / denominator if numerator is not None and denominator else None


def change(current, reference):
    """返回当前值 current 相对对照值 reference 的变化率；无基准或基准为零时不估计。"""
    return ratio(current - reference, reference) if current is not None and reference else None


def repository(case):
    """从公开题号 case 提取仓库名；独立工单 Txx 不推断真实仓库。"""
    return case.rsplit("-", 1)[0] if "-" in case else "tickets"


def project(row, path, run):
    """核对公告 row 与槽位 run 的回执文件 path，仅返回定型字段，拒绝错位、冲突与越界。"""
    r.require(path.is_file() and path.resolve() == path and path.stat().st_size <= 8 * 1024 * 1024,
              "回执路径或大小异常")
    raw = path.read_bytes()
    result = json.loads(raw)
    stats = result.get("stats") or {}
    net = result["net"]
    r.require(isinstance(stats, dict) and isinstance(net, dict)
              and result["run"] == run and study.Trial.model_validate(result["public"]) == row
              and type(net["calls"]) is int and net["calls"] == row.calls
              and net.get("reconnects", row.reconnects) == row.reconnects, "回执与公告不一致")
    # 名称只用于核验同名，导出摘要，绝不展开模型返回内容或任意 stats、net 字段。
    model = None
    if len(row.responses) == 1 and sum(row.responses.values()) == row.calls:
        model = r.sha(next(iter(row.responses)).encode())
    infra = stats.get("grade") == "infrastructure_error"
    triggered = stats.get("triggered_mechanisms")
    if triggered is not None:
        r.require(isinstance(triggered, list) and all(type(i) is int and 1 <= i <= 3 for i in triggered),
                  "机制触发记录无效")
    exhausted = stats.get("tool_exhausted")
    data = dict(
        receipt_sha256=r.sha(raw), patch=row.patch, valid=row.valid, resolved=row.resolved,
        delivered=row.delivered, verified=row.verified, complete=row.complete, model_sha256=model,
        invalid=None if row.valid else ("infrastructure" if infra else "ungraded"),
        calls=row.calls, tools=row.tools, reconnects=row.reconnects, tokens=row.tokens,
        peak=row.peak, cached=row.cached, uncached=row.uncached, seconds=row.seconds, rereads=row.rereads,
        exhausted=row.stop == "max_tool_calls" or exhausted is True,
        passed_undelivered=row.resolved and not row.delivered,
        verified_failed=row.valid and not row.resolved and row.verified is True,
    )
    for key, value in (("source_sha256", stats.get("source")), ("request_sha256", net.get("request_sha256"))):
        data[key] = value if isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value) else None
    for key in COUNTS + TIMES + ("coverage_pages", "coverage_full"):
        n = (net if key.startswith("coverage_") else stats).get(key)
        valid = type(n) is int or key in TIMES and type(n) is float and math.isfinite(n)
        data[key] = n if valid and n >= 0 else None
    # 每题就绪后到子进程分配前的等待。镜像下载单列，同一对只共享一次，不纳入执行器时间。
    first_request = path.parent / "requests.jsonl"
    data["image_seconds"] = None
    if first_request.is_file():
        with first_request.open("rb") as ledger:
            started = json.loads(ledger.readline())["at"]
        records = [r.read(p) for p in path.parent.glob("queue-*.json")]
        eligible = [e for e in records if e["queued"] <= e["image_ready"] <= e["dispatched"] <= started]
        if eligible:
            chosen = max(eligible, key=lambda e: e["dispatched"])  # 只取首次发单之前最近的调度，排除恢复复核。
            data["queue_seconds"] = round(chosen["dispatched"] - chosen["image_ready"], 3)
            data["image_seconds"] = round(chosen["image_ready"] - chosen["queued"], 3)
    for i in range(1, 4):
        data[f"triggered_{i}"] = i in triggered if triggered is not None else None
    if data["duplicate_bytes"] is not None and data["read_bytes"] is not None:
        r.require(data["duplicate_bytes"] <= data["read_bytes"], "重复字节超过读取字节")
    if not row.complete:
        # 不完整试次只有 tokens 明确按已知下限发布，不能推断其余分项完整。
        for key in ("input_tokens", "output_tokens", "cached", "uncached", "peak"):
            data[key] = None
    return data


def load_phase(phase):
    """按登记名 phase 返回协议摘要、批次与逐槽位记录；解封条件不满足时不接触任何试次。"""
    r.require(phase in r.PHASES, "未登记批次")
    published = study.publication()
    r.require(published is not None, "缺少公告或协议")
    data, records = published
    batches = {b.id: b for b in data.batches}
    if phase in study.BLIND:
        r.require(data.unsealed and data.state == "complete" and study.BLIND <= batches.keys(),
                  "正式与独立工单尚未统一解封")
        # 与调度器的 complete 条件保持一致，避免只填解封标志而缺另一批的终结回执。
        for name in study.BLIND:
            b = batches[name]
            r.require(b.finished == len(b.arms) * (b.eligible + (b.repeats - 1) * b.stable),
                      "留出槽位尚未全部终结")
    r.require(phase in batches, "该批尚未发布")
    batch = batches[phase]
    r.require(batch.started == batch.finished, "已启动试次仍缺回执，暂不能计算启动分母")
    raw = (r.HERE / "protocol.json").read_bytes()
    r.require(data.protocol == r.sha(raw), "协议摘要变化")
    plan = json.loads(raw)
    r.require(plan["seed"] == r.SEED, "登记种子不符")
    details, slots = r.design(phase, batch.arms, plan["cases"])
    r.require(details == batch.model_dump(exclude={"started", "finished"}), "批次与预登记设计不同")
    indexed = {(t.case, t.repeat, t.arm): t for t in records[phase]}
    rows = []
    for slot in slots:
        # 未启动槽位没有经过 Trial 的类型检查，也须防止任意文本或表格公式进入导出。
        r.require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,159}", slot["case"]), "未登记格式的题号")
        row = indexed.pop((slot["case"], slot["repeat"], slot["arm"]), None)
        detail = dict(**slot, repo=repository(slot["case"]), started=row is not None)
        if row is not None:
            detail.update(project(row, r.TRIALS / slot["run"] / "result.json", slot["run"]))
        rows.append(detail)
    r.require(not indexed, "公告含未登记的试次")
    return data.protocol, batch, rows


def resources(rows):
    """汇总同一集合 rows 的耗用与交付转化；缺分项留空，已知 token 单独标明下限。"""
    n = len(rows)
    delivered = sum(t["delivered"] for t in rows)
    resolved = sum(t["resolved"] for t in rows)
    total = {k: sum(t[k] for t in rows) if n and all(t[k] is not None for t in rows) else None for k in TOTALS}
    seconds = sorted(t["seconds"] for t in rows)
    attempted = total["invalid_reproductions"] is not None and total["valid_reproductions"] is not None
    return dict(
        n=n, delivered=delivered, resolved=resolved, total=total, bill=None,
        tokens_lower_bound=any(not t["complete"] for t in rows),
        per_delivery={k: ratio(v, delivered) for k, v in total.items()},
        peak=max(t["peak"] for t in rows) if n and all(t["peak"] is not None for t in rows) else None,
        median_seconds=median(seconds) if n else None,
        p95_seconds=seconds[math.ceil(n * .95) - 1] if n else None,
        conversion=ratio(delivered, resolved),
        duplicate_rate=ratio(total["duplicate_bytes"], total["read_bytes"]),
        exhausted_rate=ratio(sum(t["exhausted"] for t in rows), n),
        exhausted_failure_rate=ratio(sum(t["exhausted"] and not t["delivered"] for t in rows), n),
        invalid_per_start=ratio(total["invalid_reproductions"], n),
        attempted_rate=ratio(sum(t["valid_reproductions"] + t["invalid_reproductions"] > 0
                                 for t in rows), n) if attempted else None,
        valid_reproduction_rate=ratio(sum(t["valid_reproductions"] > 0 for t in rows), n)
        if total["valid_reproductions"] is not None else None,
    )


def group(arm, rows, planned):
    """按 arm 统计含未启动槽位的 rows；planned 为该组计划槽位数，含预检失败。"""
    selected = [t for t in rows if t["arm"] == arm]
    active = [t for t in selected if t["started"]]
    costs = resources(active)
    applicable = any(t["verified"] is not None for t in active)
    repos = {}
    for repo in sorted({t["repo"] for t in selected if t["batch"] != "tickets"}):
        visible = [t for t in active if t["repo"] == repo]
        repos[repo] = dict(
            eligible=sum(t["repo"] == repo for t in selected), started=len(visible),
            valid=sum(t["valid"] for t in visible), complete=sum(t["complete"] for t in visible),
            **{m: sum(t[m] for t in visible) for m in METRICS},
        )
    return dict(
        arm=arm, planned=planned, eligible=len(selected), started=len(active),
        unstarted=len(selected) - len(active), preflight_excluded=planned - len(selected),
        valid=sum(t["valid"] for t in active), complete=sum(t["complete"] for t in active),
        infrastructure=sum(t["invalid"] == "infrastructure" for t in active),
        ungraded=sum(t["invalid"] == "ungraded" for t in active),
        verified=sum(t["verified"] is True for t in active) if applicable else None,
        verified_delivery=sum(t["verified"] is True and t["delivered"] for t in active) if applicable else None,
        **{m: costs[m] for m in METRICS},
        rates={m: ratio(costs[m], len(active)) for m in METRICS},
        planned_lower_bounds={m: ratio(costs[m], planned) for m in METRICS},
        costs=costs, by_repo=repos,
    )


def slot_id(row):
    """从单次记录 row 返回含轮次的公开题号，用于回查多轮进退与成本集合。"""
    return f'{row["case"]}#{row["repeat"]}'


def bootstrap(pairs, metric):
    """对 pairs 的布尔成绩 metric 以题为单位抽样，返回百分点差的双侧 95% 区间及独立题数。"""
    by_case = defaultdict(list)
    for a, b in pairs:
        by_case[a["case"]].append(a[metric] - b[metric])
    n = len(by_case)
    if not n:
        return dict(cases=0, interval_pp=None)
    # 重复轮绝不独立抽样。每题先求同轮差均值，再等权抽题。
    effects = [sum(ds) / len(ds) for _, ds in sorted(by_case.items())]
    rng = random.Random(r.SEED)
    samples = sorted(100 * sum(rng.choices(effects, k=n)) / n for _ in range(DRAWS))
    return dict(cases=n, delta_pp=100 * sum(effects) / n,
                interval_pp=[samples[math.ceil(p * DRAWS) - 1] for p in (.025, .975)])


def outcomes(pairs, *, interval=False):
    """对同题同轮 pairs 分别计算交付和补丁进退；interval 为真时另估计按题区间。"""
    result = {}
    for metric in METRICS:
        wins = [slot_id(a) for a, b in pairs if a[metric] and not b[metric]]
        losses = [slot_id(a) for a, b in pairs if b[metric] and not a[metric]]
        score = dict(
            current=sum(a[metric] for a, _ in pairs), reference=sum(b[metric] for _, b in pairs),
            wins=wins, losses=losses, ties=len(pairs) - len(wins) - len(losses),
            delta_pp=ratio(100 * (len(wins) - len(losses)), len(pairs)),
        )
        if interval:
            score["bootstrap"] = bootstrap(pairs, metric)
        result[metric] = score
    return dict(n=len(pairs), slots=[slot_id(a) for a, _ in pairs], **result)


def paired_costs(pairs):
    """对 pairs 两侧分别汇总和求相对增幅，任一侧缺用量时不以已知下限估计增幅。"""
    current = resources([a for a, _ in pairs])
    reference = resources([b for _, b in pairs])
    full = not current["tokens_lower_bound"] and not reference["tokens_lower_bound"]
    return dict(slots=[slot_id(a) for a, _ in pairs], current=current, reference=reference,
                token_change=change(current["total"]["tokens"], reference["total"]["tokens"]) if full else None,
                duration_change=change(current["median_seconds"], reference["median_seconds"]))


def repository_effects(pairs):
    """由可评分 pairs 计算各仓库、仓库等权宏平均与剔除 Django 的配对结果。"""
    grouped = defaultdict(list)
    for a, b in pairs:
        grouped[a["repo"]].append((a, b))
    repos = {repo: outcomes(grouped[repo]) for repo in sorted(grouped)}
    macro = {}
    for m in METRICS:
        macro[m] = {
            side: ratio(sum(g[m][side] / g["n"] for g in repos.values()), len(repos))
            for side in ("current", "reference")
        }
        macro[m]["delta_pp"] = ratio(sum(g[m]["delta_pp"] for g in repos.values()), len(repos))
    others = [(a, b) for a, b in pairs if a["repo"].lower().split("__")[-1] != "django"]
    return dict(by_repo=repos, macro=macro, without_django=outcomes(others))


def cautions(pair):
    """按预登记条件返回 pair 的证据限制，仅提示复核，不代替人工采纳决策。"""
    notes = []
    delivery = pair["quality"]["delivered"]
    ci = delivery["bootstrap"]["interval_pp"]
    if pair["coverage"] is None or pair["coverage"] < .9:
        notes.append("可评分配对覆盖不足九成")
    if ci and ci[0] <= 0 <= ci[1]:
        notes.append("正常交付差的区间包含零")
    if len(delivery["wins"]) + len(delivery["losses"]) == 1:
        notes.append("只有一道题次改变了交付结果")
    if "by_repo" in pair and delivery["delta_pp"]:
        same_direction = [g for g in pair["by_repo"].values()
                          if g["delivered"]["delta_pp"] * delivery["delta_pp"] > 0]
        if len(same_direction) == 1:
            notes.append("交付差仅有一个仓库与总体同向")
    return notes


def compare(phase, rows, candidate, reference):
    """将 phase 的 rows 按题、轮次配对，返回 candidate 相对 reference 的质量、成本与分层。"""
    controls = {(t["case"], t["repeat"]): t for t in rows if t["arm"] == reference and t["started"]}
    targets = [t for t in rows if t["arm"] == candidate]
    pairs = [(a, controls[key]) for a in targets if a["started"] and (key := (a["case"], a["repeat"])) in controls]
    quality = [(a, b) for a, b in pairs if a["valid"] and b["valid"]]
    metered = [(a, b) for a, b in pairs if a["complete"] and b["complete"]]
    comparable = [(a, b) for a, b in quality if a["complete"] and b["complete"]]
    same = [(a, b) for a, b in comparable if a["model_sha256"] and a["model_sha256"] == b["model_sha256"]]
    result = dict(
        candidate=candidate, reference=reference, coverage=ratio(len(quality), len(targets)),
        quality=outcomes(quality, interval=True), same_model=outcomes(same),
        all_started=paired_costs(pairs), metered=paired_costs(metered), comparable=paired_costs(comparable),
        strata={
            name: paired_costs([(a, b) for a, b in comparable if (a["delivered"], b["delivered"]) == flags])
            for name, flags in {"双方交付": (True, True), "仅候选交付": (True, False),
                                "仅对照交付": (False, True), "双方未交付": (False, False)}.items()
        },
    )
    if phase != "tickets":
        result.update(repository_effects(quality))
    result["cautions"] = cautions(result)
    if phase in PRIMARY:
        key, name = PRIMARY[phase]
        current, baseline = (result["all_started"][side][key] for side in ("current", "reference"))
        # 不把完全跳过复现导致的零次无效调用误报为改善。
        improvement = ratio(baseline - current, baseline) if current is not None and baseline else None
        if phase == "dev2":
            for rate in ("attempted_rate", "valid_reproduction_rate"):
                a, b = (result["all_started"][side][rate] for side in ("current", "reference"))
                if a is None or b is None or not a or a < b:
                    improvement = None
                    result["cautions"].append("复现尝试或有效复现覆盖不足，不能据无效调用下降认定改善")
                    break
        triggered = f"triggered_{phase[-1]}"
        result["primary"] = dict(key=key, name=name, current=current, reference=baseline,
                                 improvement=improvement, observed=sum(t[triggered] is not None for t, _ in pairs),
                                 triggered=[slot_id(t) for t, _ in pairs if t[triggered]])
    if phase == "ablation":
        trigger = f"triggered_{reference[-1]}"
        subset = [(a, b) for a, b in pairs if a[trigger] is True]
        result["trigger"] = dict(
            observed=sum(a[trigger] is not None for a, _ in pairs), triggered=[slot_id(a) for a, _ in subset],
            quality=outcomes([(a, b) for a, b in subset if a["valid"] and b["valid"]]),
            costs=paired_costs([(a, b) for a, b in subset if a["complete"] and b["complete"]]),
        )
        result["rounds"] = [outcomes([(a, b) for a, b in quality if a["repeat"] == i]) for i in (1, 2)]
        result["cases"] = {case: outcomes([(a, b) for a, b in quality if a["case"] == case])
                           for case in sorted({t["case"] for t in targets})}
    return result


def stability(rows, arms):
    """从正式 rows 按组 arms 统计三轮可判的题目；组间对照只使用两边均可判的交集。"""
    stable = sorted({t["case"] for t in rows if t["repeat"] > 1})
    groups, comparisons = {}, {}
    for arm in arms:
        cases = {}
        for case in stable:
            trials = [t for t in rows if t["case"] == case and t["arm"] == arm and t["started"] and t["valid"]]
            if {t["repeat"] for t in trials} == {1, 2, 3}:
                cases[case] = sum(t["delivered"] for t in trials)
        groups[arm] = dict(cases=cases, n=len(cases), any3=sum(v > 0 for v in cases.values()),
                           all3=sum(v == 3 for v in cases.values()))
    current = groups["Hstar"]["cases"]
    for ref in ("H0", "M"):
        controls = groups[ref]["cases"]
        common = sorted(current.keys() & controls.keys())
        comparisons[ref] = dict(
            cases=common, n=len(common),
            any3=[sum(side[c] > 0 for c in common) for side in (current, controls)],
            all3=[sum(side[c] == 3 for c in common) for side in (current, controls)],
        )
    return dict(planned=PLANNED_STABLE, eligible=len(stable), groups=groups, comparisons=comparisons)


def review(rows):
    """从已启动 rows 标记人工复核入口，不自动推断运行失败的具体原因。"""
    tokens = sorted(t["tokens"] for t in rows if t["complete"])
    threshold = tokens[math.ceil(len(tokens) * .95) - 1] if tokens else None
    return dict(
        failures=[t["run"] for t in rows if not t["delivered"]],
        passed_undelivered=[t["run"] for t in rows if t["passed_undelivered"]],
        verified_failed=[t["run"] for t in rows if t["verified_failed"]],
        token_p95=threshold,
        high_tokens=[t["run"] for t in rows if threshold is not None and t["tokens"] >= threshold],
        incomplete=[t["run"] for t in rows if not t["complete"]],
    )


def analyse(phase):
    """读取已发布 phase，返回脱敏统计；正式组主表只计首试，消融按两轮的试次计数。"""
    protocol, batch, rows = load_phase(phase)
    main = [t for t in rows if phase != "formal" or t["repeat"] == 1]
    planned = batch.planned * (batch.repeats if phase == "ablation" else 1)
    candidate = {"formal": "Hstar", "tickets": "Hstar", "ablation": "Full"}.get(phase, batch.arms[-1])
    report = dict(
        phase=phase, protocol=protocol, seed=r.SEED, draws=DRAWS, planned_cases=batch.planned,
        eligible_cases=batch.eligible, started=batch.started,
        groups=[group(arm, main, planned) for arm in batch.arms],
        comparisons=[compare(phase, main, candidate, ref) for ref in batch.arms if ref != candidate],
        review=review([t for t in rows if t["started"]]), trials=rows,
    )
    if phase == "formal":
        report["stability"] = stability(rows, batch.arms)
        extra = [t for t in rows if t["repeat"] > 1]
        report["additional"] = [group(arm, extra, PLANNED_STABLE * (batch.repeats - 1)) for arm in batch.arms]
    return report


def display(value, percent=False):
    """返回数值 value 的简短表示；percent 为真时将比率转百分比，缺测一律显示破折号。"""
    if value is None:
        return "—"
    if percent:
        return f"{value:.2%}"
    return f"{value:.2f}" if type(value) is float else str(value)


def table(headers, rows):
    """将以竖线分隔的 headers 与逐行标量 rows 格式化为 Markdown 表格，返回行列表。"""
    return [f"|{headers}|", "|" + "---|" * (headers.count("|") + 1),
            *("|" + "|".join(display(v) for v in row) + "|" for row in rows), ""]


def costs_table(groups):
    """将组名及成本组成的 groups 列为总量与分摊表，缺失用量显示已知下限。"""
    totals, efficiency = [], []
    for label, g in groups:
        total = g["total"]
        bound = "≥" if g["tokens_lower_bound"] else ""
        share = g["per_delivery"]["tokens"]
        totals.append([label, g["n"], total["calls"], total["reconnects"], total["tools"],
                       total["input_tokens"], total["output_tokens"], total["cached"], total["uncached"],
                       g["peak"], bound + display(total["tokens"]), (bound if share is not None else "") + display(share)])
        efficiency.append([label, g["median_seconds"], g["p95_seconds"], total["seconds"],
                           total["rereads"], total["duplicate_bytes"], total["read_bytes"],
                           display(g["duplicate_rate"], True), display(g["exhausted_rate"], True),
                           display(g["conversion"], True)])
    return (table("组别|次数|请求|重连|工具|输入|输出|命中|未命中|输入峰值|总 token|每交付 token", totals)
            + table("组别|中位秒|P95 秒|总秒|重复读取|重复字节|读取字节|重复占比|工具耗尽|通过转交付", efficiency))


def comparison_lines(pair):
    """将单个对照 pair 展开为质量进退、敏感性、仓库、分层成本及预设机制指标。"""
    arm, ref = pair["candidate"], pair["reference"]
    q = pair["quality"]
    lines = [f"## {arm} 对 {ref}", "", f'可评分 {q["n"]} 对，覆盖预检合格槽位 {display(pair["coverage"], True)}。', ""]
    if pair["cautions"]:
        lines += ["证据不足。" + "。".join(pair["cautions"]) + "。", ""]
    scores = []
    for m, name in METRICS.items():
        s = q[m]
        boot = s["bootstrap"]
        ci = boot["interval_pp"]
        scores.append([name, s["current"], s["reference"], len(s["wins"]), len(s["losses"]), s["ties"],
                       s["delta_pp"], boot["cases"], boot.get("delta_pp"), " 至 ".join(map(display, ci)) if ci else None])
    lines += table(f"指标|{arm}|{ref}|胜|负|平|差值（百分点）|独立题数|题均差|题均差 95% 区间", scores)
    for m, name in METRICS.items():
        for direction, label in (("wins", "进步"), ("losses", "退步")):
            items = "、".join(q[m][direction]) or "无"
            lines.append(f"- {name}{label}　{items}")
    lines.append("")
    subsets = {"全程同名且用量完整": pair["same_model"]}
    if "by_repo" in pair:
        subsets.update(pair["by_repo"])
        subsets["去掉 Django"] = pair["without_django"]
    if "rounds" in pair:
        subsets.update({f"第 {i} 轮": o for i, o in enumerate(pair["rounds"], 1)})
        subsets.update(pair["cases"])
        subsets["完整组触发对应机制"] = pair["trigger"]["quality"]
    lines += table("范围|配对数|交付数（候选 / 对照）|交付差（百分点）|通过数（候选 / 对照）|通过差（百分点）", [
        [label, subset["n"], *[v for m in METRICS for v in (
            f'{subset[m]["current"]} / {subset[m]["reference"]}', subset[m]["delta_pp"])]]
        for label, subset in subsets.items()])
    if "macro" in pair:
        lines += table(f"仓库宏平均|{arm}|{ref}|差值（百分点）", [
            [name, display(g["current"], True), display(g["reference"], True), g["delta_pp"]]
            for m, name in METRICS.items() for g in [pair["macro"][m]]])
    if "primary" in pair:
        p = pair["primary"]
        as_rate = p["key"] != "invalid_per_start"
        lines += [f'预登记主指标为{p["name"]}，按双方启动的同题同轮统计。'
                  f'{arm} 为 {display(p["current"], as_rate)}，{ref} 为 {display(p["reference"], as_rate)}，'
                  f'相对改善 {display(p["improvement"], True)}。'
                  f'候选有 {p["observed"]} 条触发记录，其中 {len(p["triggered"])} 条触发对应机制。', ""]
        if not as_rate:
            lines += table("版本|复现尝试率|至少一次有效复现率", [
                [name, display(g["attempted_rate"], True), display(g["valid_reproduction_rate"], True)]
                for name, g in ((arm, pair["all_started"]["current"]), (ref, pair["all_started"]["reference"]))])
    if "trigger" in pair:
        trig = pair["trigger"]
        hits = "、".join(trig["triggered"]) or "无"
        lines += [f'完整组有触发记录 {trig["observed"]} 次，其中对应机制触发的题次为 {hits}。', ""]
    lines += ["### 配对消耗", ""]
    sets = {"双方启动": pair["all_started"], "用量完整": pair["metered"], "双项可比": pair["comparable"]}
    if "trigger" in pair:
        sets["完整组触发且用量完整"] = pair["trigger"]["costs"]
    lines += costs_table([(f"{label} · {name}", data[side]) for label, data in sets.items()
                         for side, name in (("current", arm), ("reference", ref))])
    lines += table("范围|对数|总 token 增幅|执行耗时中位数增幅", [
        [label, len(g["slots"]), display(g["token_change"], True), display(g["duration_change"], True)]
        for label, g in sets.items()])
    lines += ["### 双项可比集合按交付分层", ""]
    lines += table(f"交付结果|对数|{arm} 总 token|{ref} 总 token|{arm} 中位秒|{ref} 中位秒", [
        [label, len(g["slots"]), g["current"]["total"]["tokens"], g["reference"]["total"]["tokens"],
         g["current"]["median_seconds"], g["reference"]["median_seconds"]] for label, g in pair["strata"].items()])
    return lines


def markdown(report):
    """从脱敏 report 返回中文 Markdown；正文只插入已校验标识、数值和常量。"""
    groups = report["groups"]
    lines = [f'# {report["phase"]} 批次统计', "", f'协议 {report["protocol"]}。'
             f'每组计划 {report["planned_cases"]} 题，预检合格 {report["eligible_cases"]} 题，'
             f'全批含追加轮共启动 {report["started"]} 次。', ""]
    if "stability" in report:
        lines += ["主表只计首试，稳定性另列。", ""]
    elif report["phase"] == "ablation":
        lines += ["主表合计两轮试次，题均差和区间对每题等权。", ""]
    elif report["phase"] == "calibration":
        lines += ["单臂校准不作改进判断。", ""]
    lines += table("版本|计划|预检合格|未启动（合格）|启动|可评分|设施无效|其余不可评分|用量完整", [
        [g[k] for k in ("arm", "planned", "eligible", "unstarted", "started", "valid",
                        "infrastructure", "ungraded", "complete")] for g in groups])
    lines += table("版本|交付|交付率|按计划下限|通过|通过率|按计划下限|入口复验|交付且入口复验", [
        [g["arm"], *[v for m in METRICS for v in
                     (g[m], display(g["rates"][m], True), display(g["planned_lower_bounds"][m], True))],
         g["verified"], g["verified_delivery"]] for g in groups])
    lines += costs_table([(g["arm"], g["costs"]) for g in groups])
    if report["phase"] == "calibration":
        lines += table("仓库|预检合格|启动|可评分|交付|通过|用量完整", [
            [repo, g["eligible"], g["started"], g["valid"], g["delivered"], g["resolved"], g["complete"]]
            for repo, g in groups[0]["by_repo"].items()])
    lines += ["交付率和独立评分通过率以全部启动为分母。≥ 表示已知下限，— 表示不适用或不可估计。"
              "没有真实账单，无法估计金额。响应同名不保证服务端版本固定。", ""]
    if any(g["arm"] == "M" for g in groups):
        lines += ["M 保留原生非流式循环，每条 Bash 动作计一次工具，正常结束要求 Submitted，无入口协议。", ""]
    if report["comparisons"]:
        lines += [f'按同题同轮配对，题号后 # 为轮次。质量对照要求双方可评分，用量集合只要求双方计量完整，'
                  f'双项可比为二者交集。题级配对自助抽样 {report["draws"]} 次，种子 {report["seed"]}。', ""]
    for pair in report["comparisons"]:
        lines += comparison_lines(pair)
    if "stability" in report:
        s = report["stability"]
        lines += ["## 稳定性", "", f'预选 {s["planned"]} 题，预检合格 {s["eligible"]} 题。仅纳入三轮均可评分的题。', ""]
        lines += table("版本|三轮可判题数|至少一次交付|三次均交付|追加轮已启动|追加轮可评分|追加轮用量完整", [
            [arm, g["n"], g["any3"], g["all3"], extra["started"], extra["valid"], extra["complete"]]
            for (arm, g), extra in zip(s["groups"].items(), report["additional"], strict=True)])
        lines += table("Hstar 对照组|共同题数|至少一次（Hstar / 对照）|全部（Hstar / 对照）", [
            [ref, g["n"], *[" / ".join(map(str, g[m])) for m in ("any3", "all3")]]
            for ref, g in s["comparisons"].items()])
    rev = report["review"]
    lines += ["## 复核入口", "", f'全批独立通过但未交付 {len(rev["passed_undelivered"])} 次，'
              f'入口复验通过但独立评分失败 {len(rev["verified_failed"])} 次。'
              f'完整用量的 P95 为 {display(rev["token_p95"])} token。'
              "逐次证据见 [明细](analysis.csv)，复核清单及可比题号见 [统计原件](analysis.json)。", ""]
    return "\n".join(lines)


def csv_rows(rows):
    """把同类脱敏 rows 写成带 BOM 的 CSV 字符串；缺测留空，零原样保留。"""
    stream = io.StringIO(newline="")
    columns = dict.fromkeys(k for row in rows for k in row)
    writer = csv.DictWriter(stream, fieldnames=list(columns))
    writer.writeheader()
    writer.writerows(rows)
    return "\ufeff" + stream.getvalue()


def write_report(phase):
    """核验并分析 phase 后原子替换该批派生报表，返回输出目录；不接收自定义路径。"""
    report = analyse(phase)
    summary = []
    for pair in report["comparisons"]:
        for metric in METRICS:
            q = pair["quality"][metric]
            boot = q["bootstrap"]
            lo, hi = boot["interval_pp"] or (None, None)
            summary.append(dict(
                candidate=pair["candidate"], reference=pair["reference"], metric=metric,
                matched=pair["quality"]["n"], metered=len(pair["metered"]["slots"]),
                cost_matched=len(pair["comparable"]["slots"]), wins=len(q["wins"]), losses=len(q["losses"]),
                ties=q["ties"], delta_pp=q["delta_pp"], cases=boot["cases"], lower_pp=lo, upper_pp=hi,
                token_change=pair["comparable"]["token_change"], duration_change=pair["comparable"]["duration_change"],
            ))
    files = {"analysis.json": json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
             "analysis.csv": csv_rows(report["trials"]), "analysis.md": markdown(report)}
    if summary:
        files["comparisons.csv"] = csv_rows(summary)
    target = r.ROOT / "output" / "study-v5" / phase
    r.require(target.resolve() == target, "输出目录越界")
    target.mkdir(parents=True, exist_ok=True)
    for name, value in files.items():
        with NamedTemporaryFile(dir=target, delete=False) as stream:
            stream.write(value.encode("utf8"))
            temporary = Path(stream.name)
        os.replace(temporary, target / name)
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=r.PHASES, help="已发布的单个批次")
    try:
        print(write_report(parser.parse_args().phase))
    except (KeyError, ValueError, OSError, TypeError):
        # Pydantic 校验异常可能带有原始值，命令行不回显输入片段。
        raise SystemExit("未生成报告，请核验公告、统一解封状态、已启动回执及输出目录。") from None
