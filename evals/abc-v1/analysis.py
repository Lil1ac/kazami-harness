"""四组开发筛选的离线分析。拒绝提前访问试次，仅输出工作区内的脱敏汇总。"""

import argparse
from collections import Counter
import json
import math
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile


def local_modules():
    """返回登记、共享统计和只读网页校验模块，恢复加载路径与同名模块，不触发签发、调度或解封。"""
    path = sys.path[:]
    saved = {name: sys.modules.pop(name, None) for name in ("registry", "materials")}
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import registry

        shared = registry.shared("analysis_report")
        from agent_harness.evaluation import single_study

        return registry, shared, single_study
    finally:
        sys.path[:] = path
        for name, original in saved.items():
            sys.modules.pop(name, None)
            if original is not None:
                sys.modules[name] = original


r, m, ui = local_modules()  # 使用本次登记、共享纯统计和工作台固定的签发件摘要。
RISKS = ("criteria_removed", "expectation_changed", "weaker_check", "entry_changed",
         "entry_unobserved", "coarse_result", "missing_control")  # A 输出允许的七类复查信号。
SOURCES = ("system", "user", "assistant", "read_file", "search_files", "run_command",
           "read_context", "other_tools", "definitions", "framing")  # B 中互斥的最终请求字节来源。
SIGNALS = ("delivery_reserve", "delivery_replan", "delivery_blocked", "candidate_changed")  # C 专属调度干预。
STOP_CODES = {
    "final_answer", "completed", "max_tool_calls", "batch_rejected", "max_model_turns", "run_timeout",
    "model_timeout", "model_turn_timeout", "command_timeout", "context_reserve", "context_summary_invalid",
    "max_model_input_tokens", "max_model_input_bytes", "entry_unverified", "candidate_changed", "no_progress",
    "host_interrupted", "internal_error", "handoff_tools_disabled", "model_error", "request_timeout",
}  # 其他停止代码统一归为 other，不将任意文本直接写入表格。


def payload(path, maximum=8 << 20):
    """读取固定文件 path 的原始字节，要求没有路径跳转且不超过 maximum 字节，默认 8 MiB。"""
    r.require(path.resolve() == path and path.is_file() and path.stat().st_size <= maximum, "文件缺失、过大或越界")
    return path.read_bytes()


def released():
    """返回统一解封的公告摘要、公告和日程。只读登记材料，所有身份、数量和顺序检查通过前不接触试次。"""
    raw = payload(r.HERE / "published.json")
    data = m.study.Publication.model_validate_json(raw, strict=True)
    r.require(data.state == "complete" and data.active is None and data.unsealed
              and len(data.batches) == 1 and data.max_trials == data.started == len(data.trials) == 48
              and data.batches[0].started == data.batches[0].finished == 48
              and len({t.report for t in data.trials}) == 48, "未统一解封或试次数量不符")
    protocol = payload(r.HERE / "protocol.json")
    plan = json.loads(protocol)
    seal_bytes = payload(r.HERE / "seal.json")
    r.require(r.sha(seal_bytes) == ui.SEAL, "签发件与工作台冻结记录不一致")
    seal = json.loads(seal_bytes)
    schedule = payload(r.HOME / "single.json")
    spec = json.loads(schedule)
    r.require(data.protocol == r.sha(protocol) == r.sha(payload(r.PLAN)) == seal["protocol"] == spec["protocol"]
              and seal["batch"] == r.sha(schedule) and data.archives == seal["archives"] == spec["digests"]
              and set(data.archives) == set(r.ARMS) and len(set(data.archives.values())) == 4
              and data.archives["H0"] == plan["base"] == r.BASE
              and plan["hypotheses"] == r.sha(payload(r.HERE / "preregistration.md")), "协议、归档或判据漂移")
    r.require(plan["study"] == r.STUDY and plan["seed"] == r.SEED and plan["arms"] == r.ARMS
              and plan["max_trials"] == 48 and plan["max_calls"] == data.max_calls == 2880
              and plan["limits"] == r.LIMITS and plan["phases"] == r.CAPS
              and plan["context_policy"] == "hybrid_budgeted" and plan["previous"] == r.ORIGINAL
              and plan["model"] == data.requested == r.MODEL and plan["endpoint"] == r.ENDPOINT
              and data.calls == sum(t.calls for t in data.trials) <= 2880, "登记身份或账本异常")
    detail, slots = r.design(r.PHASE, r.ARMS, plan["cases"])
    r.require(data.batches[0].model_dump(exclude={"started", "finished"}) == detail == spec["details"]
              and slots == spec["slots"] and spec["sources"] == {a: a for a in r.ARMS}, "未按冻结日程执行")
    for t, slot in zip(data.trials, slots, strict=True):
        r.require((t.batch, t.case, t.arm, t.repeat) == (r.PHASE, slot["case"], slot["arm"], 1)
                  and t.calls <= 60 and t.tools <= 40 and t.verified is not None
                  and (not (t.verified or t.resolved) or t.patch)
                  and (not t.delivered or t.resolved) and (not t.resolved or t.valid)
                  and sum(t.responses.values()) <= t.calls and (t.cached is None) == (t.uncached is None)
                  and (t.cached or 0) + (t.uncached or 0) <= t.tokens, "试次分组、质量或用量异常")
    return r.sha(raw), data, slots


def events(path, run):
    """从已解封 run 的固定事件文件 path 顺序返回记录；错位、缺失和异常行拒绝统计。"""
    r.require(path.resolve() == path and path.is_file(), "事件文件缺失或越界")
    previous = 0
    with path.open("rb") as stream:
        for line in stream:
            event = json.loads(line)
            r.require(event["run_id"] == run and event["seq"] == previous + 1, "事件身份或顺序异常")
            previous = event["seq"]
            yield event
    r.require(previous > 0, "缺少事件")


def command_kind(arguments):
    """由已实际开始的工具参数 arguments 提取协议动作，不保留脚本名、测试名、命令或内容。"""
    try:
        args = json.loads(arguments)
    except (ValueError, TypeError):
        return None
    argv = args.get("argv") if isinstance(args, dict) else None
    if isinstance(argv, list) and argv and argv[0] in ("harness-reproduce", "harness-deliver", "harness-compare"):
        return argv[0]
    return None


def reproduced(fact):
    """判断入口事实 fact 是否有真实的基线失败且未被入口检查退回，返回布尔值。"""
    return (fact.get("baseline") or {}).get("status") == "failed" and not fact.get("next_action")


def evidence(log, arm, entry):
    """从单次 log 事件流及最终 entry 提取 arm 的新机制证据。返回数值、布尔和固定枚举，绝不透传正文。"""
    commands, checks = {}, {}  # 仅关联已执行命令与已接纳投影，跳过整批未执行的模拟结果。
    registrations, implicit = [], False  # 显式登记的事件号和有效性。自动登记单列，避免改变首次口径。
    intervention, sources, counts = Counter(), Counter(), Counter()
    risks, checkpoint, used = set(), {}, set()
    for event in log:
        kind, p, seq = event["type"], event["payload"], event["seq"]
        if kind == "tool_started":
            if p["name"] == "run_command":
                commands[p["call_id"]] = command_kind(p.get("arguments_json"))
            if p["name"] == "read_context":
                counts["context_attempts"] += 1
        elif kind == "tool_result":
            result = p["result"]
            fact = result.get("data") or {}
            operation = commands.pop(p["call_id"], None)
            if operation == "harness-reproduce":
                registrations.append((seq, bool(result.get("ok") and reproduced(fact))))
            elif operation == "harness-deliver":
                counts["entry_attempts"] += 1
                implicit |= reproduced(fact)
            elif operation == "harness-compare":
                counts["compared"] += 1
            if p["name"] == "read_context" and result.get("ok"):
                counts["context_success"] += 1
            if arm == "A" and operation in ("harness-reproduce", "harness-deliver"):
                a = fact.get("behavior") or {}
                if a.get("checks", 0) > 0 and a.get("baseline_failures", 0) > 0 and reproduced(fact):
                    counts["contracts"] += 1
                risks.update(set(a.get("risks", [])) & set(RISKS))
                if a.get("review") == "requested" and fact.get("coverage_review"):
                    counts["reviewed"] += 1
        elif kind == "agent_progress":
            reason = p.get("reason")
            if reason in (*SIGNALS, "batch_too_large", "batch_rejected", "stalled"):
                intervention[reason] += 1
            if arm == "C" and p.get("reserved_tool_calls") == 1:
                counts["reserved"] += 1
        elif arm == "B" and kind == "context_action" and p.get("kind") == "offload" and p.get("reason") == "read_checkpoint":
            before, after = p["before_bytes"], p["after_bytes"]
            r.require(type(before) is int and type(after) is int and before > after >= 0, "归档字节异常")
            checkpoint.setdefault(p["model_turn"], []).append(before - after)
        elif arm == "B" and kind == "context_checked" and p.get("allowed"):
            checks[seq] = p["input_bytes"]
        elif arm == "B" and kind == "model_request_started":
            counts["requests"] += 1
            breakdown = p.get("source_bytes")
            if breakdown is not None:
                r.require(set(breakdown) == set(SOURCES)
                          and all(type(v) is int and v >= 0 for v in breakdown.values()), "输入分类异常")
                if "input_check_seq" in p:
                    r.require(sum(breakdown.values()) == checks[p["input_check_seq"]], "投影输入字节未对平")
                counts["classified"] += 1
                sources.update(breakdown)
            if p["model_turn"] in checkpoint:
                used.add(p["model_turn"])

    # 以首次显式登记为主，自动登记只补足“曾有效复现”。原有 H1/H2/H3 的触发编码不参与任何计算。
    good = [seq for seq, ok in registrations if ok]
    result = dict(first_valid=bool(registrations and registrations[0][1]), explicit_attempted=bool(registrations),
                  valid_reproductions=len(good), invalid_reproductions=len(registrations) - len(good),
                  first_reproduction_seq=good[0] if good else None, reproduced=bool(good or implicit or reproduced(entry)),
                  entry_attempts=counts["entry_attempts"], compared=counts["compared"],
                  archive_attempts=counts["context_attempts"], archive_success=counts["context_success"],
                  resized=intervention["batch_too_large"], stalled=intervention["stalled"], triggered=None)
    if arm == "A":
        a = entry.get("behavior") or {}
        risks.update(set(a.get("risks", [])) & set(RISKS))
        effective = reproduced(entry) and a.get("checks", 0) > 0 and a.get("baseline_failures", 0) > 0
        result.update(triggered=bool(counts["contracts"] or effective), risks=",".join(sorted(risks)),
                      weakened=bool(risks & {"criteria_removed", "expectation_changed", "weaker_check"}),
                      reviewed=bool(counts["reviewed"]), supplemented=a.get("review") == "supplemented",
                      limited=a.get("review") == "limited")
        for key in ("checks", "positive", "negative", "regression", "baseline_failures", "preserved"):
            value = a.get(key)
            result["a_" + key] = value if type(value) is int and value >= 0 else None
    if arm == "B":
        savings = [n for turn in used for n in checkpoint[turn]]
        result.update(triggered=bool(used), offloaded=bool(used), offloaded_items=len(savings),
                      saved_bytes=sum(savings), source_requests=counts["classified"], issued=counts["requests"])
        result.update({"bytes_" + key: sources[key] if counts["classified"] else None for key in SOURCES})
    if arm == "C":
        result.update(triggered=bool(counts["reserved"] or any(intervention[k] for k in SIGNALS)),
                      reserved=bool(counts["reserved"]), **{k: intervention[k] for k in SIGNALS})
    return result


def failed_tests(stats, key):
    """按 stats 中 key 指定的目标或回归测试通过数、总数返回失败数，未评分返回 None。"""
    values = stats.get(key)
    if values is None:
        return None
    r.require(len(values) == 2 and all(type(v) is int for v in values) and 0 <= values[0] <= values[1],
              "官方测试计数异常")
    return values[1] - values[0]


def outcome(row):
    """将单条 row 的质量归入互斥类别。候选复验、预算、超时等另列，不能据停止原因推断补丁错误。"""
    if row["delivered"]:
        return "正常交付"
    if row["resolved"]:
        return "通过未交付"
    if not row["valid"]:
        return "基础设施无效" if row["invalid"] == "infrastructure" else "其他不可评分"
    if row["target_failed"] and row["regression_failed"]:
        return "目标与回归均失"
    if row["target_failed"]:
        return "目标未过"
    if row["regression_failed"]:
        return "回归未过"
    return "其他独立失败"


def project(slot, trial, source):
    """交叉核对解封日程 slot、公告 trial 与归档 source，返回单个试次的脱敏字段白名单。"""
    run = slot["run"]
    directory = r.TRIALS / run
    receipt = directory / "result.json"
    summary = m.project(trial, receipt, run)
    for number in (1, 2, 3):
        summary.pop(f"triggered_{number}")
    raw = payload(receipt)
    stats = json.loads(raw)["stats"]
    report = payload(directory / "r/.evaluations" / trial.report / "report.json", 32 << 20)
    r.require(summary["receipt_sha256"] == r.sha(raw) and stats["report_sha256"] == r.sha(report)
              and summary["source_sha256"] == source, "回执、归档或报告摘要冲突")
    detail, = json.loads(report)["trials"]
    entry = detail.get("entry") or {}
    r.require((detail["run_id"], detail["case_id"], detail["strategy"]) == (run, trial.case, trial.arm)
              and detail.get("patch_sha256") == trial.patch and (entry.get("status") == "verified") == trial.verified
              and (not trial.verified or entry["patch_sha256"] == entry["submitted_sha256"] == trial.patch),
              "补丁或验证身份异常")
    summary.update(evidence(events(directory / "r" / run / "events.jsonl", run), trial.arm, entry))
    stop = trial.stop if trial.stop in STOP_CODES else "other"
    exhausted = stop == "max_tool_calls" and trial.tools == r.LIMITS["max_tool_calls"]
    # 旧执行器可能在整批无法容纳时以同一个限额原因结束。保留原代码并另报未用满的次数。
    legacy = trial.arm != "C" and stop == "max_tool_calls" and not exhausted
    rejected = stop == "batch_rejected" or legacy
    budget_exit = stop in {"max_tool_calls", "batch_rejected"}
    timeout = stats.get("status") == "timed_out" or stop.endswith("timeout")
    row = dict(**slot, repo=m.repository(trial.case), started=True, **summary)
    row.update(stop=stop, exhausted=exhausted, rejected=rejected, legacy_rejected=legacy, budget_exit=budget_exit,
               timeout=timeout, early=not (budget_exit or timeout or stats.get("status") == "completed"),
               tokens_lower_bound=not trial.complete, empty_patch=trial.patch == r.sha(b""),
               changed=entry.get("status") == "candidate_changed",
               target_failed=failed_tests(stats, "target"), regression_failed=failed_tests(stats, "regression"))
    row["outcome"] = outcome(row)
    return row


def grouped(arm, rows):
    """在全批 rows 中按 arm 汇总全部启动、验证、复现和竞争性退出；返回分母明确的统计。"""
    selected = [row for row in rows if row["arm"] == arm]
    g = m.group(arm, selected, 12)
    for key in ("first_valid", "explicit_attempted", "reproduced", "exhausted", "rejected", "legacy_rejected", "budget_exit",
                "timeout", "early", "changed", "empty_patch", "passed_undelivered", "verified_failed", "resized",
                "stalled", "archive_attempts", "archive_success", "entry_attempts", "compared"):
        g[key] = sum(t[key] for t in selected)
    g["verified_valid"] = sum(t["verified"] and t["valid"] for t in selected)
    g["false_rate"] = m.ratio(g["verified_failed"], g["verified_valid"])
    g["first_rate"] = m.ratio(g["first_valid"], g["started"])
    g["budget_rate"] = m.ratio(g["budget_exit"], g["started"])
    g["triggered"] = None if arm == "H0" else sum(t["triggered"] for t in selected)
    g["outcomes"] = Counter(t["outcome"] for t in selected)
    g["unchecked_delivery"] = g["delivered"] - g["verified_delivery"]
    if arm == "A":
        g["risk_count"] = sum(bool(t["risks"]) for t in selected)
        g["risks"] = Counter(k for t in selected for k in t["risks"].split(",") if k)
        for key in ("weakened", "reviewed", "supplemented", "limited"):
            g[key] = sum(t[key] for t in selected)
    if arm == "B":
        for key in ("offloaded", "offloaded_items", "saved_bytes", "source_requests", "issued"):
            g[key] = sum(t[key] for t in selected)
        g["sources"] = {k: sum(t["bytes_" + k] or 0 for t in selected) for k in SOURCES}
    if arm == "C":
        for key in ("reserved", *SIGNALS):
            g[key] = sum(bool(t[key]) for t in selected)
    return g


def difference(current, reference):
    """返回数值 current 减 reference 的绝对差，有任何一项未知则返回 None。"""
    return current - reference if current is not None and reference is not None else None


def cost_effect(cost):
    """由完整配对集合 cost 返回总量、时长与回读的差异。比率按原始精度计算，零分母不估计。"""
    now, old = cost["current"]["total"], cost["reference"]["total"]
    return dict(input=m.change(now["input_tokens"], old["input_tokens"]),
                uncached=m.change(now["uncached"], old["uncached"]), seconds=cost["duration_change"],
                rereads=difference(now["rereads"], old["rereads"]), returns=difference(now["returns"], old["returns"]))


def compare(arm, rows):
    """将 arm 和 H0 的 rows 做同题配对；另按全程同名且质量、计量均有效的交集估计敏感性。"""
    pair = m.compare(r.PHASE, rows, arm, "H0")
    by_slot = {(row["arm"], m.slot_id(row)): row for row in rows}
    matched = [(by_slot[arm, key], by_slot["H0", key]) for key in pair["same_model"]["slots"]]
    pair["same_costs"] = m.paired_costs(matched)
    for subset in ("comparable", "same_costs"):
        cost = pair[subset]
        cost["effects"] = cost_effect(cost)
        cost["budget_exits"] = [sum(by_slot[a, slot]["budget_exit"] for slot in cost["slots"]) for a in (arm, "H0")]
    patch = pair["quality"]["resolved"]
    interval = patch["bootstrap"]["interval_pp"]
    if interval and interval[0] <= 0 <= interval[1]:
        pair["cautions"].append("补丁通过差的区间包含零")
    if len(patch["wins"]) + len(patch["losses"]) == 1:
        pair["cautions"].append("补丁通过变化仅来自一道题")
    return pair


def decision(current, baseline, pair):
    """以当前组 current、对照 baseline 和配对 pair 返回事前筛选结果，不自动作出默认替换决定。"""
    arm = current["arm"]
    if arm == "A":
        rate = current["false_rate"]
        met = None if rate is None else rate < .15 and current["first_rate"] >= baseline["first_rate"]
    elif arm == "B":
        cost = pair["comparable"]
        effects = cost["effects"]
        a, h = cost["current"]["total"], cost["reference"]["total"]
        if None in (effects["input"], effects["seconds"], effects["rereads"], a["uncached"], h["uncached"]):
            met = None
        else:
            # 中位时间可能带小数，恰好下降 10% 时避免二进制表示造成阈值误判。
            fast = effects["seconds"] <= -.10 or math.isclose(effects["seconds"], -.10, rel_tol=1e-12)
            met = (effects["input"] <= -.15 and fast and a["uncached"] <= h["uncached"]
                   and effects["rereads"] <= 0 and current["budget_exit"] <= baseline["budget_exit"])
    else:
        conversion = current["costs"]["conversion"]
        met = None if conversion is None else current["budget_rate"] < .20 and conversion >= .90
    delivery = current["delivered"] - baseline["delivered"]
    patch = current["resolved"] - baseline["resolved"]
    caveats = list(pair["cautions"])
    if not current["triggered"]:
        caveats.append("未见本组机制实际触发")
    for key, label in (("verified", "入口复验通过减少"), ("reproduced", "有效复现覆盖减少"),
                       ("valid", "可评分试次减少"), ("complete", "计量完整试次减少")):
        if current[key] < baseline[key]:
            caveats.append(label)
    if current["early"] + current["timeout"] > baseline["early"] + baseline["timeout"]:
        caveats.append("其他提前退出或超时合计增加")
    if current["unchecked_delivery"]:
        caveats.append("存在未复验的正常交付，须核查")
    if delivery < 0 or patch < 0:
        screen = "质量下降，不替换"
    elif not current["triggered"] or not pair["quality"]["n"]:
        screen = "无触发或无有效配对"
    elif delivery > 0 or met:
        screen = "可提议复验，须先核查风险"
    else:
        screen = "未达到复验判据"
    return dict(arm=arm, delivered=delivery, resolved=patch, met=met, screen=screen, caveats=caveats)


def analyse():
    """返回完整脱敏统计。先验公告、再读当前 48 份单项原件，最后复核公告摘要未变化。"""
    publication, data, slots = released()
    rows = [project(slot, trial, data.archives[trial.arm]) for trial, slot in zip(data.trials, slots, strict=True)]
    r.require(r.sha(payload(r.HERE / "published.json")) == publication, "公告已更改")
    groups = {a: grouped(a, rows) for a in r.ARMS}
    pairs = {a: compare(a, rows) for a in r.ARMS[1:]}
    screens = [decision(groups[a], groups["H0"], pair) for a, pair in pairs.items()]
    return dict(publication=publication, protocol=data.protocol, rows=rows, groups=groups, pairs=pairs, screens=screens)


def pct(value):
    """将比例 value 转为百分数，缺失为 None；仅供输出，不在判据中四舍五入。"""
    return None if value is None else round(100 * value, 6)


def mechanisms(report):
    """从 report 生成与公告字节绑定的最小网页摘要，非适用机制留空，不包括题号或任何证据正文。"""
    groups = []
    pairs = []
    for arm, g in report["groups"].items():
        groups.append(dict(arm=arm, reproduced=g["reproduced"], false_verified=g["verified_failed"],
                           verified_valid=g["verified_valid"], budget_exit=g["budget_exit"], triggered=g["triggered"],
                           reviewed=g.get("reviewed"), supplemented=g.get("supplemented"), offloaded=g.get("offloaded"),
                           reserved=g.get("reserved"), rejected=g["rejected"] if arm == "C" else None))
    for arm, pair in report["pairs"].items():
        cost = pair["comparable"]
        effect = cost["effects"]
        pairs.append(dict(arm=arm, n=pair["quality"]["n"], input_delta_pct=pct(effect["input"]),
                          uncached_delta_pct=pct(effect["uncached"]), seconds_delta_pct=pct(effect["seconds"]),
                          rereads_delta=effect["rereads"], usage_n=len(cost["slots"])))
    return dict(publication=report["publication"], groups=groups, pairs=pairs)


def pair_rows(report):
    """为 report 的每个候选、指标返回 CSV 一行，配对数、进退题号、区间与主要成本同列。"""
    output = []
    for arm, pair in report["pairs"].items():
        for key in m.METRICS:
            score = pair["quality"][key]
            lo, hi = score["bootstrap"]["interval_pp"] or (None, None)
            view = pair["comparable"]
            effect = view["effects"]
            output.append(dict(arm=arm, reference="H0", metric=key, quality_n=pair["quality"]["n"],
                               current=score["current"], control=score["reference"],
                               wins=len(score["wins"]), losses=len(score["losses"]), ties=score["ties"],
                               win_cases=",".join(score["wins"]), loss_cases=",".join(score["losses"]),
                               delta_pp=score["delta_pp"], lower_pp=lo, upper_pp=hi, draws=m.DRAWS, seed=r.SEED,
                               usage_n=len(view["slots"]), metered_n=len(pair["metered"]["slots"]),
                               same_model_n=pair["same_model"]["n"], same_delta_pp=pair["same_model"][key]["delta_pp"],
                               input_delta_pct=pct(effect["input"]), uncached_delta_pct=pct(effect["uncached"]),
                               seconds_delta_pct=pct(effect["seconds"]), rereads_delta=effect["rereads"],
                               returns_delta=effect["returns"]))
    return output


def rate(number, total):
    """将 number 与 total 显示成带分母的百分比，零分母返回不可估计符号。"""
    return f"{number}/{total}（{m.display(m.ratio(number, total), True)}）" if total else "—"


def markdown(report):
    """生成 report 的中文筛选报告，所有结论按首试全量、质量配对或计量交集分别标注。"""
    g, pairs = report["groups"], report["pairs"]
    a, b, c = (g[arm] for arm in ("A", "B", "C"))
    lines = ["# 四组开发实验 · 单项筛选", "",
             "12 道已用于开发的仓库题，每题 H0、A、B、C 各一次，共 48 次。"
             "三项改动分别与同批 H0 对照，不推断组合或正式留出集表现，也不自动替换默认版本。", "",
             "## 首试质量与筛选", "",
             "正常交付要求原生正常结束并且官方评分通过。补丁通过不要求执行器正常结束。"
             "两项比例均以本组全部启动为分母。入口复验另按送评补丁摘要核对。", ""]
    lines += m.table("组别|启动|可评分|完整用量|正常交付|补丁通过|入口复验通过|交付且复验通过|补丁通过转交付", [
        [x["arm"], x["started"], x["valid"], x["complete"], rate(x["delivered"], x["started"]),
         rate(x["resolved"], x["started"]), x["verified"], x["verified_delivery"], rate(x["delivered"], x["resolved"])]
        for x in g.values()])
    labels = {True: "达到", False: "未达", None: "不可估计"}
    lines += m.table("组别|交付净增题数|补丁净增题数|单项目标|实触发试次|初筛", [
        [s["arm"], s["delivered"], s["resolved"], labels[s["met"]], g[s["arm"]]["triggered"], s["screen"]]
        for s in report["screens"]])
    for s in report["screens"]:
        lines.append(f'- {s["arm"]}　' + ("。".join(s["caveats"]) or "仍需独立复验") + "。")
    lines += ["", "任一质量项下降就不直接替换。若交付净增且独立通过不降，或两项均不退且达到单项目标，"
              "可考虑复验。须另外排查少验证、提前退出、未计成本和隐藏副作用。"
              "有效覆盖低于九成、差异由单题驱动、区间跨零或无触发，均不能声称稳定优势。", "",
              "## 可评分配对", "",
              f"仅纳入同题双方均可评分的配对。差值按候选减 H0 计算，以题为单位重采样 {m.DRAWS} 次，"
              f"种子 {r.SEED}。同名敏感性还要求双方计量完整、每次响应均有同一名称，不能据此确认供应商版本。", ""]
    scores = []
    details = []
    for arm, pair in pairs.items():
        for key, label in m.METRICS.items():
            score = pair["quality"][key]
            interval = score["bootstrap"]["interval_pp"]
            scores.append([arm, label, rate(pair["quality"]["n"], 12),
                           f'{len(score["wins"])} / {len(score["losses"])} / {score["ties"]}', score["delta_pp"],
                           " 至 ".join(map(m.display, interval)) if interval else "—",
                           pair["same_model"]["n"], pair["same_model"][key]["delta_pp"]])
            wins = "、".join(s.split("#")[0] for s in score["wins"]) or "无"
            losses = "、".join(s.split("#")[0] for s in score["losses"]) or "无"
            details.append([arm, label, wins, losses])
    lines += m.table("组别|指标|配对覆盖|胜 / 负 / 平|差值（百分点）|95% 区间|同名对数|同名差值（百分点）", scores)
    lines += m.table("组别|指标|仅候选成功|仅 H0 成功", details)
    lines += ["## 成本与响应同名敏感性", "",
              "全量表包含未交付和不可评分的消耗。≥ 表示缺失用量时的已知下限，— 表示不可估计或不适用。"
              "执行器秒数不含镜像准备、排队和独立评分。未提供账单，不估计金额。", ""]
    lines += m.costs_table([(arm, group["costs"]) for arm, group in g.items()])
    costs = []
    for arm, pair in pairs.items():
        for key, scope in (("comparable", "可比"), ("same_costs", "同名")):
            subset = pair[key]
            delta = subset["effects"]
            costs.append([arm, scope, len(subset["slots"]), *[m.display(delta[k], True) for k in ("input", "uncached", "seconds")],
                          delta["rereads"], delta["returns"], " / ".join(map(str, subset["budget_exits"]))])
    lines += ["可比集合同时要求双方质量有效和用量完整。同名集合在此基础上继续筛选。"
              "输入、未缓存输入按配对总量比较，时间按各侧中位数比较。重复读指同版本同范围的文件再读，"
              "归档回读为成功的 read_context，均按次数差列出。", ""]
    lines += m.table("组别|集合|对数|输入变化|未缓存变化|中位秒数变化|重复读差|归档回读差|预算退出（候选 / H0）", costs)
    lines += ["## A · 行为验证", "",
              "目标为可评分且入口复验通过的子集中官方失败比例低于 15%，首次有效复现比例不降。"
              "首次按实际执行的首次显式登记是否复现缺陷统计，主分母为全部启动。曾有效复现另含交付时自动登记。", ""]
    lines += m.table("组别|复验后官方失败|首次有效 / 启动|首次有效 / 尝试|曾有效复现|无有效复现|提交复验次数|公开对照次数", [
        [arm, rate(x["verified_failed"], x["verified_valid"]), rate(x["first_valid"], x["started"]),
         rate(x["first_valid"], x["explicit_attempted"]), x["reproduced"], x["started"] - x["reproduced"],
         x["entry_attempts"], x["compared"]] for arm, x in g.items()])
    lines += [f'A 组有 {a["triggered"]} 次形成有效行为条件，{a["risk_count"]} 次出现风险，其中弱化信号 {a["weakened"]} 次。'
              f'收到复查提示 {a["reviewed"]} 次，最终有补充证据 {a["supplemented"]} 次，保留限制 {a["limited"]} 次。'
              "均按试次去重，补证包括同补丁增加验收条件或相关公开对照成功，可能早于提示。弱化信号不能证明有意放宽条件。", ""]
    lines += m.table("移除条件|改变预期|同补丁改脚本后通过|入口变化|入口未观测|仅真假值|缺少保持项", [
        [a["risks"][k] for k in RISKS]])
    lines += ["## B · 上下文管理", "",
              "目标为可比配对输入下降至少 15%、执行器耗时中位数下降至少 10%，且未缓存输入、重复读次数和全组预算退出均不增加。"
              "文件重复读取与归档回读分列。", ""]
    cost = pairs["B"]["comparable"]
    lines += m.table("可比版本|输入 token|未缓存输入|执行中位秒|重复读|归档回读", [
        [arm, side["total"]["input_tokens"], side["total"]["uncached"], side["median_seconds"],
         side["total"]["rereads"], side["total"]["returns"]]
        for arm, side in (("B", cost["current"]), ("H0", cost["reference"]))])
    lines += [f'B 组有 {b["offloaded"]} 次将早期只读内容归档并在同轮发起请求，共 {b["offloaded_items"]} 项，'
              f'该轮投影合计减少 {b["saved_bytes"]:,} 字节。归档回读尝试 {b["archive_attempts"]} 次，'
              f'成功 {b["archive_success"]} 次。输入分类覆盖 {b["source_requests"]}/{b["issued"]} 次请求意图。'
              "下表汇总已分类的序列化字节，无法据此推断计费 token 或缓存命中数。", ""]
    lines += m.table("系统|用户|助手|文件|搜索|命令|回读|其他工具|定义|外层结构", [
        [b["sources"][k] if b["source_requests"] else None for k in SOURCES]])
    lines += ["## C · 交付调度与退出", "",
              "目标为真实耗尽或超额整批拒绝的退出率低于 20%，补丁通过转正常交付至少 90%。"
              "真实耗尽要求用满 40 次且因该限额退出。H0、A、B 沿用旧代码，未用满即报工具上限的退出单列，"
              "按旧语义计入整批超额。C 直接按整批拒绝代码统计。缩批后继续执行、为复验重排和正常用满额度均不计入预算退出。", ""]
    lines += m.table("组别|真实耗尽|整批超额|其中旧码未用满|预算退出率|缩批次数|超时|其他提前退出|最终补丁变化|空补丁", [
        [arm, x["exhausted"], x["rejected"], x["legacy_rejected"], rate(x["budget_exit"], x["started"]), x["resized"], x["timeout"],
         x["early"], x["changed"], x["empty_patch"]] for arm, x in g.items()])
    lines += m.table("组别|通过未交付|其中预算退出|其中超时|其中其他提前退出|无有效复现且未交付", [
        [arm, g[arm]["passed_undelivered"], *[sum(t["passed_undelivered"] and t[key] for t in rows)
                                           for key in ("budget_exit", "timeout", "early")],
         sum(not t["reproduced"] and not t["delivered"] for t in rows)]
        for arm in g for rows in [[t for t in report["rows"] if t["arm"] == arm]]])
    lines += [f'C 组 {c["triggered"]} 次出现专属调度信号或预留，其中有复验预留 {c["reserved"]} 次，'
              f'预留提示 {c["delivery_reserve"]} 次，重排 {c["delivery_replan"]} 次，'
              f'新阻碍 {c["delivery_blocked"]} 次，候选变化提示 {c["candidate_changed"]} 次。'
              "各项按试次去重，可重叠。未把通用停滞提示视作本组触发。其他提前退出包括未正常结束且不属于预算退出或超时的试次。", "",
              "## 未交付拆分", "", "以下按官方评分互斥拆分，和停止原因是两个维度。", ""]
    failures = ("通过未交付", "目标未过", "回归未过", "目标与回归均失", "其他独立失败", "基础设施无效", "其他不可评分")
    lines += m.table("组别|" + "|".join(failures), [
        [arm, *[x["outcomes"][name] for name in failures]] for arm, x in g.items()])
    lines += ["[逐次明细](report.csv) · [未交付清单](failures.csv) · [配对统计](pairs.csv)", "",
              f'协议摘要 `{report["protocol"]}`　公告摘要 `{report["publication"]}`', ""]
    return "\n".join(lines)


def export(path, text):
    """以同目录临时文件原子替换固定 path 的 UTF-8 文本 text，无返回值；拒绝重定向路径。"""
    r.require(path.resolve() == path, "输出目录越界")
    path.parent.mkdir(parents=True, exist_ok=True)
    file = NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with file:
            file.write(text.encode("utf-8"))
        os.replace(file.name, path)
    finally:
        Path(file.name).unlink(missing_ok=True)


def write_report():
    """验证全部输入再生成报告，最后发布与公告摘要绑定的网页摘要，返回输出目录。"""
    report = analyse()
    output = r.ROOT / "output" / r.STUDY
    fields = dict.fromkeys(k for t in report["rows"] for k in t)
    failed = [fields | t for t in report["rows"] if not t["delivered"]]
    csv = m.csv_rows(report["rows"])
    files = {"report.md": markdown(report), "report.csv": csv, "pairs.csv": m.csv_rows(pair_rows(report)),
             "failures.csv": m.csv_rows(failed) if failed else csv.splitlines(keepends=True)[0]}
    screen = ui.Effects.model_validate(mechanisms(report), strict=True).model_dump()
    r.require(r.sha(payload(r.HERE / "published.json")) == report["publication"], "公告已变化")
    for filename, content in files.items():
        export(output / filename, content)
    # Windows 工作台可能正读旧文件。沿用宿主原子替换与短暂占用重试，最后才切换网页摘要。
    target = r.HERE / "mechanisms.json"
    r.require(target.resolve() == target, "工作台发布路径越界")
    r.store(target, screen, replace=True)
    return output


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    try:
        print(write_report())
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        raise SystemExit("未导出，请核验统一解封、签发协议、原始回执和输出目录。") from None
