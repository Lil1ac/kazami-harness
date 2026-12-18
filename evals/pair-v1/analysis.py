"""阶段三 C 与 CP 的独立离线统计。只读已统一解封的登记与回执，不加载调度器或模型。"""

from collections import Counter, defaultdict
import csv
from decimal import Decimal
import hashlib
import io
import json
import math
from pathlib import Path
import random
import re
from statistics import median
from uuid import NAMESPACE_URL, UUID, uuid5


ROOT = Path(__file__).resolve().parents[2]  # 项目根目录，测试通过显式 root 传入独立临时目录。
STUDY = "pair-v1"  # 唯一允许读写的实验标识。
ARMS = ("C", "CP")  # 基准在前，报告中所有差值均为 CP 减 C。
ARCHIVES = {
    "C": "81d5d0df25ce1be4e1efb5cb121ead1825e088d5eda3a1609bd2755ea90598b7",
    "CP": "8791a56e27a8e99f5ded049867fb3bb5e1118d2402f3f4dc3868b2b4ffac87f6",
}  # 独立固定已验收的两份源码，不能仅凭签发文件之间自洽就接受新版本。
METRICS = {"resolved": "官方补丁通过", "delivered": "正常交付"}  # 两个主指标必须分别净增。
FAULTS = ("pydata__xarray-2905", "astropy__astropy-14365", "matplotlib__matplotlib-24870",
          "sympy__sympy-16597")  # 已知漏检，至少两道不同题交付次数增加。
CONTROLS = ("scikit-learn__scikit-learn-15100", "pylint-dev__pylint-6903", "django__django-16145",
            "sphinx-doc__sphinx-8721")  # 每道题分别检查两个主指标，禁止跨题抵消。
CASES = FAULTS + CONTROLS  # 仅用于校验题单与报告排序，不向模型提供。
SEED = 20261213  # 题级重采样固定随机种子。
DRAWS = 5000  # 每个质量差的题级有放回重复次数。
STOPS = {
    "final_answer", "completed", "max_tool_calls", "batch_rejected", "max_model_turns", "run_timeout",
    "model_timeout", "model_turn_timeout", "command_timeout", "context_reserve", "context_summary_invalid",
    "max_model_input_tokens", "max_model_input_bytes", "entry_unverified", "candidate_changed", "no_progress",
    "host_interrupted", "internal_error", "handoff_tools_disabled", "model_error", "request_timeout",
    "model_output_truncated", "cancelled", "waiting_input", "limit_exceeded", "failed", "timed_out",
}  # 仅输出已知退出码。其它自由文本用摘要区分，不写入 CSV 或 Markdown。


def require(ok, reason):
    """检查条件 ok；不成立时抛出只含固定中文 reason 的 ValueError，成功不返回数据。"""
    if not ok:
        raise ValueError(reason)


def payload(path, limit=8 << 20):
    """返回固定文件 path 的原始字节，拒绝路径跳转、缺失或超过 limit 字节的文件，默认 8 MiB。"""
    require(path.resolve() == path and path.is_file() and path.stat().st_size <= limit, "证据文件缺失、越界或过大")
    return path.read_bytes()


def sha(raw):
    """计算字节串 raw 的 SHA-256，返回小写十六进制摘要。"""
    return hashlib.sha256(raw).hexdigest()


def fingerprint(value):
    """返回 value 是否为 64 位小写十六进制摘要，拒绝将任意文本写入报告。"""
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def check_id(value):
    """验证 value 是可用于固定子目录的规范 UUID 字符串；无效时抛 ValueError。"""
    require(isinstance(value, str) and str(UUID(value)) == value, "试次或报告编号无效")


def count(value):
    """返回 value 是否为非负整数，排除布尔值和浮点数。"""
    return type(value) is int and value >= 0


def validate_trial(slot, trial):
    """对照日程 slot 检查公告 trial 的归属、计量和结果约束，异常抛 ValueError，无返回值。"""
    check_id(slot["run"])
    check_id(trial["report"])
    require(all(trial[key] == slot[key] for key in ("case", "arm", "batch", "repeat"))
            and trial["batch"] == "pair" and trial["case"] in CASES and trial["arm"] in ARMS
            and all(type(item["repeat"]) is int and item["repeat"] in (1, 2) for item in (slot, trial)),
            "试次与计划不一致")
    require(all(type(trial[k]) is bool for k in ("valid", "complete", "verified", "resolved", "delivered"))
            and (not trial["resolved"] or trial["valid"]) and (not trial["delivered"] or trial["resolved"])
            and (trial["patch"] is None or fingerprint(trial["patch"]))
            and (not (trial["verified"] or trial["resolved"]) or trial["patch"]), "试次质量标志或补丁异常")
    require(all(count(trial[k]) for k in ("tokens", "tools", "calls", "reconnects"))
            and 1 <= trial["calls"] <= 60 and trial["tools"] <= 40 and isinstance(trial["stop"], str)
            and type(trial["seconds"]) in (int, float) and math.isfinite(trial["seconds"]) and trial["seconds"] >= 0,
            "试次用量或时间不符合协议")
    responses = trial["responses"]
    require(isinstance(responses, dict) and all(name.strip() and count(n) and n for name, n in responses.items())
            and sum(responses.values()) <= trial["calls"], "响应型号计数异常")
    cached, uncached = trial["cached"], trial["uncached"]
    require(cached is None and uncached is None or trial["complete"] and count(cached) and count(uncached)
            and cached + uncached <= trial["tokens"], "缓存用量不一致")


def released(root=ROOT):
    """只查 root 下本实验的公开签发、公告、验真及日程，返回公告摘要、公告字典和有序槽位。

    root 默认是项目根。全部 32 个槽位通过检查前不访问任何试次文件，异常即拒绝分析。
    """
    public, private = root / "evals" / STUDY, root / ".runtime" / STUDY
    raw = payload(public / "published.json")
    stamp, data = sha(raw), json.loads(raw)
    require(data.get("unsealed") is True and data["state"] == "complete" and data.get("active") is None
            and data["max_trials"] == data["started"] == len(data["trials"]) == 32
            and len(data["batches"]) == 1 and data["batches"][0]["started"] == data["batches"][0]["finished"] == 32,
            "尚未统一解封或启动、终态数量不符")
    proof = json.loads(payload(private / "verified.json"))
    require(proof["publication"] == stamp and proof["count"] == 32 and proof["calls"] == data["calls"],
            "公告与验真记录不一致")
    protocol, schedule = payload(public / "protocol.json"), payload(private / "schedule.json")
    seal_raw = payload(public / "seal.json")
    plan, spec, seal = json.loads(protocol), json.loads(schedule), json.loads(seal_raw)
    archives = data["archives"]
    require(data["protocol"] == sha(protocol) == seal["protocol"] == spec["protocol"]
            and protocol == payload(private / "plan.json")
            and sha(seal_raw) == json.loads(payload(private / "registration.json"))["seal"]
            and plan["hypotheses"] == sha(payload(public / "preregistration.md"))
            and sha(schedule) == seal["batch"] and spec["digests"] == seal["archives"] == archives == ARCHIVES
            and seal["drivers"] == spec["driver"] and spec["sources"] == {a: a for a in ARMS},
            "协议、日程或冻结版本未正确绑定")
    require(plan["study"] == STUDY and plan["arms"] == list(ARMS) and plan["max_trials"] == 32
            and plan["max_calls"] == data["max_calls"] == 1920 and data["requested"] == plan["model"] == "ecnu-plus"
            and plan["phase"] == "pair" and plan["seed"] == SEED and plan["repeats"] == 2
            and plan["cases"] == {"pair": list(CASES)} and plan["failures"] == list(FAULTS)
            and plan["controls"] == list(CONTROLS) and plan["base"] == ARCHIVES["C"]
            and plan["limits"]["max_tool_calls"] == 40 and plan["limits"]["max_model_turns"] == 60,
            "本轮实验的版本、预算或模型登记异常")
    details = dict(id="pair", kind="development", arms=list(ARMS), planned=8, eligible=8, stable=0, repeats=2)
    require(spec["details"] == details and data["batches"] == [dict(details, started=32, finished=32)],
            "批次范围或终态不符")
    slots = spec["slots"]
    require(len(slots) == len({s["run"] for s in slots}) == len({t["report"] for t in data["trials"]}) == 32,
            "日程或报告编号重复")
    for slot, trial in zip(slots, data["trials"], strict=True):
        validate_trial(slot, trial)
    require(data["calls"] == sum(t["calls"] for t in data["trials"]), "公告请求总数不符")
    # 独立复算题序与 UUID，防止两份记录共同重排后被误认为已平衡。
    order = list(CASES)
    random.Random(SEED).shuffle(order)
    for i, slot in enumerate(slots):
        case, repeat = order[i // 4], i // 2 % 2 + 1
        arm = ARMS[(i // 4 + repeat - 1 + i % 2) % 2]
        run = str(uuid5(NAMESPACE_URL, f"{STUDY}/pair/{case}/{arm}/{repeat}"))
        require(slot == dict(batch="pair", case=case, repeat=repeat, arm=arm, run=run),
                "题序、试次编号或相邻配对不符合登记")
    return stamp, data, slots


def project(slot, trial, source, root=ROOT):
    """将已通过 released 的 slot、公告 trial、归档摘要 source 核对为脱敏行。

    root 默认为项目根。只对宿主报告核对字节摘要，不提取脚本、命令或评分正文。
    缺失用量保留 None，响应名只比较哈希。回执冲突抛 ValueError，禁止用公告补造。
    """
    validate_trial(slot, trial)
    folder = root / ".runtime" / STUDY / "trials" / slot["run"]
    raw = payload(folder / "result.json")
    result = json.loads(raw)
    stats, net = result["stats"], result["net"]
    require(result["run"] == slot["run"] and result["public"] == trial and stats["source"] == source
            and count(net["calls"]) and net["calls"] == trial["calls"]
            and net.get("reconnects", trial["reconnects"]) == trial["reconnects"], "回执身份、公告或请求数不符")
    report = folder / "r" / ".evaluations" / trial["report"] / "report.json"
    require(sha(payload(report, 32 << 20)) == stats["report_sha256"], "宿主报告摘要不符")
    require((not trial["valid"] or stats["grade"] == ("passed" if trial["resolved"] else "failed"))
            and trial["delivered"] == (trial["resolved"] and stats["status"] == "completed")
            and trial["verified"] == (stats["entry"] == "verified"), "官方评分、结束或入口状态与公告冲突")
    inp, out = (stats.get("input_tokens"), stats.get("output_tokens")) if trial["complete"] else (None, None)
    if trial["complete"]:
        require(count(inp) and count(out) and (trial["cached"] is None or trial["cached"] + trial["uncached"] == inp),
                "完整用量声明缺少输入输出或缓存不一致")
    names = trial["responses"]
    model = sha(next(iter(names)).encode()) if len(names) == 1 and sum(names.values()) == trial["calls"] else None
    stop = trial["stop"]
    # 用量缺失不等于执行异常。质量敏感性可保留请求均成功但缺量的配对，成本另取完整交集。
    clean = (trial["valid"] and not trial["reconnects"] and net.get("statuses") == [200] * trial["calls"]
             and not stop.endswith("timeout") and stop not in ("timed_out", "model_error", "gateway_error")
             and stats["status"] != "timed_out")
    row = {k: trial[k] for k in ("batch", "case", "arm", "repeat", "report", "valid", "verified", "resolved",
                                "delivered", "complete", "calls", "reconnects", "tools", "tokens", "seconds",
                                "cached", "uncached")}
    return dict(row, run=slot["run"], receipt_sha256=sha(raw), source_sha256=source, model_sha256=model,
                stop=stop if stop in STOPS else "其他-" + sha(stop.encode())[:10],
                used_all=trial["tools"] == 40, exhausted=stop == "max_tool_calls" and trial["tools"] == 40,
                budget_exit=stop in ("max_tool_calls", "batch_rejected"), clean=clean,
                input_tokens=inp, output_tokens=out, verified_failed=trial["valid"] and trial["verified"]
                and not trial["resolved"], passed_undelivered=trial["resolved"] and not trial["delivered"])


def load_rows(root=ROOT):
    """校验 root 下完整批次后返回公告摘要和日程顺序的 32 个脱敏行，默认读取项目根。"""
    stamp, data, slots = released(root)
    rows = [project(slot, trial, data["archives"][slot["arm"]], root)
            for slot, trial in zip(slots, data["trials"], strict=True)]
    return stamp, rows


def aggregate(rows):
    """汇总同组 rows 的全部启动和消耗，返回分子与完整总量；空集或缺任一用量时相应总量未知。"""
    keys = ("valid", "verified", "verified_failed", "passed_undelivered", "resolved", "delivered", "complete",
            "calls", "tools", "reconnects", "tokens", "used_all", "exhausted", "budget_exit")
    group = {k: sum(r[k] for r in rows) for k in keys}
    for key in ("input_tokens", "output_tokens", "cached", "uncached"):
        group[key] = sum(r[key] for r in rows) if rows and all(r[key] is not None for r in rows) else None
    return dict(group, n=len(rows), stops=Counter(r["stop"] for r in rows),
                cache_missing=sum(r["uncached"] is None for r in rows),
                verified_valid=sum(r["verified"] and r["valid"] for r in rows),
                seconds=median(Decimal(str(r["seconds"])) for r in rows) if rows else None)


def pair_rows(rows):
    """按日程顺序把 rows 配成同题同次的 C 与 CP，返回带首发组和敏感性标志的 16 对。"""
    require(len(rows) == 32, "主分析需要全部 32 次启动")
    pairs = []
    for a, b in zip(rows[::2], rows[1::2], strict=True):
        require((a["case"], a["repeat"]) == (b["case"], b["repeat"]) and {a["arm"], b["arm"]} == set(ARMS),
                "配对错位")
        valid, metered = a["valid"] and b["valid"], a["complete"] and b["complete"]
        complete = valid and metered
        same = complete and a["model_sha256"] is not None and a["model_sha256"] == b["model_sha256"]
        pairs.append({"case": a["case"], "repeat": a["repeat"], "first": a["arm"],
                      a["arm"]: a, b["arm"]: b, "valid": valid, "metered": metered, "complete": complete,
                      "same": same, "clean": valid and a["clean"] and b["clean"]})
    require({(p["case"], p["repeat"]) for p in pairs} == {(c, i) for c in CASES for i in (1, 2)},
            "配对存在遗漏或重复")
    return pairs


def bootstrap(pairs):
    """按题对 pairs 重采样 5000 次，返回两个比例差的 95% 百分位区间，单位为百分点。

    每抽中一道题，保留该题在所选集合中的所有配对及原有权重。空集合不产生区间。
    """
    by_case = defaultdict(list)
    for pair in pairs:
        by_case[pair["case"]].append(pair)
    if not by_case:
        return {k: None for k in METRICS}
    clusters = []
    for case in sorted(by_case):
        subset = by_case[case]
        clusters.append((len(subset), *(sum(p["CP"][k] - p["C"][k] for p in subset) for k in METRICS)))
    rng = random.Random(SEED)
    draws = {k: [] for k in METRICS}
    for _ in range(DRAWS):
        sample = rng.choices(clusters, k=len(clusters))
        n, *deltas = map(sum, zip(*sample))
        for key, delta in zip(METRICS, deltas, strict=True):
            draws[key].append(100 * delta / n)
    # 使用最近秩分位数，按未四舍五入的原始配对差取端点。
    return {k: (values[DRAWS // 40 - 1], values[39 * DRAWS // 40 - 1])
            for k, values in ((key, sorted(nums)) for key, nums in draws.items())}


def effect(pair, key):
    """返回单个 pair 在主指标 key 上的净胜负，CP 胜为 1，平为 0，负为 -1。"""
    return pair["CP"][key] - pair["C"][key]


def compare(pairs, interval=False):
    """按所选 pairs 汇总两组、胜负平、百分点差及相对成本，interval 为真时附题级区间。"""
    result = {arm: aggregate([p[arm] for p in pairs]) for arm in ARMS}
    result.update(n=len(pairs), cases=len({p["case"] for p in pairs}))
    for key in METRICS:
        counts = Counter(effect(p, key) for p in pairs)
        result[key] = dict(wins=counts[1], ties=counts[0], losses=counts[-1],
                           pp=100 * (counts[1] - counts[-1]) / len(pairs) if pairs else None)
    for key in ("input_tokens", "seconds", "output_tokens", "uncached"):
        old, new = result["C"][key], result["CP"][key]
        result[key] = (Decimal(new) - Decimal(old)) / Decimal(old) if old and new is not None else None
    if interval:
        result["interval"] = bootstrap(pairs)
    return result


def summarize(rows):
    """综合已验真的 rows，返回主分析、两类题、各轮、敏感性和逐项门槛，不替代机制验收。"""
    pairs = pair_rows(rows)
    cases = {case: compare([p for p in pairs if p["case"] == case]) for case in CASES}
    subsets = {"全部启动": pairs, "故障题": [p for p in pairs if p["case"] in FAULTS],
               "对照题": [p for p in pairs if p["case"] in CONTROLS],
               "重复 1": [p for p in pairs if p["repeat"] == 1], "重复 2": [p for p in pairs if p["repeat"] == 2],
               "C 先运行": [p for p in pairs if p["first"] == "C"], "CP 先运行": [p for p in pairs if p["first"] == "CP"]}
    for label, key in (("双侧可评分", "valid"), ("双侧用量完整", "metered"), ("可比成本", "complete"),
                       ("同名响应", "same"), ("排除异常", "clean")):
        subsets[label] = [p for p in pairs if p[key]]
    subsets["排除异常且用量完整"] = [p for p in pairs if p["clean"] and p["complete"]]
    subsets["同名且排除异常"] = [p for p in pairs if p["same"] and p["clean"]]
    groups = {key: compare(values, interval=key in ("全部启动", "故障题", "对照题", "可比成本", "同名响应", "排除异常"))
              for key, values in subsets.items()}
    main, costs = groups["全部启动"], groups["可比成本"]
    improved = [c for c in FAULTS if cases[c]["CP"]["delivered"] > cases[c]["C"]["delivered"]]
    decline = [(c, k) for c in CONTROLS for k in METRICS if cases[c]["CP"][k] < cases[c]["C"][k]]
    quality = all(main["CP"][k] > main["C"][k] for k in METRICS) and len(improved) >= 2
    # 对照总量为零时相对增幅无定义；缺失成本不作达标处理。按原始量交叉相乘，保留恰好 10% 的边界。
    checks = {k: 10 * costs["CP"][k] <= 11 * costs["C"][k] if costs[k] is not None else None
              for k in ("input_tokens", "seconds")}
    cost_ok = False if False in checks.values() else None if None in checks.values() else True
    return dict(rows=rows, pairs=pairs, cases=cases, groups=groups, improved=improved, decline=decline,
                quality=quality, controls=not decline, cost_ok=cost_ok, checks=checks,
                numerical=quality and not decline and cost_ok is True)


def fmt(value):
    """将 value 格式化为中文统计单元格，None 明示未知，布尔值与数值零区分。"""
    if value is None:
        return "未知"
    if type(value) is bool:
        return "是" if value else "否"
    return str(value)


def pct(ratio):
    """将比例 ratio 转为带符号百分数，None 表示分母为零或缺测。"""
    return f"{ratio:+.2%}" if ratio is not None else "未知"


def table(header, rows):
    """用竖线分隔的 header 与脱敏单元格 rows 生成 Markdown 表格行，校验列数。"""
    n = header.count("|") + 1
    lines = ["|" + header + "|", "|" + "---|" * n]
    for row in rows:
        require(len(row) == n, "统计表列数错误")
        lines.append("|" + "|".join(map(fmt, row)) + "|")
    return lines + [""]


def score(group, key):
    """从 group 取质量指标 key 的 C、CP 分子及共用分母，空配对不计算成功率。"""
    n = group["n"]
    if not n:
        return "无配对"
    return " → ".join(f"{group[a][key]}/{n}（{group[a][key] / n:.2%}）" if n == 16
                      else f"{group[a][key]}/{n}" for a in ARMS)


def effect_text(group, key):
    """显示 group 的 key 对应 CP 胜平负与比例差，若已重采样则附 95% 区间。"""
    q = group[key]
    if not group["n"]:
        return "无配对"
    bounds = group.get("interval", {}).get(key)
    ci = f" [{bounds[0]:+.1f}, {bounds[1]:+.1f}]" if bounds else ""
    return f"{q['wins']}/{q['ties']}/{q['losses']} · {q['pp']:+.1f}{ci}"


def outcome(row):
    """将单侧试次 row 的实际官方结局映射为固定中文类别，未评分与评分失败分开。"""
    if not row["valid"]:
        return "不可评分"
    return "交付" if row["delivered"] else "仅补丁" if row["resolved"] else "未通过"


def win(pair, key):
    """返回同题同次 pair 在 key 上 CP 相对 C 的胜负平；按全启动的成功指示计。"""
    return {1: "胜", 0: "平", -1: "负"}[effect(pair, key)]


def report_lines(report, stamp):
    """依据已汇总的 report 和公告摘要 stamp 返回中文报告行，不插入任何轨迹正文。"""
    groups, cases = report["groups"], report["cases"]
    main, costs = groups["全部启动"], groups["可比成本"]
    improved = "、".join(report["improved"])
    decline = "、".join(f"{c}（{METRICS[k]}）" for c, k in report["decline"])
    gain = f"{len(report['improved'])} 道故障题的交付次数增加，分别为 {improved}。" if improved else "没有故障题的交付次数增加。"
    loss = f"对照题中发生退化的有 {decline}。" if decline else "四道对照题均未退化。"
    cost_note = {True: "两项增幅均未超过 10%。", False: "至少一项增幅超过 10%。",
                 None: "数据不足以判定两项增幅是否均在 10% 以内。"}[report["cost_ok"]]
    if not report["quality"]:
        decision = "主质量门槛未达到，停止扩大试验。"
    elif not report["controls"] or report["cost_ok"] is not True:
        decision = "主质量门槛达到，但对照题退化、成本越界或成本未知，保留 H0 并复盘。"
    else:
        decision = "数值门槛达到。需另核实机制有效触发后才可申请新题复验，不能据此转为默认。"
    lines = [
        "# C 与 CP 的 32 次配对开发实验", "", "**" + decision + "**", "",
        f"以 C 为基准，CP 增加行为对照。官方补丁通过 {score(main, 'resolved')}，正常交付 {score(main, 'delivered')}。"
        + gain + loss, "",
        "两项总数均须净增，且至少两道故障题的交付次数上升。四道对照题各自的两项结果均不能下降。"
        "无有效触发时也不扩大试验，触发与后续修订见另行核验的机制证据。", "",
        f"可比成本覆盖 {costs['n']}/16 对。总输入变化 {pct(costs['input_tokens'])}，执行中位时间变化 {pct(costs['seconds'])}。"
        f"{cost_note}"
        "判定使用未舍入原值。缺测不作零消耗。", "",
        "## 全部启动及退出", "",
        "独立官方评分通过计补丁通过，同时正常结束才计交付。入口通过指最终版本已通过自选复验。"
        "不可评分保留在启动分母，不计成功；漏检的分母仅是入口已过且可评分的试次。", "",
    ]
    lines += table("组|启动|不可评分|补丁通过|正常交付|入口通过|入口未通过或未验|漏检 / 可核对|补丁过未交付", [
        [a, g["n"], g["n"] - g["valid"], g["resolved"], g["delivered"], g["verified"],
         g["n"] - g["verified"], f"{g['verified_failed']}/{g['verified_valid']}" if g["verified_valid"] else "无可核对",
         g["passed_undelivered"]] for a in ARMS for g in (main[a],)])
    lines += table("组|请求|重连|工具|用满 40 次|用满退出|预算退出|输入|输出|未缓存输入|已知总 token|用量缺失|缓存缺失|执行中位秒", [
        [a, g["calls"], g["reconnects"], g["tools"], g["used_all"], g["exhausted"], g["budget_exit"], g["input_tokens"],
         g["output_tokens"], g["uncached"], g["tokens"], g["n"] - g["complete"], g["cache_missing"], g["seconds"]]
        for a in ARMS for g in (main[a],)])
    lines += ["有用量缺失时，已知总 token 是下限，其余各列只给完整总量。用满退出指因工具上限终止且使用满 40 次，"
              "预算退出包含工具上限或整批被拒。执行时间采用 Agent 执行秒数，不含准备与评分。", ""]
    lines += table("退出码|C 次数|CP 次数", [[name, main["C"]["stops"][name], main["CP"]["stops"][name]]
                   for name in sorted(set(main["C"]["stops"]) | set(main["CP"]["stops"]))])
    lines += ["## 各集合的配对质量", "",
              "箭头按 C → CP。胜 / 平 / 负从 CP 看，差值和方括号内的 95% 区间均为百分点。", ""]
    lines += table("集合|题数|对数|补丁通过|补丁胜平负 · 差|正常交付|交付胜平负 · 差", [
        [label, g["cases"], g["n"], score(g, "resolved"), effect_text(g, "resolved"),
         score(g, "delivered"), effect_text(g, "delivered")] for label, g in groups.items()])
    lines += ["## 对应成本与敏感性", "",
              "可比成本限定同题同次双方可评分且用量完整。同名响应在此基础上要求两边每次调用都有响应名，且全程同一名称。"
              "同名不能证明底层模型相同。排除异常从双侧可评分出发，剔除任一方重连、超时、网关异常或缺失成功响应的配对。"
              "其质量统计保留缺量但响应正常的配对，成本另取用量完整交集。"
              "交集、按先后和按重复的切分只作描述。", ""]
    lines += table("集合|对数|总输入 C → CP|变化|执行中位秒 C → CP|变化|输出变化|未缓存输入变化", [
        [label, g["n"], f"{fmt(g['C']['input_tokens'])} → {fmt(g['CP']['input_tokens'])}", pct(g["input_tokens"]),
         f"{fmt(g['C']['seconds'])} → {fmt(g['CP']['seconds'])}", pct(g["seconds"]), pct(g["output_tokens"]),
         pct(g["uncached"])] for label, g in groups.items()])
    lines += ["## 按题与重复核对", "",
              "每题的前两列结果是两次重复的成功次数。每次重复先列 C → CP，再按补丁、交付顺序列 CP 胜负平。"
              "仅补丁表示官方通过但未正常交付。", ""]
    by_slot = {(p["case"], p["repeat"]): p for p in report["pairs"]}
    rows = []
    for c, g in cases.items():
        row = ["故障" if c in FAULTS else "对照", c, score(g, "resolved"), score(g, "delivered")]
        for i in (1, 2):
            p = by_slot[c, i]
            row.append(f"{outcome(p['C'])} → {outcome(p['CP'])} · {win(p, 'resolved')}/{win(p, 'delivered')}")
        rows.append(row)
    lines += table("用途|题号|补丁通过|正常交付|重复 1|重复 2", rows)
    lines += ["## 解读限制", "",
              f"按题有放回抽样 {DRAWS:,} 次，种子 {SEED}。每次抽中某题即保留该题在对应集合里的所有配对，"
              "以配对次数作分母，取 2.5% 和 97.5% 最近秩分位数。全体仅 8 道题，重复不增加独立题数。"
              "题目依据旧结果定向选取，区间只反映该集合的波动，无法证明对未知题或 H0 有优势。", "",
              "入口通过减少本身就可能减少漏检。应同时核对未复验数量、漏检分母及机制回执，不能将下降直接归因于修复能力。", "",
              "[32 次试次明细](report.csv) · [16 对配对明细](pairs.csv)", "", f"公告 SHA-256 `{stamp}`", ""]
    return lines


def csv_bytes(header, rows):
    """把固定 header 和脱敏 rows 序列化为带 BOM 的 UTF-8 CSV；None 写为“未知”，拒绝公式。"""
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(header)
    for row in rows:
        cells = list(map(fmt, row))
        require(len(cells) == len(header) and all(not v.lstrip().startswith(("=", "+", "-", "@")) for v in cells),
                "明细含未授权字段")
        writer.writerow(cells)
    return stream.getvalue().encode("utf-8-sig")


def trial_csv(rows):
    """从已脱敏的日程 rows 取固定列，返回逐试次 CSV 字节，未知值与已知下限分列。"""
    fields = {
        "run": "试次编号", "report": "报告编号", "case": "题号", "repeat": "重复", "arm": "组别",
        "valid": "可评分", "resolved": "官方补丁通过", "delivered": "正常交付", "verified": "入口通过",
        "verified_failed": "复验后漏检", "passed_undelivered": "补丁过未交付", "stop": "退出原因",
        "calls": "请求数", "reconnects": "重连", "tools": "工具次数", "used_all": "工具用满", "exhausted": "用满退出",
        "budget_exit": "预算退出", "seconds": "执行秒", "complete": "用量完整", "tokens": "已知总token",
        "input_tokens": "输入", "output_tokens": "输出", "cached": "缓存输入", "uncached": "未缓存输入",
        "model_sha256": "全程唯一响应名摘要", "source_sha256": "源码摘要", "receipt_sha256": "回执摘要",
    }
    return csv_bytes(["顺序", "用途", *fields.values()], (
        [i, "故障" if r["case"] in FAULTS else "对照", *(r[k] for k in fields)] for i, r in enumerate(rows, 1)))


def pair_csv(pairs):
    """将 pairs 中同题同次的双方编号、首发顺序、实际结果和各筛选标记输出为 CSV 字节。"""
    header = "题号 重复 先运行 C编号 CP编号 C结果 CP结果 补丁胜负 交付胜负 可评分 用量完整 可比成本 同名响应 排除异常".split()
    return csv_bytes(header, ([p["case"], p["repeat"], p["first"], p["C"]["run"], p["CP"]["run"],
                              outcome(p["C"]), outcome(p["CP"]), win(p, "resolved"), win(p, "delivered"),
                              p["valid"], p["metered"], p["complete"], p["same"], p["clean"]] for p in pairs))


def write_report(root=ROOT):
    """验真并在 root 的 output/pair-v1/real 写报告及两份 CSV，返回目录。默认 root 为项目根。

    数据冲突或路径跳转会在创建产物前报错，不触碰其他文件和受限原件。
    """
    stamp, rows = load_rows(root)
    report = summarize(rows)
    files = {"report.md": "\n".join(report_lines(report, stamp)).encode("utf-8"),
             "report.csv": trial_csv(rows), "pairs.csv": pair_csv(report["pairs"])}
    directory = root / "output" / STUDY / "real"
    require(directory.resolve() == directory and all((directory / name).resolve() == directory / name for name in files),
            "输出目录越界")
    directory.mkdir(parents=True, exist_ok=True)
    for name, raw in files.items():
        (directory / name).write_bytes(raw)
    return directory


if __name__ == "__main__":
    print(write_report())
