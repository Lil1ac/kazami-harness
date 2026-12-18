"""独立分析 C 复验或 B+C 组合实验。只读所选阶段统一解封的签发件与试次，不调用模型或评分器。"""

import argparse
from importlib.util import module_from_spec, spec_from_file_location
import json
import math
from pathlib import Path
import random
from statistics import median
import sys


def modules():
    """返回本轮注册器、共享统计及单项记录投影。隔离同名模块，只重绑私有副本的证据目录。"""
    here = Path(__file__).resolve().parent
    path = sys.path[:]
    saved = {name: sys.modules.pop(name, None) for name in ("registry", "materials")}
    try:
        sys.path.insert(0, str(here))
        import registry

        shared = registry.shared("analysis_report")
        spec = spec_from_file_location("_bc_projection", here.parent / "abc-v1/analysis.py")
        prior = module_from_spec(spec)
        spec.loader.exec_module(prior)
        prior.r, prior.m = registry, shared
        return registry, shared, prior
    finally:
        sys.path[:] = path
        for name, module in saved.items():
            sys.modules.pop(name, None)
            if module is not None:
                sys.modules[name] = module


r, m, prior = modules()  # 旧分析只提供纯函数与脱敏投影，不调用其公告、分组决策、发布或 UI 入口。
PAIRS = {
    "formal": (("C", "H0"),),
    "combo": (("BC", "C"), ("BC", "B"), ("BC", "H0"), ("C", "H0"), ("B", "H0")),
}  # 每阶段第一项是唯一主要对照，方向始终为前者减后者。
QUALITY = {"delivered": "正常交付", "resolved": "补丁通过"}  # 共同质量指标，比例差按百分点。
COST = {"input_tokens": "输入 token", "uncached": "未缓存输入 token", "tokens": "总 token",
        "seconds": "执行秒数", "rereads": "重复读次数", "archive_success": "归档回读次数"}  # 交互按原单位。
REPLAYED = {"django__django-11820", "pytest-dev__pytest-10051"}  # 既往回放与复验重叠，仅作附加敏感性分析。
FAILURES = ("通过未交付", "目标未过", "回归未过", "目标与回归均失", "其他独立失败",
            "基础设施无效", "其他不可评分")  # 互斥质量结局，与退出原因分开。
STOPS = {
    "final_answer": "最终答复", "completed": "正常结束", "max_tool_calls": "工具上限",
    "batch_rejected": "超额整批拒绝", "max_model_turns": "模型轮次上限", "run_timeout": "总时限",
    "model_timeout": "模型超时", "model_turn_timeout": "模型轮次超时", "command_timeout": "命令超时",
    "context_reserve": "上下文余量", "context_summary_invalid": "摘要无效", "max_model_input_tokens": "输入词元上限",
    "max_model_input_bytes": "输入字节上限", "entry_unverified": "入口未复验", "candidate_changed": "候选已变更",
    "no_progress": "无进展", "host_interrupted": "宿主中断", "internal_error": "内部错误",
    "handoff_tools_disabled": "交接后工具禁用", "model_error": "模型错误", "request_timeout": "请求超时",
}  # 其他停止代码不透传自由文本。


def released(phase):
    """核对 phase 的公告、验真、签发与日程，返回公告摘要、对象及有序槽位。全数通过之前不读试次。"""
    r.select_phase(phase)
    public, private = r.HERE / phase, r.HOME / phase
    raw = prior.payload(public / "published.json")
    data = m.study.Publication.model_validate_json(raw, strict=True)
    count, arms = r.CAPS[phase], r.ARMS[phase]
    r.require(data.unsealed and data.state == "complete" and data.active is None and len(data.batches) == 1
              and data.max_trials == data.started == data.batches[0].started == data.batches[0].finished == count
              and len(data.trials) == len({t.report for t in data.trials}) == count
              and count <= data.calls == sum(t.calls for t in data.trials) <= count * 60,
              "本阶段尚未完整解封或试次计数异常")
    stamp = r.sha(raw)
    proof = json.loads(prior.payload(private / "verified.json"))
    r.require(proof == dict(publication=stamp, count=count, calls=data.calls), "公告与验真不匹配")
    protocol = prior.payload(public / "protocol.json")
    plan = json.loads(protocol)
    seal_bytes = prior.payload(public / "seal.json")
    seal = json.loads(seal_bytes)
    registration = json.loads(prior.payload(r.HOME / "registration.json"))
    schedule = prior.payload(private / "schedule.json")
    spec = json.loads(schedule)
    # 只取联合登记中本阶段的签发摘要与对应快照，绝不遍历当前阶段外的任何日程或试次。
    r.require(registration["seals"][phase] == r.sha(seal_bytes)
              and data.protocol == r.sha(protocol) == r.sha(prior.payload(r.PLAN)) == seal["protocol"] == spec["protocol"]
              and seal["batch"] == r.sha(schedule) and seal["drivers"] == spec["driver"]
              and data.archives == seal["archives"] == spec["digests"] == {a: registration["archives"][a] for a in arms}
              and len(set(data.archives.values())) == len(arms) and data.archives["H0"] == plan["base"] == r.BASE
              and plan["hypotheses"] == r.sha(prior.payload(r.HERE / "preregistration.md")),
              "协议、归档或判据漂移")
    r.require(plan["study"] == r.STUDY and plan["phase"] == phase and plan["seed"] == r.SEED
              and plan["arms"] == arms and plan["phases"] == {phase: count}
              and plan["max_trials"] == count and data.max_calls == plan["max_calls"] == count * 60
              and plan["limits"] == r.LIMITS and plan["jobs"] == spec["jobs"] == 2
              and plan["previous"] == r.SEAL and plan["model"] == data.requested == r.MODEL
              and plan["endpoint"] == r.ENDPOINT and plan["context_policy"] == "hybrid_budgeted"
              and plan["context_limit_bytes"] == 262144 and plan["generation_defaults"] == "provider",
              "登记身份、参数或预算错误")
    detail, slots = r.design(phase, arms, plan["cases"])
    r.require(data.batches[0].model_dump(exclude={"started", "finished"}) == detail == spec["details"]
              and spec["slots"] == slots and spec["sources"] == {a: a for a in arms}
              and (phase != "formal" or "django__django-14140" not in plan["cases"][phase]), "未按冻结日程执行")
    for t, slot in zip(data.trials, slots, strict=True):
        r.require((t.batch, t.case, t.arm, t.repeat) == (phase, slot["case"], slot["arm"], 1)
                  and t.calls <= 60 and t.tools <= 40 and t.verified is not None
                  and (not (t.verified or t.resolved) or t.patch)
                  and (not t.delivered or t.resolved) and (not t.resolved or t.valid)
                  and sum(t.responses.values()) <= t.calls and (t.cached is None) == (t.uncached is None)
                  and (t.cached or 0) + (t.uncached or 0) <= t.tokens, "试次分组、质量或用量异常")
    return stamp, data, slots


def project(slot, trial, source):
    """沿用单项投影核对 slot、公告 trial 与源码摘要 source，返回当前试次的脱敏数值和枚举。"""
    row = prior.project(slot, trial, source)
    # 比较和交互都按实际工具成功回读计数，独立核验宿主已填报的总数。
    r.require(row["returns"] in (None, row["archive_success"]), "归档回读次数不符")
    row["returns"] = row["archive_success"]
    arm = trial.arm
    row.update(b_triggered=row["triggered"] if arm == "B" else None,
               c_triggered=row["triggered"] if arm == "C" else None)
    if arm == "BC":
        # 同一条事件流分别交给原 B 和 C 统计。只把 C 需要的进度数值暂存在内存，不复制对话和工具输出。
        progress = []

        def log():
            """逐条返回本试次的事件，并投影 C 的进度信号；没有外部参数或文件写入。"""
            path = r.TRIALS / slot["run"] / "r" / slot["run"] / "events.jsonl"
            for event in prior.events(path, slot["run"]):
                if event["type"] == "agent_progress":
                    p = event["payload"]
                    progress.append(dict(seq=event["seq"], type=event["type"], payload={
                        "reason": p.get("reason"), "reserved_tool_calls": p.get("reserved_tool_calls")}))
                yield event

        b, c = prior.evidence(log(), "B", {}), prior.evidence(progress, "C", {})
        for key in ("offloaded", "offloaded_items", "saved_bytes", "source_requests", "issued",
                    *("bytes_" + k for k in prior.SOURCES)):
            row[key] = b[key]
        for key in ("reserved", *prior.SIGNALS):
            row[key] = c[key]
        row.update(b_triggered=b["triggered"], c_triggered=c["triggered"],
                   triggered=b["triggered"] or c["triggered"], both=b["triggered"] and c["triggered"])
        # BC 与 C 共用新调度，整批退回重选不能视为超额退出。
        row.update(legacy_rejected=False, rejected=trial.stop == "batch_rejected")
    return row


def group(arm, rows):
    """对本阶段 rows 中的 arm 汇总分母、预算、实际归档和交付调度，按试次去重返回统计。"""
    selected = [t for t in rows if t["arm"] == arm]
    g = prior.grouped(arm, selected)
    if arm in {"B", "BC"}:
        for key in ("b_triggered", "offloaded_items", "saved_bytes", "source_requests", "issued"):
            g[key] = sum(t[key] for t in selected)
        g["sources"] = {k: sum(t["bytes_" + k] or 0 for t in selected) for k in prior.SOURCES}
    if arm in {"C", "BC"}:
        for key in ("c_triggered", "reserved", *prior.SIGNALS):
            g[key] = sum(bool(t[key]) for t in selected)
    if arm == "BC":
        g["both"] = sum(t["both"] for t in selected)
    return g


def compare(phase, rows, arm, control):
    """按 phase 内的同题 rows 计算 arm 相对 control 的质量、成本、仓库和响应同名敏感性。"""
    pair = m.compare(phase, rows, arm, control)
    lookup = {(t["arm"], m.slot_id(t)): t for t in rows}
    pair["complete_quality"] = m.outcomes([
        (lookup[arm, key], lookup[control, key]) for key in pair["comparable"]["slots"]])
    same = [(lookup[arm, key], lookup[control, key]) for key in pair["same_model"]["slots"]]
    pair["same_costs"] = m.paired_costs(same)
    for key in ("metered", "comparable", "same_costs"):
        cost = pair[key]
        cost["effects"] = prior.cost_effect(cost)
        cost["budget"] = [sum(lookup[a, k]["budget_exit"] for k in cost["slots"]) for a in (arm, control)]
    patch = pair["quality"]["resolved"]
    interval = patch["bootstrap"]["interval_pp"]
    if interval and interval[0] <= 0 <= interval[1]:
        pair["cautions"].append("补丁通过差区间含零")
    if len(patch["wins"]) + len(patch["losses"]) == 1:
        pair["cautions"].append("补丁结果仅一道题有差异")
    return pair


def estimate(values):
    """对题号到单题交互值的映射 values 按题等权抽样，返回均差和双侧 95% 区间；空集不估计。"""
    effects = [values[case] for case in sorted(values)]
    count = len(effects)
    if not count:
        return dict(n=0, mean=None, low=None, high=None, cases={})
    rng = random.Random(r.SEED)
    samples = sorted(sum(rng.choices(effects, k=count)) / count for _ in range(m.DRAWS))
    return dict(n=count, mean=sum(effects) / count, low=samples[math.ceil(.025 * m.DRAWS) - 1],
                high=samples[math.ceil(.975 * m.DRAWS) - 1], cases=values)


def interaction(rows):
    """对组合组 rows 的每题先算 BC−C−B+H0，再在共同有效的题上求均值，返回主集、同名和去 Django 结果。"""
    sets = {"主集": {}, "同名": {}, "去 Django": {}}
    for case in sorted({t["case"] for t in rows}):
        arms = {t["arm"]: t for t in rows if t["case"] == case}
        r.require(set(arms) == {"H0", "B", "C", "BC"}, "交互缺少对照")
        if not all(t["valid"] for t in arms.values()):
            continue
        complete = all(t["complete"] for t in arms.values())
        values = {}
        for key in (*QUALITY, *COST):
            if key in COST and (not complete or any(t[key] is None for t in arms.values())):
                continue
            scale = 100 if key in QUALITY else 1
            values[key] = scale * ((arms["BC"][key] - arms["C"][key]) - (arms["B"][key] - arms["H0"][key]))
        sets["主集"][case] = values
        models = {t["model_sha256"] for t in arms.values()}
        if complete and len(models) == 1 and None not in models:
            sets["同名"][case] = values
        if m.repository(case).lower().split("__")[-1] != "django":
            sets["去 Django"][case] = values
    return {name: {key: estimate({case: values[key] for case, values in selected.items() if key in values})
                   for key in (*QUALITY, *COST)} for name, selected in sets.items()}


def summarize(phase, rows):
    """用单一阶段 phase 的脱敏 rows 计算汇总，附加子集只用于敏感性分析，不替换主表。"""
    r.require(len(rows) == r.CAPS[phase] and all(t["batch"] == phase and t["repeat"] == 1 for t in rows),
              "阶段不一致或试次不完整")
    keys = {t["case"] for t in rows}
    r.require(len(keys) == 12 and {(t["case"], t["arm"]) for t in rows} ==
              {(k, a) for k in keys for a in r.ARMS[phase]}, "题号或组别不完整")
    report = dict(phase=phase, rows=rows, groups={arm: group(arm, rows) for arm in r.ARMS[phase]},
                  pairs=[compare(phase, rows, *arms) for arms in PAIRS[phase]])
    if phase == "formal":
        report["excluded"] = sorted(keys & REPLAYED)
        report["sensitivity"] = compare(phase, [t for t in rows if t["case"] not in REPLAYED], "C", "H0")
    else:
        report["interaction"] = interaction(rows)
    return report


def analyse(phase):
    """只分析已核验的 phase，返回带公告与协议摘要的本阶段统计。读取投影后再次检查公告未切换。"""
    stamp, data, slots = released(phase)
    rows = [project(slot, t, data.archives[t.arm]) for slot, t in zip(slots, data.trials, strict=True)]
    r.require(stamp == r.sha(prior.payload(r.HERE / phase / "published.json")), "公告已更改")
    return dict(summarize(phase, rows), publication=stamp, protocol=data.protocol)


def trial_csv(rows):
    """将同一阶段 rows 的白名单字段投影成中文 CSV，空集合也保留表头，布尔项显示是或否。"""
    fields = {
        "case": "题号", "repo": "仓库", "arm": "组别", "run": "试次编号", "outcome": "质量结局", "stop": "结束原因",
        "valid": "可评分", "resolved": "补丁通过", "delivered": "正常交付", "verified": "入口复验通过",
        "verified_failed": "入口通过但官方未过", "passed_undelivered": "通过未交付",
        "target_failed": "目标失败数", "regression_failed": "回归失败数", "changed": "补丁已变化",
        "empty_patch": "空补丁", "explicit_attempted": "尝试显式登记", "first_valid": "首次显式登记有效",
        "reproduced": "曾有效复现", "valid_reproductions": "有效登记次数", "invalid_reproductions": "无效登记次数",
        "first_reproduction_seq": "首次有效登记事件号", "entry_attempts": "交付复验调用", "compared": "公开对照调用",
        "complete": "计量完整", "tokens_lower_bound": "总量仅下限", "calls": "生成请求", "reconnects": "额外重连",
        "tools": "工具次数", "input_tokens": "输入 token", "output_tokens": "输出 token", "cached": "缓存命中输入",
        "uncached": "未缓存输入", "tokens": "总 token", "peak": "输入峰值", "seconds": "执行秒数",
        "model_seconds": "模型秒数", "tool_seconds": "工具秒数", "preparation_seconds": "准备秒数",
        "grading_seconds": "评分秒数", "queue_seconds": "排队秒数", "image_seconds": "镜像准备秒数",
        "rereads": "重复读次数", "read_bytes": "读取字节", "duplicate_bytes": "重复字节",
        "archive_attempts": "归档回读尝试", "archive_success": "成功回读", "b_triggered": "B 实际触发",
        "offloaded_items": "归档项数", "saved_bytes": "归档当轮节省字节", "source_requests": "已分类请求数",
        "issued": "请求意图数", "c_triggered": "C 实际触发", "both": "B 和 C 同次触发",
        "reserved": "曾预留", "delivery_reserve": "预留提示次数", "delivery_replan": "重排次数",
        "delivery_blocked": "新阻碍提示次数", "candidate_changed": "候选变化提示次数",
        "resized": "缩批次数", "stalled": "停滞提示次数", "budget_exit": "预算退出",
        "exhausted": "工具耗尽退出", "rejected": "超额整批退出", "legacy_rejected": "旧码未用满退出",
        "timeout": "超时", "early": "其他提前退出", "patch": "补丁摘要", "receipt_sha256": "回执摘要",
    }
    labels = ("系统", "用户", "助手", "文件", "搜索", "命令", "回读", "其他工具", "定义", "外层结构")
    fields.update({"bytes_" + k: label + "输入字节" for k, label in zip(prior.SOURCES, labels, strict=True)})
    output = []
    for row in rows:
        item = {}
        for key, label in fields.items():
            value = row.get(key)
            if key == "stop":
                value = STOPS.get(value, "其他")
            item[label] = ("是" if value else "否") if type(value) is bool else value
        output.append(item)
    if output:
        return m.csv_rows(output)
    return m.csv_rows([dict.fromkeys(fields.values())]).splitlines(keepends=True)[0]


def pair_csv(report):
    """从 report 生成中文配对表及组合交互。配对成本均限质量有效、计量完整的同题交集。"""
    output = []
    comparisons = [("主要" if i == 0 else "次要", p) for i, p in enumerate(report["pairs"])]
    if "sensitivity" in report:
        comparisons.append(("排除既往回放", report["sensitivity"]))
    for kind, pair in comparisons:
        cost, same = pair["comparable"], pair["same_model"]
        effect = cost["effects"]
        for key, label in QUALITY.items():
            score = pair["quality"][key]
            lo, hi = score["bootstrap"]["interval_pp"] or (None, None)
            output.append({
                "用途": kind, "方向": f'{pair["candidate"]}−{pair["reference"]}', "指标": label, "单位": "百分点",
                "有效题数": pair["quality"]["n"], "候选成功": score["current"], "对照成功": score["reference"],
                "胜": len(score["wins"]), "负": len(score["losses"]), "平": score["ties"],
                "胜题": "、".join(score["wins"]), "负题": "、".join(score["losses"]),
                "差值": score["delta_pp"], "区间下界": lo, "区间上界": hi, "抽样次数": m.DRAWS, "种子": r.SEED,
                "可比配对差值": pair["complete_quality"][key]["delta_pp"],
                "同名题数": same["n"], "同名差值": same[key]["delta_pp"], "去 Django 题数": pair["without_django"]["n"],
                "去 Django 差值": pair["without_django"][key]["delta_pp"], "仓库宏平均差值": pair["macro"][key]["delta_pp"],
                "仅要求完整计量题数": len(pair["metered"]["slots"]), "质量和计量可比题数": len(cost["slots"]),
                "可判题号": "、".join(pair["quality"]["slots"]), "可比题号": "、".join(cost["slots"]),
                "同名题号": "、".join(same["slots"]),
                "输入变化百分比": prior.pct(effect["input"]), "未缓存输入变化百分比": prior.pct(effect["uncached"]),
                "总 token 变化百分比": prior.pct(cost["token_change"]), "中位秒数变化百分比": prior.pct(effect["seconds"]),
                "重复读次数差": effect["rereads"], "归档回读差": effect["returns"],
                "候选预算退出": cost["budget"][0], "对照预算退出": cost["budget"][1],
            })
    if "interaction" in report:
        views = report["interaction"]
        for key, label in (QUALITY | COST).items():
            main = views["主集"][key]
            alternate, other = views["同名"][key], views["去 Django"][key]
            output.append({
                "用途": "交互", "方向": "BC−C−B+H0", "指标": label, "单位": "百分点" if key in QUALITY else label,
                "有效题数": main["n"], "差值": main["mean"], "区间下界": main["low"], "区间上界": main["high"],
                "抽样次数": m.DRAWS, "种子": r.SEED, "同名题数": alternate["n"], "同名差值": alternate["mean"],
                "去 Django 题数": other["n"], "去 Django 差值": other["mean"],
                "逐题交互": "、".join(f"{case}={value:g}" for case, value in main["cases"].items()),
            })
    return m.csv_rows(output)


def screen(report):
    """按 report 的第一组对照核对预登记目标，返回主分母净增、单项目标和证据限制，不自动更换版本。"""
    pair = report["pairs"][0]
    current, control = (report["groups"][pair[side]] for side in ("candidate", "reference"))
    delivered, resolved = (current[k] - control[k] for k in QUALITY)
    notes = list(pair["cautions"])
    for key, label in (("valid", "可评分数"), ("complete", "计量完整数"), ("verified", "入口复验通过数"),
                       ("reproduced", "曾有效复现数")):
        if current[key] < control[key]:
            notes.append(label + "减少")
    if current["timeout"] + current["early"] > control["timeout"] + control["early"]:
        notes.append("超时与其他提前退出合计增加")
    if current["unchecked_delivery"]:
        notes.append("有交付未通过入口复验，需核查")
    if not current["c_triggered"]:
        notes.append("未见 C 干预或预留")
    if report["phase"] == "formal":
        # 与上批 C 的门槛一致，零份通过时转化率无定义。
        goal = prior.decision(current, control, pair)["met"]
        qualifies = delivered > 0 and resolved >= 0 and goal is True
    else:
        cost = pair["comparable"]
        a, b = cost["current"]["total"], cost["reference"]["total"]
        effects = cost["effects"]
        if None in (effects["input"], effects["seconds"], effects["rereads"], a["uncached"], b["uncached"]):
            goal = None
        else:
            fast = effects["seconds"] <= -.10 or math.isclose(effects["seconds"], -.10, rel_tol=1e-12)
            goal = (a["input_tokens"] * 100 <= b["input_tokens"] * 85 and fast and a["uncached"] <= b["uncached"]
                    and effects["rereads"] <= 0 and current["budget_exit"] <= control["budget_exit"])
        qualifies = delivered >= 0 and resolved >= 0 and (delivered > 0 or goal is True)
        if not current["b_triggered"]:
            notes.append("未见 BC 中的 B 归档用于请求")
        if not current["both"]:
            notes.append("未见同次触发 B 和 C")
    return dict(delivered=delivered, resolved=resolved, goal=goal, qualifies=qualifies, notes=notes)


def quality_tables(report, comparisons):
    """按 report 及有序对照 comparisons 生成质量、同名与分仓库表，所有差值均为百分点。"""
    scores, shifts, sensitivity, repos = [], [], [], []
    for title, pair in comparisons:
        quality = pair["quality"]
        for key, label in QUALITY.items():
            score = quality[key]
            interval = score["bootstrap"]["interval_pp"]
            scores.append([title, label, prior.rate(quality["n"], len(pair["all_started"]["slots"])),
                           f'{score["current"]} / {score["reference"]}',
                           f'{len(score["wins"])} / {len(score["losses"])} / {score["ties"]}', score["delta_pp"],
                           " 至 ".join(map(m.display, interval)) if interval else None])
            sensitivity.append([title, label, pair["complete_quality"]["n"], pair["complete_quality"][key]["delta_pp"],
                                pair["same_model"]["n"], pair["same_model"][key]["delta_pp"],
                                pair["without_django"]["n"], pair["without_django"][key]["delta_pp"],
                                pair["macro"][key]["delta_pp"]])
            shifts.append([title, label, *["、".join(k.split("#")[0] for k in score[s]) or "无" for s in ("wins", "losses")]])
        for repo in sorted(report["groups"][pair["candidate"]]["by_repo"]):
            group_result = pair["by_repo"].get(repo)
            if group_result:
                repos.append([title, repo, group_result["n"],
                              *[item[k] for metric in QUALITY for item in [group_result[metric]]
                                for k in ("current", "reference", "delta_pp")]])
            elif pair is not report.get("sensitivity"):
                repos.append([title, repo, 0, *([None] * 6)])
    lines = ["## 同题配对", "",
             f"双方均可评分才纳入质量对照。差值为前组减后组，单位为百分点。按题等权重采样 {m.DRAWS:,} 次，"
             f"种子 {r.SEED}，给出双侧 95% 区间。仓库宏平均对有可判配对的仓库等权。"
             "可比子集还要求双方用量完整。同名子集进一步要求两侧每次生成均返回同一模型名，无法凭名称确认供应商版本。", ""]
    lines += m.table("对照|指标|可判配对覆盖|成功（前 / 后）|胜 / 负 / 平|差值|95% 区间", scores)
    lines += m.table("对照|指标|仅前组成功|仅后组成功", shifts)
    lines += m.table("对照|指标|可比题数|可比差|同名题数|同名差|去 Django 题数|去 Django 差|仓库宏平均差", sensitivity)
    lines += ["### 分仓库", ""]
    lines += m.table("对照|仓库|配对数|前组交付|后组交付|交付差|前组通过|后组通过|通过差", repos)
    return lines


def interaction_table(views):
    """将四组同题交互 views 输出为按原单位表示的表格，包含响应同名与去 Django 两个子集。"""
    lines = ["## 同题四组交互", "",
             "每题先算（BC−C）−（B−H0），再对题取平均。质量只要求四组均可评分，按百分点表示。"
             "成本还要求四组均有完整用量和对应观测，按每题原单位求差，时间也用均值。"
             "正值表示加入 B 后该指标在有 C 时的增量更大。成本增加通常不利。"
             "区间沿用配对表的抽样方式，逐题值见配对统计。", ""]
    lines += m.table("指标|题数|平均交互|95% 下界|95% 上界|同名题数|同名均值|去 Django 题数|去 Django 均值", [
        [label, main["n"], main["mean"], main["low"], main["high"], same["n"], same["mean"], other["n"], other["mean"]]
        for key, label in (QUALITY | COST).items()
        for main, same, other in [(views["主集"][key], views["同名"][key], views["去 Django"][key])]])
    return lines


def cost_tables(report, comparisons):
    """从 report 与有序对照 comparisons 分列全量、成本配对、同名限制及主对照的交付分层，返回表格行。"""
    groups = report["groups"]
    lines = ["## 用量与时间", "",
             "全量消耗含未交付和不可评分项。≥ 为已知下限，— 表示缺测或不适用。每交付分摊用全组总量除以正常交付数。"
             "耗时比较只含执行阶段，另列镜像准备、排队及评分。未提供计费明细，不推算金额。", ""]
    lines += m.costs_table([(arm, g["costs"]) for arm, g in groups.items()])
    timing = []
    for arm, g in groups.items():
        rows = [t for t in report["rows"] if t["arm"] == arm]
        total = g["costs"]["total"]
        measures = []
        for key in ("queue_seconds", "image_seconds"):
            times = [t[key] for t in rows if t[key] is not None]
            measures.extend((len(times), median(times) if times else None))
        timing.append([arm, *measures, total["preparation_seconds"], total["model_seconds"], total["tool_seconds"],
                       total["grading_seconds"]])
    lines += m.table("组别|有排队记录|排队中位秒|有镜像记录|镜像准备中位秒|任务准备总秒|模型总秒|工具总秒|评分总秒", timing)
    lines += ["镜像准备按试次列出共享等待，组间不可相加。排队从镜像就绪算至派发。"
              "下表先列仅要求两侧计量完整的集合，再列双方也可评分的可比集合，最后列可比中的同名子集。"
              "输入、未缓存输入和总 token 比较各侧总量，执行秒数比较各侧中位数。重复读和成功回读按次数相减。", ""]
    costs = []
    for title, pair in comparisons:
        for key, label in (("metered", "完整计量"), ("comparable", "可比"), ("same_costs", "同名")):
            cost = pair[key]
            effect = cost["effects"]
            costs.append([title, label, len(cost["slots"]), m.display(effect["input"], True),
                          m.display(effect["uncached"], True), m.display(cost["token_change"], True),
                          m.display(effect["seconds"], True), effect["rereads"], effect["returns"],
                          " / ".join(map(str, cost["budget"])) if cost["slots"] else None])
    lines += m.table("对照|集合|题数|输入变化|未缓存变化|总 token 变化|中位秒数变化|重复读差|成功回读差|预算退出（前 / 后）", costs)
    main = report["pairs"][0]
    lines += ["### 主对照的可比成本", "",
              "按交付结果分层仅作描述，不能把各层差异解释为机制的因果效应。", ""]
    lines += m.table("交付分层|组别|题数|输入 token|未缓存输入|总 token|中位秒|重复读|成功回读", [
        [label, arm, len(cost["slots"]), side["total"]["input_tokens"], side["total"]["uncached"],
         side["total"]["tokens"], side["median_seconds"], side["total"]["rereads"], side["total"]["returns"]]
        for label, cost in [("全部可比", main["comparable"]), *main["strata"].items()]
        for arm, side in ((main["candidate"], cost["current"]), (main["reference"], cost["reference"]))])
    return lines


def mechanism_tables(report):
    """列出 report 中已执行的复现、归档及调度信号，区分试次计数、事件次数和互斥未交付类别。"""
    groups = report["groups"]
    lines = ["## 复现、调度和未交付", "",
             "首登按第一次实际执行的显式登记是否复现缺陷统计。曾有效复现另含交付时自动登记。"
             "复验后官方失败率只在最终补丁通过入口复验且可评分的试次中计算。", ""]
    lines += m.table("组别|首登有效 / 启动|首登有效 / 尝试|曾有效复现|无有效复现|复验后官方失败|交付复验调用|公开对照调用", [
        [arm, prior.rate(g["first_valid"], g["started"]), prior.rate(g["first_valid"], g["explicit_attempted"]),
         prior.rate(g["reproduced"], g["started"]), g["started"] - g["reproduced"],
         prior.rate(g["verified_failed"], g["verified_valid"]), g["entry_attempts"], g["compared"]]
        for arm, g in groups.items()])
    lines += ["预算退出指工具耗尽或超额整批退出。H0、B 的旧上限码在未用满 40 次时计入整批超额，"
              "C、BC 按独立的整批拒绝原因计数。缩批重选与用满后正常交付均不算预算退出。", ""]
    lines += m.table("组别|预算退出|真实耗尽|整批超额|其中旧码未用满|缩批次数|超时|其他提前退出|最终补丁变化|空补丁", [
        [arm, prior.rate(g["budget_exit"], g["started"]), g["exhausted"], g["rejected"], g["legacy_rejected"],
         g["resized"], g["timeout"], g["early"], g["changed"], g["empty_patch"]] for arm, g in groups.items()])
    lines += ["以下调度信号均按试次去重，可重叠。出现专属信号或实际预留才算 C 触发，通用停滞提示单独记录。", ""]
    lines += m.table("组别|C 触发|实际预留|预留提示|重排|新阻碍提示|候选变化提示|通用停滞次数", [
        [arm, g["c_triggered"], g["reserved"], *[g[k] for k in prior.SIGNALS], g["stalled"]]
        for arm, g in groups.items() if "c_triggered" in g])
    if report["phase"] == "combo":
        lines += ["只有归档早期只读内容并于同轮发起请求才算 B 触发。减少字节为当轮投影差，不能换算为计费节省。"
                  "重复读指同版本同范围的文件再读，归档回读只统计实际启动的回读工具。", ""]
        lines += m.table("组别|B 触发|同次触发 B 和 C|归档项数|减少字节|已分类请求 / 意图|重复读|回读尝试|回读成功|回读未成功", [
            [arm, g.get("b_triggered"), g.get("both"), g.get("offloaded_items"), g.get("saved_bytes"),
             prior.rate(g["source_requests"], g["issued"]) if "issued" in g else None, g["costs"]["total"]["rereads"],
             g["archive_attempts"], g["archive_success"], g["archive_attempts"] - g["archive_success"]]
            for arm, g in groups.items()])
        lines += m.table("已分类输入字节|系统|用户|助手|文件|搜索|命令|回读|其他工具|定义|外层结构", [
            [arm, *[g["sources"][k] if g["source_requests"] else None for k in prior.SOURCES]]
            for arm, g in groups.items() if "sources" in g])
    lines += ["### 未交付拆分", "", "按官方评分互斥归类。通过未交付保留原始退出原因。", ""]
    lines += m.table("组别|" + "|".join(FAILURES), [
        [arm, *[g["outcomes"][k] for k in FAILURES]] for arm, g in groups.items()])
    lines += m.table("组别|通过未交付题号|其中预算退出|其中超时|其中其他提前退出|无有效复现且未交付", [
        [arm, "、".join(t["case"] for t in selected if t["passed_undelivered"]) or "无",
         *[sum(t["passed_undelivered"] and t[key] for t in selected) for key in ("budget_exit", "timeout", "early")],
         sum(not t["reproduced"] and not t["delivered"] for t in selected)]
        for arm in groups for selected in [[t for t in report["rows"] if t["arm"] == arm]]])
    return lines


def markdown(report):
    """用已核验的单阶段 report 生成中文 Markdown。主指标按全部启动，配对、成本、交互各列有效分母。"""
    formal = report["phase"] == "formal"
    title = "C 复验" if formal else "B 与 C 组合实验"
    intro = ("从历史基线抽取 12 题，H0、C 各一次。曾做过基线评测，另列剔除既往回放题的敏感性结果。"
             if formal else "在原开发集 12 题上重新运行 H0、B、C、BC，每题各组一次。主对照为 BC 减 C，另四个对照与四组交互作辅助分析。")
    lines = [f"# {title}", "", intro + f'共 {len(report["rows"])} 次。只作小样本初筛，两个阶段单独估计。', "",
             "## 首试结果", "",
             "正常交付要求原生正常结束且官方评分通过。补丁通过只看官方评分。两项均以全组启动数为分母。"
             "入口复验按最终送评补丁摘要核对。", ""]
    lines += m.table("组别|启动|可评分|完整用量|正常交付|补丁通过|入口复验通过|交付且复验通过|通过转交付", [
        [arm, g["started"], g["valid"], g["complete"], prior.rate(g["delivered"], g["started"]),
         prior.rate(g["resolved"], g["started"]), g["verified"], g["verified_delivery"],
         prior.rate(g["delivered"], g["resolved"])] for arm, g in report["groups"].items()])
    comparisons = [(f'{p["candidate"]}−{p["reference"]}', p) for p in report["pairs"]]
    result = screen(report)
    if formal:
        lines += ["复验要求正常交付净增、补丁通过不降，且 C 工具预算退出率低于 20%、通过转交付至少 90%。"
                  "后两项合计为调度目标。", ""]
        excluded = "、".join(report["excluded"]) or "无"
        lines += [f"既往回放与本组重叠的题为 {excluded}。附表的去回放对照仅排除这些题。", ""]
        comparisons.append(("C−H0 去回放", report["sensitivity"]))
    else:
        lines += ["效率目标要求 BC 相对 C 的可比配对总输入至少下降 15%、执行中位秒数至少下降 10%，"
                  "可比配对未缓存输入、重复读和全组预算退出均不增加。正常交付净增且补丁不降，"
                  "或两项均不降且效率达标，才满足进一步验收的数值条件。", ""]
    goal = "调度目标" if formal else "效率目标"
    lines += m.table(f"主对照|全组交付净增|全组补丁净增|{goal}|达到初筛数值门槛", [
        [comparisons[0][0], result["delivered"], result["resolved"],
         {True: "达到", False: "未达", None: "不可估计"}[result["goal"]], "是" if result["qualifies"] else "否"]])
    if result["notes"]:
        lines += ["主对照的证据限制包括" + "、".join(result["notes"]) + "。", ""]
    lines += ["可判配对不足九成、无实际触发、单题驱动或区间含零时，不认定稳定优势。"
              "数值达标仍需核查机制、提前退出与验证覆盖，不能据此自动替换执行器。", ""]
    lines += quality_tables(report, comparisons)
    if not formal:
        lines += interaction_table(report["interaction"])
    lines += cost_tables(report, comparisons)
    lines += mechanism_tables(report)
    lines += ["[逐次明细](report.csv) · [未交付清单](failures.csv) · [配对统计](pairs.csv)", "",
              f'协议摘要 {report["protocol"]}　公告摘要 {report["publication"]}', ""]
    return "\n".join(lines)


def write_report(phase):
    """核对 phase 后生成四份脱敏文件，逐文件原子替换，返回阶段目录。校验或计算失败时不写出报告。"""
    report = analyse(phase)
    output = r.ROOT / "output" / r.STUDY / phase
    files = {"report.md": markdown(report), "report.csv": trial_csv(report["rows"]),
             "pairs.csv": pair_csv(report), "failures.csv": trial_csv([t for t in report["rows"] if not t["delivered"]])}
    for name, text in files.items():
        prior.export(output / name, text)
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=r.PHASES, help="只读取此阶段的已核验结果")
    arguments = parser.parse_args()
    try:
        directory = write_report(arguments.phase)
        print("分析完成", directory.relative_to(r.ROOT).as_posix())
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
        raise SystemExit(f"阶段未解封、证据异常或报告写入失败（{type(exc).__name__}）") from None
