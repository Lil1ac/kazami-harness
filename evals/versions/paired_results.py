"""以原始回执重建开发集统计；未齐的配对批次只允许本地核对，不发布部分成绩。"""

from collections import Counter
import csv
import json
from pathlib import Path
from random import Random
from statistics import median
import sys
from tempfile import NamedTemporaryFile
from zipfile import ZipFile

import paired as p

sys.path.insert(0, str(p.ROOT / "src"))
from agent_harness.evaluation.development import published_development
from agent_harness.evaluation.versions import export_report, read_report
from agent_harness.providers.usage import cache_counts

OUTPUT = p.ROOT / "output/versions-20261211/paired"  # 包含额外诊断指标的私人报告。
FIRST = p.ROOT / "output/versions-20261211/calibration/dev.json"  # 前次首试及追加诊断。
ARTIFACT = p.HERE / "development.json"  # 只导出严格校验后的脱敏结果。


def check(ok, message):
    """条件 ok 不成立时用 message 阻止不一致的结果进入发布文件。"""
    if not ok:
        raise ValueError(message)


def events(path):
    """读取 path 的完整事件流，供本地计算，禁止将对话、源代码或提示词带入发布数据。"""
    return [json.loads(s) for s in path.read_text(encoding="utf8").splitlines()]


def observations(folder, run, trial):
    """按独立评分目录 folder、运行目录 run 和单条记录 trial 还原用量与工具回执。"""
    if trial["executor"] == "mini_swe_agent":
        path = folder / (trial["run_id"] + ".trajectory.json")
        check(p.digest(path) == trial["trajectory_sha256"], "mini 轨迹校验失败")
        replies = [m["extra"]["response"] for m in p.read(path)["messages"]
                   if m.get("role") == "assistant" and "response" in m.get("extra", {})]
        models = Counter(m["model"] for m in replies if m.get("model"))
        return [m.get("usage") for m in replies], None, dict(models=dict(models))
    lines = events(run / "events.jsonl")
    responses = [z["payload"] for z in lines if z["type"] == "model_response"]
    usage = [z.get("usage") for z in responses]
    models = Counter(z["response_model"] for z in responses if z.get("response_model"))
    seen = {}
    reads = repeated = returns = switches = 0
    interventions = Counter()
    check_ids = set()
    tool_writes = 0
    commands = Counter()
    errors = Counter()
    command_calls = {}
    for event in lines:
        data = event["payload"]
        kind = event["type"]
        if kind == "context_checked" and data.get("phase") == "handoff" and data["allowed"]:
            check_ids.add(event["seq"])
        if kind == "model_request_started" and data.get("input_check_seq") in check_ids:
            switches += 1
        if kind == "agent_progress" and data.get("reason"):
            interventions[data["reason"]] += 1
        if kind == "assistant_message":
            for call in data["message"].get("tool_calls") or []:
                fn = call.get("function") or {}
                if fn.get("name") != "run_command":
                    continue
                try:
                    args = json.loads(fn["arguments"])
                except (ValueError, TypeError, KeyError):
                    continue
                argv = args.get("argv") if isinstance(args, dict) else None
                if isinstance(argv, list) and argv and argv[0] in ("harness-reproduce", "harness-compare", "harness-deliver"):
                    command_calls[call["id"]] = argv[0]
        if kind == "tool_result":
            error = (data["result"].get("error") or {}).get("code")
            if error:
                errors[error] += 1
            if data["call_id"] in command_calls and error != "skipped_limit":
                commands[command_calls[data["call_id"]]] += 1
        if kind != "tool_result" or not data["result"]["ok"]:
            continue
        info = data["result"].get("data") or {}
        if data["name"] == "read_context":
            returns += 1
        if data["name"] in ("edit_file", "write_file"):
            tool_writes += 1
        if data["name"] != "read_file" or not info.get("sha256"):
            continue
        # 只算同一路径、同一内容版本且整个实际页已读过的文件读取；归档回读单列。
        start = info.get("offset")
        length = info.get("bytes_read")
        if type(start) is not int or type(length) is not int or length <= 0:
            continue
        reads += 1
        previous = seen.setdefault((info.get("path"), info["sha256"]), [])
        covered = start
        for left, right in sorted(previous):
            if left <= covered:
                covered = max(covered, right)
        repeated += int(covered >= start + length)
        previous.append((start, start + length))
    return usage, repeated, dict(reads=reads, returns=returns, interventions=dict(interventions),
                                 closeout_calls=switches, tool_writes=tool_writes, models=dict(models),
                                 commands=dict(commands), errors=dict(errors),
                                 fingerprint_count=sum(bool(z.get("system_fingerprint")) for z in responses))


def collect(base, item, batch, report_id, retries=None):
    """为 base 下已完成的 item 校验 report_id 评分原件，返回公开指标和独立诊断。retries 未测为 None。"""
    folder = base / "r/.evaluations" / report_id
    r = p.read(folder / "report.json")
    run_id, key, arm = item["run"], item["case"], item["arm"]
    run = base / "r" / run_id
    env, _ = p.material(key)
    config = p.read(folder / "protocol.json")["config"]
    check(r["id"] == report_id and len(r["trials"]) == 1 and r["environments"][key] == env, "评分环境或报告不符")
    check(config["requested_model"] == p.MODEL and config["provider"] == "custom-ecnu"
          and not config["memory"]["use"] and not config["memory"]["capture"]
          and all(config["limits"][k] == v for k, v in p.LIMITS.items()), "模型或配额不符")
    pre = r["preflight"][0]
    check(pre["baseline_valid"] and pre["workspace_verified"] and pre["reference"]["status"] == "passed",
          "缺少容器双向预检")
    trial = r["trials"][0]
    check((trial["case_id"], trial["strategy"], trial["run_id"]) == (key, arm, run_id), "试次或版本不符")
    check(trial["context_policy"] == ("native" if arm == "A" else "hybrid_budgeted"), "策略不符")
    grade = trial["grade"]
    check(r.get("stop_reason") != "cleanup_unconfirmed" and grade.get("reason") != "cleanup_unconfirmed",
          "未确认清理")
    if arm != "A":
        summary = p.read(run / "summary.json")
        check(summary["cleanup_status"] in ("complete", "not_needed"), "运行清理异常")
        if batch == "paired" and arm == "D":
            check(summary["connect_retries"] == retries, "重连账本不一致")
    patch = folder / (run_id + ".patch")
    grade_dir = folder / "grades" / run_id
    if trial.get("patch_available"):
        check(p.digest(patch) == trial["patch_sha256"] == p.digest(grade_dir / "candidate.patch"), "补丁校验不符")
    solved = grade["status"] == "passed"
    entry = trial.get("entry") or {}
    if entry.get("status") == "verified":
        check(entry["patch_sha256"] == trial["patch_sha256"] == entry["submitted_sha256"], "入口验证与补丁不符")
    official = grade.get("official")
    if official:
        check(p.read(grade_dir / "official.json") == official and bool(official["resolved"]) == solved, "评分不一致")
    check(not solved or official, "通过项无独立评分")
    usage, repeated, detail = observations(folder, run, trial)
    calls = trial["http_attempts"]
    complete = trial["usage_complete"]
    if complete:
        check(len(usage) == calls and all(usage) and sum(u["total_tokens"] for u in usage) == trial["known_tokens"],
              "完整计量未通过交叉核验")
    counts = [cache_counts(u) if u else None for u in usage]
    known = bool(complete and counts and all(c is not None for c in counts))
    seconds = round(trial["agent_seconds"], 2)
    public = dict(batch=batch, case=key, arm=arm, repeat=item["repeat"], report=report_id,
                  model=trial.get("response_model"), responses=detail.pop("models"),
                  valid=trial["comparison_valid"], resolved=solved,
                  delivered=solved and trial["execution_status"] == "completed",
                  verified=entry.get("status") == "verified", stop=trial.get("stop_reason") or trial["execution_status"],
                  calls=calls, reconnects=retries, tools=trial["tool_calls"], tokens=trial["known_tokens"],
                  complete=complete, peak=max(u["prompt_tokens"] for u in usage) if complete else None,
                  cached=sum(c[0] for c in counts) if known else None,
                  uncached=sum(c[1] for c in counts) if known else None, rereads=repeated, seconds=seconds)
    detail.update(run=run_id, patch=trial.get("patch_sha256"), patch_bytes=trial.get("patch_bytes"),
                  status=trial["execution_status"], grade=grade["status"], grade_reason=grade.get("reason"),
                  entry=entry.get("status"), input_bytes_peak=trial.get("input_bytes_peak"),
                  timeouts=sum(e.get("reason") == "command_timeout" for e in entry.get("recoveries", [])),
                  entry_kind=entry.get("entry_kind"), first_write_turn=(trial.get("first_write") or {}).get("model_turn"),
                  offloads=trial["context_actions"].count("offload"), summaries=trial["summary_calls"],
                  deduplicated=trial["context_actions"].count("deduplicate"),
                  input_tokens=sum(u["prompt_tokens"] for u in usage) if complete else None,
                  output_tokens=sum(u["completion_tokens"] for u in usage) if complete else None)
    if official:
        for which, alias in (("FAIL_TO_PASS", "target"), ("PASS_TO_PASS", "regression")):
            checks = official["tests_status"][which]
            detail[alias] = f"{len(checks['success'])}/{len(checks['success']) + len(checks['failure'])}"
    return public, detail


def original():
    """从首轮报告回溯全部 20 个独立原件，分开处理重复使用运行编号的不同批次。"""
    d = p.read(FIRST)
    check(d["protocol"] == p.PROTOCOL, "校准协议变化")
    for row in d["rows"] + d["additional"]:
        base = p.DATA / "dev"
        if row["batch"] != "dev":
            base = base / row["batch"]
        item = dict(row, repeat=1)
        result, _ = collect(base, item, row["batch"], row["report"])
        check((result["calls"], result["tokens"], result["delivered"]) ==
              (row["calls"], row["tokens"], row["delivery"]), "历史成绩变化")
        yield result


def pairs():
    """按既定顺序收集已终结的配对试次和无正文统计，不为未测项补零。"""
    freeze = p.read(p.HOME / "freeze.json")
    original_driver = p.HOME / "paired.frozen.py"
    driver = original_driver if original_driver.is_file() else p.HERE / "paired.py"
    check(freeze["protocol"] == p.PROTOCOL and freeze["model"] == p.MODEL
          and freeze["driver"] == p.digest(driver)
          and freeze["transport"] == p.digest(p.HOME / "D/src/agent_harness/providers/connection.py"),
          "固定执行器或传输代码变化")
    check(freeze["slots"] == p.schedule() and freeze["limits"] == p.LIMITS and
          freeze["archives"]["D"] == p.digest(p.HOME / "D.zip") and
          freeze["archives"]["C"] == p.digest(p.DATA / "C.zip"), "归档或试次安排变化")
    for i, item in enumerate(freeze["slots"]):
        base = p.HOME / f"{i:02d}"
        if not (base / "result.json").exists():
            continue
        receipt = p.read(base / "result.json")
        check(all(receipt[k] == v for k, v in item.items()), "配对序号不符")
        p.check_cleanup(p.read(base / "r/.evaluations" / receipt["id"] / "report.json"),
                        p.read(base / "r" / item["run"] / "summary.json"))
        log = events(base / "requests.jsonl")
        starts = [e["n"] for e in log if "started" in e]
        retries = sum("retry" in e for e in log)
        check(starts == list(range(1, receipt["requests"] + 1)) and retries == receipt["retries"], "传输序号不符")
        statuses = [e["n"] for e in log if "status" in e]
        check(starts and len(starts) <= p.LIMITS["max_model_turns"]
              and statuses == sorted(set(statuses)) and set(statuses) <= set(starts), "响应序号不符")
        result, stats = collect(base, item, "paired", receipt["id"], retries)
        check(result["calls"] == len(starts) and receipt["tokens"] == result["tokens"]
              and stats["grade"] == receipt["grade"] and stats["status"] == receipt["execution"],
              "请求数、终态或计量与回执不符")
        if result["complete"]:
            check(starts == statuses and all(e.get("status", 200) == 200 for e in log), "用量完整但缺少成功响应")
        yield result, dict(stats, http_ok=sum(e.get("status") == 200 for e in log), slot=i)


def summarize(rows):
    """汇总同一版本 rows，保留不完整回执的已知下限，缺值不参与峰值与缓存比较。"""
    def total(field):
        """返回字段 field 的整组总量，任何缺失都不推算。"""
        values = [row[field] for row in rows]
        return sum(values) if values and None not in values else None

    def middle(field):
        """返回字段 field 的完整中位数，空组或不完整时为 None。"""
        values = [row[field] for row in rows]
        return median(values) if values and None not in values else None

    stops = Counter(r["stop"] for r in rows)
    return dict(size=len(rows), stops=dict(stops), exhausted=stops["max_tool_calls"],
                deduplicated=total("deduplicated"),
                mismatched=sum(r["verified"] and not r["resolved"] and r["valid"] for r in rows),
                finished=sum(r["status"] == "completed" for r in rows),
                verified_delivery=sum(r["delivered"] and r["verified"] for r in rows),
                peak=middle("peak"), duration=middle("seconds"), median_tokens=middle("tokens")
                if all(r["complete"] for r in rows) else None,
                **{field: total(field) for field in (
                    "valid", "complete", "resolved", "delivered", "verified", "calls", "http_ok", "reconnects",
                    "tokens", "input_tokens", "output_tokens", "cached", "uncached", "tools", "timeouts",
                    "rereads", "reads", "returns", "closeout_calls", "offloads", "summaries")})


def scores(matched, field):
    """对同题同轮的 matched 计算 D 相对 C 的 field 胜负，完整时按题整簇重采样。"""
    diffs = {}
    for c, d in matched:
        diffs.setdefault(c["case"], []).append(int(d[field]) - int(c[field]))
    values = [v for group in diffs.values() for v in group]
    result = dict(wins=values.count(1), ties=values.count(0), losses=values.count(-1),
                  delta_pp=round(100 * sum(values) / len(values), 2) if values else None, ci95_pp=None)
    if len(diffs) == 4 and all(len(v) == 3 for v in diffs.values()):
        # 三次重复共享一道题，绝不能以十二道独立问题的口径重采样。
        rng = Random(20261211)
        population = [sum(v) / len(v) for v in diffs.values()]
        draws = sorted(sum(rng.choices(population, k=4)) * 25 for _ in range(2000))
        result["ci95_pp"] = [round(draws[i], 2) for i in (49, 1949)]
    return result


def comparisons(rows):
    """从已核验的 rows 产生全量、同别名、同终态响应名和所有响应名一致的逐题对照。"""
    index = {(r["case"], r["repeat"], r["arm"]): r for r in rows}
    check(len(index) == len(rows), "试次重复")
    alias = []
    matched = []
    uniform = []
    for (case, repeat, arm), c in index.items():
        d = index.get((case, repeat, "D"))
        if arm != "C" or not d or not c["valid"] or not d["valid"]:
            continue
        alias.append((c, d))
        if c["model"] and c["model"] == d["model"]:
            matched.append((c, d))
            if all(r["responses"] == {c["model"]: r["calls"]} for r in (c, d)):
                uniform.append((c, d))
    combined = [trial for pair in matched for trial in pair]
    cases = {}
    for key in dict.fromkeys(r["case"] for r in rows):
        group = [r for r in combined if r["case"] == key]
        cases[key] = {arm: summarize([r for r in group if r["arm"] == arm]) for arm in "CD"}
    def sensitivity(group):
        """对条件更宽或更严的一组 group 报告样本量、补丁与交付，不替换主口径。"""
        return dict(slots=[[c["slot"], d["slot"]] for c, d in group],
                    resolved=scores(group, "resolved"), delivered=scores(group, "delivered"))

    return dict(all={arm: summarize([r for r in rows if r["arm"] == arm]) for arm in "CD"},
                uniform=sensitivity(uniform), alias=sensitivity(alias),
                paired={arm: summarize([r for r in combined if r["arm"] == arm]) for arm in "CD"},
                cases=cases, matched=[[c["slot"], d["slot"]] for c, d in matched],
                resolved=scores(matched, "resolved"), delivered=scores(matched, "delivered"))


def goals(result):
    """按 result 中全部启动试次核对绝对门槛，资源降幅仅在同题同轮有效对上核算。"""
    c, d = (result["paired"][arm] for arm in "CD")
    started = result["all"]["D"]
    full = started["size"] == result["all"]["C"]["size"] == 12

    def reduction(field, target):
        """按 field 的基线核算实际降幅和阈值 target；返回读者可见值和结论。"""
        if not full or not c[field] or d[field] is None:
            return "无完整基线", None
        ratio = d[field] / c[field]
        return f"{1 - ratio:+.1%}", ratio <= 1 - target

    def minimum(field, target):
        """仅完整批次检查 field 是否至少达到 target 次。"""
        return (f'{started[field]}/12', started[field] >= target) if full else ("未全部启动", None)

    convert = ("无完整分母", None)
    if full and started["resolved"]:
        ratio = started["delivered"] / started["resolved"]
        convert = (f'{started["delivered"]}/{started["resolved"]}（{ratio:.1%}）', ratio >= 0.75)
    return {"补丁通过 ≥ 8/12": minimum("resolved", 8), "正常交付 ≥ 6/12": minimum("delivered", 6),
            "通过后正常交付 ≥ 75%": convert, "重复文件读取减少 ≥ 50%": reduction("rereads", .5),
            "每次试验的输入峰值中位数降低 ≥ 20%": reduction("peak", .2),
            "工具额度耗尽减少 ≥ 50%": reduction("exhausted", .5)}


def markdown(rows, result, freeze, changed):
    """从脱敏 rows、配对统计 result、冻结元数据 freeze 和源码差异 changed 生成 Markdown 文本。"""
    def number(value):
        """格式化数值 value，未知值独立显示。"""
        return "—" if value is None else f"{value:,}"

    def pair_counts(group, metric):
        """用 group 的有效试次数作分母显示 metric 的通过次数。"""
        return f'{group[metric]}/{group["size"]}' if group["size"] else "—"

    def outcome(trial):
        """将 trial 的官方测试与交付组合为短标签，仍保留无效试次标记。"""
        if not trial["valid"]:
            return "无效"
        if trial["delivered"]:
            return "正常交付"
        return "仅补丁通过" if trial["resolved"] else "未通过"

    models = Counter()
    for row in rows:
        models.update(row["responses"])
    names = "、".join(f"{name} × {count}" for name, count in models.items())
    lines = ["# AgentHarness 开发题 C/D 真实模型对照", "",
             f'单独运行 4 道开发题 × 3 轮 × 2 版，实际完成 {len(rows)}/24 次，可比较 {len(result["matched"])}/12 对。'
             f'请求 ECNU 的 {p.MODEL}，按回复逐次统计为 {names or "未知"}。正式题和此前校准均不计入。', "",
             "## 全部启动试次", "",
             "|版本|可比|官方补丁通过|执行正常结束|正常交付|入口复验通过|三者同时通过|",
             "|---|---:|---:|---:|---:|---:|---:|"]
    for arm, group in result["all"].items():
        cells = [pair_counts(group, field) for field in (
            "valid", "resolved", "finished", "delivered", "verified", "verified_delivery")]
        lines.append(f'|{arm}|' + "|".join(cells) + "|")
    lines.extend(["", "补丁通过只看独立容器评分。正常交付还要求执行器正常结束。入口复验针对 Agent 自选检查，"
                  "校验最终补丁与复验时的 SHA-256 一致。三者同时通过的试次单列。未获完整回执的试次不参与配对。", "",
                  "## 同题同轮的有效比较", "",
                  "|题号|C 补丁通过|D 补丁通过|C 正常交付|D 正常交付|C 工具用尽|D 工具用尽|",
                  "|---|---:|---:|---:|---:|---:|---:|"])
    for key, case in result["cases"].items():
        cells = [pair_counts(case[arm], metric)
                 for metric in ("resolved", "delivered", "exhausted") for arm in "CD"]
        lines.append(f'|{key}|' + "|".join(cells) + "|")
    lines.append("")
    for field, title in (("resolved", "官方补丁"), ("delivered", "正常交付")):
        comp = result[field]
        delta = comp["delta_pp"]
        interval = comp["ci95_pp"]
        gap = f'，D − C 为 {delta:+.2f} 个百分点' if delta is not None else ""
        ci = f'，95% 区间为 [{interval[0]:+.2f}, {interval[1]:+.2f}] 个百分点' if interval else ""
        lines.append(f'- {title}方面，D 相对 C 有 {comp["wins"]} 胜、{comp["losses"]} 负、{comp["ties"]} 平{gap}{ci}。')
    for arm in "CD":
        stable = [case[arm]["resolved"] for case in result["cases"].values() if case[arm]["size"] == 3]
        if stable:
            lines.append(f'- {arm} 至少一轮通过的题目为 {sum(n > 0 for n in stable)}/{len(stable)}，'
                         f'三轮全过为 {stable.count(3)}/{len(stable)}。')
    lines.extend(["", "按题号、轮次和引擎终态所记的响应名称匹配。满 12 对后以题为单位等概率有放回重采样 2,000 次，"
                  "保留同题三轮，取百分位区间。仅 4 道参与过调优的题，区间只作描述，不能外推到整套 SWE-bench。", "",
                  "### 服务端响应名的影响", "",
                  f'同一试次出现多个响应名的有 {sum(len(r["responses"]) > 1 for r in rows)}/24 次。'
                  f'报告系统指纹的响应有 {sum(r["fingerprint_count"] for r in rows)} 条。'
                  "仅凭名称无法确认底层模型是否切换，以下按不同条件复核胜负。", ""])
    for subset, label in (("alias", "同请求别名且评分有效"), ("uniform", "每个请求均有名称且整对始终同名")):
        pair = result[subset]
        grade, delivery = pair["resolved"], pair["delivered"]
        lines.append(f'- {label}的有 {len(pair["slots"])}/12 对。D 补丁 {grade["wins"]} 胜、{grade["losses"]} 负、'
                     f'{grade["ties"]} 平，正常交付 {delivery["wins"]} 胜、{delivery["losses"]} 负、{delivery["ties"]} 平。')
    lines.extend(["", "## 预设目标", "",
                  f'前三项以 D 组全部 12 次实际交付为准，后三项只比较 {len(result["matched"])} 对有效回执。'
                  "缺失的配对不记为节省，降幅为负表示增加。", "",
                  "|目标|D 实测或相对 C 的降幅|结论|", "|---|---:|---|"])
    for name, (value, passed) in goals(result).items():
        label = {True: "达到", False: "未达到", None: "无法判定"}[passed]
        lines.append(f"|{name}|{value}|{label}|")
    lines.extend(["", "## 不完整试次与传输计量", ""])
    for arm, group in result["all"].items():
        invalid = [f'{r["slot"]:02d}（{r["case"]} 第 {r["repeat"]} 轮，{r["stop"]}）'
                   for r in rows if r["arm"] == arm and not r["valid"]]
        usage = "总用量" if group["complete"] == group["size"] else "已知用量下限"
        lines.append(f'- {arm} 共请求 {group["calls"]} 次，获得 {group["http_ok"]} 次 HTTP 200，'
                     f'额外建连 {group["reconnects"]} 次，{usage} {number(group["tokens"])} token。'
                     + ("无效槽位为 " + "、".join(invalid) + "。" if invalid else ""))
    lines.extend(["", "收到 HTTP 200 时可能仍在传输响应。缺失最终用量时保留已知下限，排除整对，未重复发单。", "",
                  "## 交付与验证分歧", "",
                  "按槽位列出官方通过后未正常交付、入口已复验但官方失败的有效试次，便于回查。", ""])
    for arm in "CD":
        group = [r for r in rows if r["arm"] == arm and r["valid"]]
        for label, slots in (
            ("补丁通过但未正常交付", [r for r in group if r["resolved"] and not r["delivered"]]),
            ("入口通过但官方失败", [r for r in group if r["verified"] and not r["resolved"]]),
        ):
            names = "、".join(f'{r["slot"]:02d}（{r["case"]} 第 {r["repeat"]} 轮）' for r in slots)
            lines.append(f'- {arm} {label}共 {len(slots)} 次' + (f'，见 {names}。' if slots else "。"))
    lines.extend(["", "## 配对资源消耗", "", "|指标|C|D|", "|---|---:|---:|"])
    for field, name in (("calls", "逻辑生成请求"), ("http_ok", "HTTP 200"), ("reconnects", "额外建连"),
                        ("tools", "已接纳工具调用"), ("timeouts", "记录的可恢复命令超时"),
                        ("reads", "成功且可判定范围的文件读取"), ("rereads", "完全重复的文件读取"),
                        ("deduplicated", "已实际缩短的重复上下文"), ("returns", "归档回读"),
                        ("closeout_calls", "只读收尾请求"), ("exhausted", "工具额度耗尽"),
                        ("tokens", "总 token"), ("median_tokens", "每次总 token 中位数"),
                        ("input_tokens", "输入 token"), ("output_tokens", "输出 token"),
                        ("peak", "每次输入峰值中位数"), ("cached", "缓存命中输入"), ("uncached", "未命中输入"),
                        ("duration", "执行耗时中位数（秒）")):
        c, d = (result["paired"][a][field] for a in "CD")
        lines.append(f"|{name}|{number(c)}|{number(d)}|")
    lines.extend(["", "重复读取只计同一路径、同一 SHA-256 且全部实际返回字节已覆盖的 read_file。"
                  "上下文去重另按实际生成引用的事件统计，所以不会抵扣模型发起的文件读取次数。"
                  "输入峰值取该试次所有请求 prompt_tokens 的最大值。执行时间不含预检和独立评分，"
                  "四个并发工作进程共享本机资源，命令耗时和超时次数会受负载影响。", "",
                  "## 逐次核对", "",
                  "|槽位|题号|轮次|版本|结果|目标|回归|入口|终态|工具|请求|已知 token|峰值|",
                  "|---:|---|---:|---|---|---:|---:|---|---|---:|---:|---:|---:|"])
    for r in rows:
        lines.append(f'|{r["slot"]:02d}|{r["case"]}|{r["repeat"]}|{r["arm"]}|{outcome(r)}|'
                     f'{r.get("target", "—")}|{r.get("regression", "—")}|{r["entry"] or "—"}|{r["stop"]}|'
                     f'{r["tools"]}|{r["calls"]}|{number(r["tokens"])}|{number(r["peak"])}|')
    lines.extend(["", "## 复核边界", "",
                  "- C 取自 12 月 11 日的冻结包。D 在首个试次前冻结，后续修正未进入这 24 次。",
                  "- 每次最多 60 轮、40 次工具、1,200 秒。命令 30 秒、单轮模型 120 秒、输出上限 4,096 token。关闭记忆，"
                  "共同使用 hybrid_budgeted 和同一建连策略。只对发送前的建连异常最多再试两次，不能用本实验判断重连本身的增益。",
                  "- 两版都注入了带计数的真实 HTTP 传输，因此引擎原始记录标注 scripted / injected_transport。"
                  "核对端点限制、请求序号、HTTP 回执、模型用量与评分记录后汇总。没有用固定回答替代模型。",
                  "- 题目材料、环境证书、独立评分和最终补丁按文件摘要核对。逐次记录及差异清单见 [JSON](paired.json)，"
                  "表格见 [CSV](paired.csv)。原始对话和密钥均不导出。",
                  f'- C SHA-256 为 `{freeze["archives"]["C"]}`。',
                  f'- D SHA-256 为 `{freeze["archives"]["D"]}`。',
                  f'- 生成报告时，工作区相对 D 有 {len(changed)} 个运行源码文件不同。仅凭组合实验不能把差异归给单项优化。', ""])
    return "\n".join(lines)


def write_results(current):
    """为已核验的完整 current 生成独立的脱敏 CSV、JSON 和 Markdown，只写本机报告目录。"""
    check(len(current) == 24, "不可导出部分实验")
    freeze = p.read(p.HOME / "freeze.json")
    rows = [r | detail for r, detail in current]
    with ZipFile(p.HOME / "D.zip") as archive:
        names = set(archive.namelist())
        paths = {f.relative_to(p.ROOT).as_posix() for f in (p.ROOT / "src/agent_harness").rglob("*")
                 if f.is_file() and "__pycache__" not in f.parts and f.suffix not in (".pyc", ".pyo")}
        changed = sorted((paths ^ names) | {key for key in names & paths
                                            if (p.ROOT / key).read_bytes() != archive.read(key)})
    result = comparisons(rows)
    report = dict(freeze=freeze, trials=rows, summary=result, targets=goals(result), source_changes=changed)
    body = markdown(rows, result, freeze, changed)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    (OUTPUT / "paired.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    (OUTPUT / "report.md").write_text(body, encoding="utf8")
    with (OUTPUT / "paired.csv").open("w", newline="", encoding="utf-8-sig") as file:
        fields = list(dict.fromkeys(k for row in rows for k in row))
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: json.dumps(v, ensure_ascii=False) if isinstance(v, dict) else v for k, v in row.items()})


def publish(data):
    """把通过验证的 data 原子发布到版本工作台，验证异常时保留上一版原件。"""
    with NamedTemporaryFile(mode="w", encoding="utf8", dir=p.HOME, delete=False, suffix=".json") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        tmp = Path(stream.name)
    published_development(tmp, p.PROTOCOL, p.read(p.HERE / "protocol.json"))
    tmp.replace(ARTIFACT)
    # 重新渲染本机总报告，不改预检证书或预检时间戳。
    overview = read_report(p.HERE)
    for fmt in ("md", "json", "csv"):
        (OUTPUT.parent / f"report.{fmt}").write_text(export_report(overview, fmt), encoding="utf8", newline="")


if __name__ == "__main__":
    current = list(pairs())
    print("checked", len(current))
    if sys.argv[1] == "initial" or sys.argv[1] == "final":
        full = sys.argv[1] == "final"
        check(full and len(current) == 24 or not full and not ARTIFACT.exists(), "不允许覆盖或发布未完成的成绩")
        versions = p.read(p.HOME / "freeze.json")["archives"]
        data = dict(protocol=p.PROTOCOL, base=versions["C"], candidate=versions["D"] if full else None,
                    requested=p.MODEL, trials=list(original()) + ([r for r, _ in current] if full else []))
        if full:
            write_results(current)
        publish(data)
        print("published", len(data["trials"]))
