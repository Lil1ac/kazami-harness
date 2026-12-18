"""只在阶段三验真解封后核对行为证据。离线读取冻结记录，不执行脚本、不重建请求、不发送数据。"""

import csv
from importlib.util import module_from_spec, spec_from_file_location
import io
import json
from pathlib import Path, PurePosixPath
import re
from tempfile import NamedTemporaryFile


HERE = Path(__file__).resolve().parent  # 仅加载本轮离线分析与纯声明解析器。
ROOT = HERE.parents[1]  # 数据和输出根，测试使用完全隔离的临时根。
TIMES = {"before": "修改前", "after": "修改后", "unknown": "时序不明"}  # 时序始终相对首次源码修改。
STATES = {"passed": "通过", "failed": "失败", "missing": "未覆盖", "pending": "待验证",
          "stale": "已失效", "error": "执行异常"}  # 禁止把未知值当作通过或任意文本导出。
REASONS = {"none": "无", "absent": "未提供", "duplicate": "重复", "unlocated": "依据无法定位",
           "invalid": "无效", "removed": "移除", "changed": "条件变化", "execution": "执行异常", "stale": "已失效"}
KINDS = {"preserve": "保持", "repair": "一并修复", "none": "无"}  # 保持要求基线成立，修复要求基线未满足。
PRIMARY_NOTE = "主例在基线不符合预期，当前未满足。请核对 原题 对应路径和观察值。"  # 与关联行为失败消息分开。
NO_REPLAY = ("未见同版回执", "补丁变更")  # 只对已产生补丁指纹的试次统计缺少同版复验。


def module(name):
    """从本轮目录加载固定的纯分析模块 name 并返回私有实例，避免串用别批的同名脚本。"""
    spec = spec_from_file_location("_pair_" + name, HERE / (name + ".py"))
    target = module_from_spec(spec)
    spec.loader.exec_module(target)
    return target


pair = module("behavior_pair")  # 只调用声明解析、静态表达式检查及摘要函数，绝不执行试次中的脚本。
analysis = module("analysis")  # 与主报告完全相同的公告、日程、试次原件及路径核对。
require, sha, fingerprint, contents = analysis.require, analysis.sha, analysis.fingerprint, analysis.payload


def replay(folder):
    """核对单次回放 folder 的冻结脚本、候选补丁及进程结果，返回脚本字节和回执。"""
    fact = json.loads(contents(folder / "result.json"))
    script = contents(folder / "repro.py", 65536)
    patch = contents(folder / "candidate.patch", 32 << 20)
    require(fact["script_sha256"] == sha(script) and fact["patch_sha256"] == sha(patch)
            and fact["status"] in {"failed", "passed", "error"}, "脚本或补丁与回放回执不符")
    if fact["status"] != "error":
        checks = fact["observations"]
        require(isinstance(checks, dict) and checks and
                all(set(item) == {"actual", "expected"} for item in checks.values()), "回放观察不完整")
        passed = all(item["actual"] == item["expected"] for item in checks.values())
        require((fact["status"] == "passed") == passed and fact["exit_code"] == int(not passed), "回放状态冲突")
    return script, fact


def registration(folder, version, first):
    """核对基线 folder、连续登记版号 version 与此前的首次主例时序 first，返回该版最小分析记录。"""
    script, base = replay(folder)
    spec, record = pair.declaration(script), json.loads(contents(folder / "pair.json"))
    checks = base.get("observations", {})
    origins = pair.expressions(script)
    main, neighbor = spec.get("primary"), spec.get("neighbor")
    items = {role: pair.digest([name, checks[name]["expected"], origins.get(name)])
             for role, name in (("primary", main), ("neighbor", neighbor)) if name in checks}
    valid = base["status"] == "failed" and main in checks and checks[main]["actual"] != checks[main]["expected"]
    correction = pair.digest(spec["reason"]) if spec.get("reason", "").strip() else None
    require(base["patch_sha256"] == sha(b"") and record["version"] == version and record["timing"] in TIMES
            and record["script"] == base["script_sha256"] and record["observations"] == pair.digest(checks)
            and record["declaration"] == pair.digest(spec) and record["items"] == items and fingerprint(record["issue"])
            and record["first"] == (first or (record["timing"] if valid else None))
            and record["correction"] == correction and type(record["covered"]) is bool and record["reason"] in REASONS,
            "冻结登记版本、观察或声明不一致")
    if record["covered"]:
        kind = spec.get("kind")
        require(valid and main in origins and neighbor in origins and neighbor in checks and main != neighbor
                and origins[main] != origins[neighbor] and kind in {"repair", "preserve"}
                and (checks[neighbor]["actual"] == checks[neighbor]["expected"]) == (kind == "preserve")
                and fingerprint(record["source"]) and spec.get("source") and record["reason"] in {"none", "changed"},
                "相邻证据与基线不符")
    return dict(record=record, spec=spec, checks=checks, valid=valid)


def assess(number, current, fact):
    """对序号 number 的候选 fact 与当前有效登记 current 同脚本比较，返回两项状态与提示摘要。"""
    record, spec, base = current["record"], current["spec"], current["checks"]
    require(fact["script_sha256"] == record["script"], "候选与当前登记脚本不匹配")
    checks = fact.get("observations", {})
    states = {}
    for role in ("primary", "neighbor"):
        name = spec[role]
        observed = checks.get(name)
        if not observed or pair.digest(base[name]["expected"]) != pair.digest(observed["expected"]):
            states[role] = "error"
        else:
            states[role] = "passed" if observed["actual"] == observed["expected"] else "failed"
    unchanged = base.keys() == checks.keys() and all(
        pair.digest(base[k]["expected"]) == pair.digest(checks[k]["expected"]) for k in checks)
    found = states == {"primary": "passed", "neighbor": "failed"}
    # 提示只在内存中转成摘要。只追踪“主例已过但相邻仍失”的完整句，避免把同轮主例失败提示混入。
    message = None
    if found:
        old = "符合" if spec["kind"] == "preserve" else "不符合"
        message = f'主例已通过，关联行为在基线{old}预期，当前未满足。请核对 {spec["source"]} 对应路径和观察值。'
    return dict(number=number, version=record["version"], script=record["script"], patch=fact["patch_sha256"],
                timing=record["timing"], kind=spec["kind"], found=found, message=message, states=states,
                observed="error" not in states.values(), green=unchanged and fact["status"] == "passed"
                and states == {"primary": "passed", "neighbor": "passed"})


def history(directory, entry):
    """按受限原件目录 directory 的尝试号重放静态比较，对照最终 entry，返回登记、有效候选和未完成数。"""
    registers, candidates, incomplete = [], [], 0
    if not directory.exists():
        require(not entry.get("behavior_pair"), "缺少已声明的登记原件")
        return registers, candidates, incomplete
    require(directory.resolve() == directory and directory.is_dir(), "回放目录越界")
    folders = []
    for folder in directory.iterdir():
        match = re.fullmatch(r"([1-9]\d*)-(baseline|candidate)", folder.name)
        if match:
            folders.append((int(match[1]), match[2], folder))
    require(len({i for i, _, _ in folders}) == len(folders), "重复的回放编号")
    current, first, prior, last_candidate = None, None, {}, None
    for number, kind, folder in sorted(folders):
        require(folder.resolve() == folder and folder.is_dir(), "回放路径越界")
        last_candidate = None
        if kind == "baseline":
            current = None
        if not (folder / "result.json").exists():
            # 进程超时可在建立目录后、生成观察之前中断。不能据未完成的回放推断通过或转绿。
            require(not (folder / "pair.json").exists(), "登记缺少对应基线")
            incomplete += 1
            continue
        if kind == "baseline":
            current = registration(folder, len(registers) + 1, first)
            record = current["record"]
            require(record["previous"] == prior.get("version") and (not registers or
                    registers[0]["record"]["issue"] == record["issue"])
                    and record["changed"] is bool(prior and record["items"] != prior["items"])
                    and record["removed"] is bool(prior.get("covered") and not record["covered"]),
                    "登记链、变更或题面标识不符")
            registers.append(current)
            first = record["first"]
            if current["valid"]:
                prior = record
        else:
            _, fact = replay(folder)
            last_candidate = fact
            require(current is not None and current["record"]["script"] == fact["script_sha256"],
                    "候选没有匹配的基线")
            if current["record"]["covered"]:
                candidates.append(assess(number, current, fact))
    final = entry.get("behavior_pair")
    if final:
        require(registers and final["version"] == len(registers) and final["primary"] in STATES
                and final["neighbor"] in STATES and final["kind"] in KINDS and final["reason"] in REASONS
                and final["timing"] in TIMES and type(final["feedback"]) is bool, "最终版本与行为摘要不符")
        latest = registers[-1]["record"]
        require(latest["script"] == entry["baseline"]["script_sha256"]
                and latest["observations"] == pair.digest(entry["baseline"].get("observations", {}))
                and final["timing"] == (latest["timing"] if registers[-1]["valid"] else "unknown")
                and final["kind"] == (registers[-1]["spec"]["kind"] if latest["covered"] else "none")
                and entry.get("candidate") == last_candidate,
                "最终登记与报告不符")
        if final["neighbor"] in {"passed", "failed"}:
            require(candidates and candidates[-1]["version"] == len(registers)
                    and candidates[-1]["patch"] == entry["candidate"]["patch_sha256"] == entry["patch_sha256"]
                    and all(final[key] == value for key, value in candidates[-1]["states"].items()),
                    "最终候选与报告不符")
    return registers, candidates, incomplete


def ledger(directory, result):
    """核对试次 directory 的账本和 result 绑定，返回按逻辑请求号索引的 HTTP 状态、反馈摘要集及完整性。"""
    raw = contents(directory / "requests.jsonl")
    net = result["net"]
    require(sha(raw) == net["request_sha256"], "传输账本已变化")
    calls = {}
    for line in raw.splitlines():
        row = json.loads(line)
        n = row["n"]
        require(type(n) is int, "请求编号类型错误")
        if row.get("started"):
            require(n == len(calls) + 1 and fingerprint(row["request_sha"]), "请求序号或正文摘要缺失")
            calls[n] = dict(status=None, feedback=set())
        elif "status" in row:
            require(n in calls and calls[n]["status"] is None and type(row["status"]) is int
                    and 100 <= row["status"] <= 599, "响应状态不符")
            calls[n]["status"] = row["status"]
    require(len(calls) == net["calls"] and [r["status"] for r in calls.values() if r["status"] is not None]
            == net["statuses"], "传输回执计数不符")
    worker = json.loads(contents(directory / "worker.json"))
    require(worker["id"] == result["public"]["report"] and worker["run"] == directory.name == result["run"]
            and worker["calls"] == len(calls) and worker["snapshot"] == result["stats"]["source"],
            "工作进程回执身份不符")
    path = directory / "feedback.jsonl"
    # 缺失追踪字段和已启用追踪但没有命中是两个状态。前者不能推断反馈未进入请求。
    tracked = "feedback_sha256" in worker
    if not path.exists():
        require(worker.get("feedback_sha256") is None, "差异提示账本缺失")
        return calls, tracked
    raw = contents(path)
    require(worker.get("feedback_sha256") == sha(raw), "差异提示账本摘要不符")
    last = 0
    for line in raw.splitlines():
        item = json.loads(line)
        n, hints = item["n"], item["pair_feedback"]
        require(type(n) is int and last < n <= len(calls) and isinstance(hints, list) and hints
                and all(map(fingerprint, hints)), "差异提示与生成请求未对齐")
        calls[n]["feedback"] = set(hints)
        last = n
    return calls, tracked


def timeline(directory, entry, candidates):
    """从目录 directory 中当前试次事件提取候选回执、提示与后续写入，返回请求顺序及各自事件号。

    entry 只用于排除已登记脚本。候选 candidates 只按已核实的脚本、补丁和提示匹配。
    不读取模型消息正文，工具参数只取结构化写入路径，写入成功且不是复现脚本才计数。
    """
    path = directory / "r" / directory.name / "events.jsonl"
    require(path.resolve() == path and path.is_file(), "事件文件缺失或越界")
    calls, replies, writes, notes, greens, primary = [], {}, [], [], [], []
    scripts = {"harness-repro.py", *entry.get("repro_paths", [])}
    pending = {}
    hints = {c["message"] for c in candidates if c["message"]}
    with path.open("rb") as stream:
        for seq, line in enumerate(stream, 1):
            event = json.loads(line)
            require(event["run_id"] == directory.name and event["seq"] == seq, "事件编号或归属不一致")
            kind, p = event["type"], event["payload"]
            if kind == "model_request_started":
                calls.append((seq, p["model_turn"], p.get("purpose")))
            elif (kind == "model_response" and p.get("model_turn") is not None
                  and p.get("finish_reason") not in {"length", "error"}):
                replies[p["model_turn"]] = seq
            elif kind == "tool_started" and p["name"] in {"write_file", "edit_file"}:
                try:
                    target = json.loads(p["arguments_json"])["path"]
                except (ValueError, TypeError, KeyError):
                    continue
                if isinstance(target, str) and PurePosixPath(target).as_posix() not in scripts:
                    pending[p["call_id"]] = seq
            elif kind == "tool_result":
                result = p["result"]
                started = pending.pop(p["call_id"], None)
                if started and result.get("ok") and p["name"] in {"write_file", "edit_file"}:
                    writes.append((started, seq))
                if p["name"] != "run_command":
                    continue
                data = result.get("data") or {}
                if not isinstance(data, dict):
                    continue
                summary = data.get("behavior_pair") or {}
                patch = data.get("patch_sha256")
                if not summary or not fingerprint(patch):
                    continue
                version = summary["version"]
                if data.get("status") == "verified" and summary["primary"] == summary["neighbor"] == "passed":
                    greens.append((seq, version, patch))
                message = (result.get("error") or {}).get("message")
                if message == PRIMARY_NOTE and summary["primary"] == "failed":
                    primary.append(seq)
                if isinstance(message, str) and message in hints and summary["primary"] == "passed" and summary["neighbor"] == "failed":
                    notes.append((seq, message, version, patch))
            elif kind == "pipeline_feedback":
                message = p.get("message")
                text = message.get("content") if isinstance(message, dict) else message
                if text == PRIMARY_NOTE:
                    primary.append(seq)
                if isinstance(text, str) and text in hints:
                    notes.append((seq, text, None, None))
    return dict(calls=calls, replies=replies, writes=writes, notes=notes, greens=greens, primary=primary)


def next_request(seq, note, trace, network, tracked):
    """对照提示事件 seq 和完整提示 note，在 trace 与传输账本 network 中查紧随的请求并返回摘要。

    tracked 指工作进程已启用逐请求提示追踪。请求顺序不明、未启用或响应缺失的字段保留未知。
    """
    info = dict(next_n=None, matched=None, status=None, accepted=None, reply_seq=None)
    calls = trace["calls"]
    if len(calls) != len(network):
        return info
    next_n = next((n for n, (start, _, _) in enumerate(calls, 1) if start > seq), None)
    if not next_n:
        info.update(matched=False, accepted=False)
        return info
    start, turn, purpose = calls[next_n - 1]
    record = network[next_n]
    status = record["status"]
    matched = sha(note.encode("utf8")) in record["feedback"] if tracked else None
    info.update(next_n=next_n, status=status, matched=matched)
    if matched is None or (matched and (status is None or purpose is None)):
        return info
    # 仅有摘要或重连不证明服务端接收。下一次逻辑生成须为执行请求且有成功 HTTP 状态。
    info["accepted"] = bool(matched and purpose == "execution" and 200 <= status < 300)
    reply = trace["replies"].get(turn)
    if info["accepted"] and reply and start < reply < (calls[next_n][0] if next_n < len(calls) else float("inf")):
        info["reply_seq"] = reply
    return info


def follow_up(incident, later, trace, network, tracked):
    """追踪单个差异 incident 后 later 中的同脚本复验、事件 trace 和传输 network，返回脱敏时序。

    tracked 指反馈账本是否启用。没有精确对应、多个同句或请求次序不确定时只记录可确认的部分。
    """
    note = incident["message"]
    # 补丁必须不同，且不得把删项、换脚本或改变预期后出现的成功记为原条件转绿。
    green = [c for c in later if c["green"] and c["script"] == incident["script"]
             and c["patch"] != incident["patch"] and c["version"] == incident["version"]]
    info = dict(found=incident["number"], note_seq=None, next_n=None, matched=None, status=None, accepted=None,
                reply_seq=None, write_seq=None, green=bool(green), green_seq=None, corrected=False,
                changed=any(c["patch"] != incident["patch"] for c in later))
    matches = [seq for seq, text, version, patch in trace["notes"] if text == note and
               (version, patch) == (incident["version"], incident["patch"])]
    if not matches:
        matches = [seq for seq, text, version, patch in trace["notes"]
                   if text == note and version is None and patch is None]
    if len(matches) != 1:
        return info
    info["note_seq"] = matches[0]
    info.update(next_request(matches[0], note, trace, network, tracked))
    reply = info["reply_seq"]
    if reply is None:
        return info
    info["write_seq"] = next((end for begin, end in trace["writes"] if begin > reply), None)
    info["green_seq"] = next((s for s, version, patch in trace["greens"] if s > reply and
                              any(version == c["version"] and patch == c["patch"] for c in green)), None)
    info["corrected"] = bool(info["write_seq"] and info["green_seq"] and info["write_seq"] < info["green_seq"])
    return info


def any_confirmed(values):
    """按试次合并布尔证据 values，任一确认即为真，无适用项或尚有不确定项时返回 None。"""
    return True if True in values else None if not values or None in values else False


def before_change(timing):
    """将登记时序 timing 转成是否早于首次源码修改，未登记或时序未知时返回 None。"""
    return {"before": True, "after": False}.get(timing)


def process(directory, result, entry, register, candidates, incomplete):
    """汇总试次 directory 的登记 register、候选 candidates、中断数 incomplete，核对 result、entry 后返回数值。"""
    network, tracked = ledger(directory, result)
    trace = timeline(directory, entry, candidates)
    main = [next_request(seq, PRIMARY_NOTE, trace, network, tracked) for seq in trace["primary"]]
    valid = [s for s in register if s["valid"]]
    covered = [s for s in valid if s["record"]["covered"]]
    final = entry.get("behavior_pair") or {}
    signals, seen = [], set()
    for i, item in enumerate(candidates):
        key = item["script"], item["patch"]
        if not item["found"] or key in seen:
            continue
        seen.add(key)
        signals.append(follow_up(item, candidates[i + 1:], trace, network, tracked))
    # 两次相同提示可能同属一个请求。缺少候选标识的收尾事件不允许同时绑定两个候选。
    ambiguous = {s["note_seq"] for s in signals if s["note_seq"] and
                 sum(other["note_seq"] == s["note_seq"] for other in signals) > 1}
    for s in signals:
        if s["note_seq"] in ambiguous:
            s.update(note_seq=None, next_n=None, matched=None, status=None, accepted=None,
                     reply_seq=None, write_seq=None, green_seq=None, corrected=False)
    first = valid[0]["record"] if valid else {}
    first_pair = covered[0]["record"] if covered else {}
    detected = [c for c in candidates if c["found"]]
    replied = [s for s in signals if s["reply_seq"] is not None]
    result_row = dict(
        versions=len(register), incomplete=incomplete, primary=bool(first), initial=TIMES.get(first.get("timing")),
        first_pair=bool(first.get("covered")), early=before_change(first.get("timing")),
        covered=bool(covered), early_pair=before_change(first_pair.get("timing")),
        pair_timing=TIMES.get(first_pair.get("timing")), kind=KINDS.get(covered[0]["spec"]["kind"]) if covered else None,
        evaluated=any(c["observed"] for c in candidates), detected=bool(signals), incidents=len(signals),
        detected_kind="、".join(sorted({KINDS[c["kind"]] for c in detected})),
        early_detection=any_confirmed([before_change(c["timing"]) for c in detected]),
        regression=any(c["kind"] == "preserve" for c in detected),
        repair=any(c["kind"] == "repair" for c in detected),
        primary_feedback=bool(main), primary_accepted=any_confirmed([s["accepted"] for s in main]),
        feedback=any(s["note_seq"] is not None for s in signals),
        written=any_confirmed([s["write_seq"] is not None for s in replied]), reply=bool(replied),
        changed=any(s["changed"] for s in signals), green=any(s["green"] for s in signals),
        corrected=any(s["corrected"] for s in signals), removed=any(s["record"]["removed"] for s in register),
        final_primary=STATES.get(final.get("primary")), final_neighbor=STATES.get(final.get("neighbor")),
        final_reason=REASONS.get(final.get("reason")), final_timing=TIMES.get(final.get("timing")),
        final_green=final.get("primary") == final.get("neighbor") == "passed" and entry.get("status") == "verified",
        details="、".join(" / ".join("—" if s[k] is None else str(s[k])
                                  for k in ("found", "note_seq", "next_n", "status", "reply_seq", "write_seq", "green_seq"))
                         for s in signals))
    for key in ("accepted", "matched"):
        result_row[key] = any_confirmed([s[key] for s in signals])
    return result_row


def replay_status(entry, patch):
    """以最终入口 entry 与实际补丁摘要 patch 划分互斥复验结果，缺少补丁时单列为不可判断。"""
    if not patch:
        return "无补丁指纹"
    if entry.get("status") == "verified":
        return "通过"
    if entry.get("status") == "candidate_changed":
        return "补丁变更"
    candidate = entry.get("candidate") or {}
    if candidate.get("patch_sha256") != patch:
        return "未见同版回执"
    return {"error": "执行错误", "failed": "观察失败", "passed": "入口条件未满足"}.get(
        candidate.get("status"), "未见同版回执")


def project(root, row, faults):
    """在已解封 root 核验单试次脱敏行 row 的原始报告与入口，按故障题集合 faults 返回逐次机制记录。"""
    run, report = row["run"], row["report"]
    analysis.check_id(run)
    analysis.check_id(report)
    directory = root / ".runtime/pair-v1/trials" / run
    source = contents(directory / "result.json")
    require(sha(source) == row["receipt_sha256"], "回执读取期间发生变化")
    result = json.loads(source)
    folder = directory / "r/.evaluations" / report
    raw = contents(folder / "report.json", 32 << 20)
    require(sha(raw) == result["stats"]["report_sha256"], "原始报告读取期间发生变化")
    detail, = json.loads(raw)["trials"]
    entry = detail.get("entry") or {}
    patch = result["public"]["patch"]
    require((detail["run_id"], detail["case_id"], detail["strategy"]) == (run, row["case"], row["arm"])
            and detail["grade"]["status"] == result["stats"]["grade"]
            and entry.get("status") == result["stats"]["entry"]
            and detail.get("patch_sha256") == patch and row["verified"] == (entry.get("status") == "verified")
            and (not row["verified"] or entry["patch_sha256"] == entry["submitted_sha256"] == patch),
            "冻结试次、入口与送评补丁不符")
    entries = folder / "entries" / run
    require(entries.resolve() == entries, "回放根越界")
    # 采集补丁失败时，宿主可能仅报告 unverified。已冻结的双行为登记仍可独立证明自选入口适用。
    self_entry = entry.get("entry_kind") == "self" or (
        row["arm"] == "CP" and patch is None and any(entries.glob("*-baseline/pair.json")))
    active = row["arm"] == "CP" and self_entry
    require(active or "behavior_pair" not in entry, "非适用入口携带行为证据")
    outcome = replay_status(entry, patch)
    safe = {key: row[key] for key in ("case", "repeat", "arm", "run", "report", "valid", "verified",
                                      "resolved", "delivered", "verified_failed", "passed_undelivered")}
    safe.update(stratum="故障题" if row["case"] in faults else "对照题", self_entry=self_entry, replay=outcome,
                no_replay=outcome in NO_REPLAY, no_patch=patch is None,
                unverified=not row["verified"], confirmed=row["verified"] and row["valid"])
    if active:
        registers, candidates, unfinished = history(entries, entry)
        safe.update(process(directory, result, entry, registers, candidates, unfinished))
    return safe


FIELDS = {
    "case": "题号", "stratum": "题组", "repeat": "轮次", "arm": "版本", "run": "试次", "report": "评分报告",
    "valid": "可评分", "verified": "送评补丁入口通过", "resolved": "官方通过", "delivered": "正常交付",
    "unverified": "入口未通过", "replay": "送评版复验结果", "no_replay": "缺送评版复验回执",
    "verified_failed": "入口通过但官方失败", "passed_undelivered": "官方通过未交付",
    "self_entry": "自选脚本入口", "versions": "基线登记版本数", "incomplete": "未完成回放次数",
    "primary": "主例有效", "initial": "首次有效主例登记", "early": "首次有效主例在修改前",
    "first_pair": "首个有效主例含有效相邻项", "covered": "曾有效登记相邻项", "kind": "首个有效相邻项角色",
    "pair_timing": "首个有效相邻项登记", "early_pair": "首个有效相邻项在修改前",
    "evaluated": "候选两项均有判定", "detected": "主例通过时发现相邻失败", "incidents": "不同脚本补丁差异数",
    "detected_kind": "出现差异的相邻项角色", "early_detection": "发现差异的证据有修改前登记版本",
    "primary_feedback": "出现主例自身失败提示", "primary_accepted": "主例提示在紧随执行请求中且 HTTP 成功",
    "feedback": "观察到相邻失败提示", "matched": "下一请求含同句摘要", "accepted": "下一执行请求含提示且响应成功",
    "reply": "执行请求有模型响应事件", "written": "响应后有非脚本写入", "changed": "差异后有不同的配对候选补丁",
    "green": "同版脚本换补丁后转绿", "corrected": "提示响应后写入且同版转绿",
    "removed": "曾撤销相邻覆盖", "final_primary": "最终主例", "final_neighbor": "最终相邻行为",
    "final_reason": "最终原因", "final_timing": "最终版登记", "final_green": "送评时两项及入口均通过",
    "details": "回放号 / 提示事件 / 请求号 / HTTP / 响应事件 / 写入事件 / 转绿事件",
}  # 只发布固定枚举、布尔、计数及可公开编号。非适用字段留空。


def csv_text(rows):
    """按字段白名单将已核实的 rows 转为可直接打开的中文 CSV 文本，未知与无适用事件分开。"""
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(FIELDS.values())
    for row in rows:
        cells = []
        # 未登记不适用；已登记但被普通命令遮蔽、缺少请求追踪或无法确认回复时，明确标为未知。
        uncertain = {"early": row.get("primary"), "early_pair": row.get("covered"),
                     "primary_accepted": row.get("primary_feedback"),
                     **dict.fromkeys(("matched", "accepted", "written", "early_detection"), row.get("detected"))}
        for key in FIELDS:
            value = row.get(key)
            if key == "resolved" and not row["valid"]:
                value = "不可判"
            elif type(value) is bool:
                value = "是" if value else "否"
            elif value is None and uncertain.get(key):
                value = "无法判断"
            cells.append(value)
        writer.writerow(cells)
    return "\ufeff" + stream.getvalue()


def markdown(rows, stamp):
    """按启动数与有效子集分列 rows 中的对照和机制证据，返回绑定统一公告摘要 stamp 的 Markdown。"""
    lines = ["# 主例与相邻行为的机制复核", "",
             "8 道事先选定的开发题，每组每题两次。下表计试次，按同一次送评补丁核对入口与独立评分。"
             "入口未通过还包括未取得验证、过期和执行错误。漏检只在入口通过且可评分的试次中计算。", "",
             "|题组|版本|启动|自选入口|未通过入口|缺同版复验|无补丁指纹|漏检 / 可判且入口通过|官方通过|正常交付|官方通过未交付|",
             "|---|---|---|---|---|---|---|---|---|---|---|"]
    for group in ("全部", "故障题", "对照题"):
        for arm in ("C", "CP"):
            subset = [t for t in rows if t["arm"] == arm and group in {"全部", t["stratum"]}]
            counts = {k: sum(t[k] for t in subset) for k in ("self_entry", "unverified", "verified_failed",
                      "confirmed", "resolved", "delivered", "passed_undelivered", "no_replay", "no_patch")}
            ratio = f'{counts["verified_failed"]}/{counts["confirmed"]}' if counts["confirmed"] else "—"
            lines.append(f'|{group}|{arm}|{len(subset)}|{counts["self_entry"]}|{counts["unverified"]}|'
                         f'{counts["no_replay"]}|{counts["no_patch"]}|{ratio}|'
                         f'{counts["resolved"]}|{counts["delivered"]}|{counts["passed_undelivered"]}|')
    active = [t for t in rows if t["arm"] == "CP" and t["self_entry"]]
    lines += ["", "缺同版复验指有送评补丁指纹，但最终入口没有对应的候选回执，包含补丁变更使证明过期。"
              "有回执但执行错误、观察失败或不满足入口条件另记在明细中。复验变少也可能使漏检次数下降。", "",
              "## 候选组实际触发", "",
              f"CP 的 {len(active)} 次自选脚本入口适用此机制。以下各项按试次去重，同一试次可有多个登记版本或补丁。"
              "“有效相邻项”要求主例在基线失败、两处观察来源可区分、保持或修复与基线相符，且宿主已记录公开位置摘要。"
              "这些检查不能证明业务独立性或题意完整。实际完成两项比较另列。", "",
              "|题组|适用|有效主例|首登修改前 / 后 / 未知|首登即覆盖|曾有效相邻项|首个相邻项修改前 / 后 / 未知|完成两项判定|送评两项及入口均过|",
              "|---|---|---|---|---|---|---|---|---|"]
    for group in ("全部", "故障题", "对照题"):
        subset = [t for t in active if group in {"全部", t["stratum"]}]
        times = {k: " / ".join(str(sum(t[k] == label for t in subset)) for label in TIMES.values())
                 for k in ("initial", "pair_timing")}
        counts = {k: sum(t[k] for t in subset) for k in ("primary", "first_pair", "covered", "evaluated", "final_green")}
        lines.append(f'|{group}|{len(subset)}|{counts["primary"]}|{times["initial"]}|{counts["first_pair"]}|'
                     f'{counts["covered"]}|{times["pair_timing"]}|{counts["evaluated"]}|{counts["final_green"]}|')
    detected = [t for t in active if t["detected"]]
    counts = {k: sum(t[k] is True for t in detected) for k in
              ("feedback", "matched", "accepted", "reply", "written", "changed", "green", "corrected",
               "early_detection", "regression", "repair")}
    lines += ["", "首登指首次有效主例登记。遇到可能写入源码的普通命令且无可靠先后证据时，时序记为未知。"
              "最后一个版本的时序不替代首次登记。"
              f'另有 {sum(t["primary_feedback"] for t in active)} 次出现主例自身失败提示，'
              f'{sum(t["primary_accepted"] is True for t in active)} 次在紧随的执行请求中匹配且 HTTP 成功。'
              "这些提示与相邻项失败分开计算。", "",
              "## 提交前发现的相邻失败", "",
              f'有 {len(detected)} 次在主例已通过时发现相邻项失败，共 {sum(t["incidents"] for t in detected)} 组不同脚本与补丁。'
              f'其中 {counts["early_detection"]} 次有修改前登记的证据，'
              f'{sum(t["early_detection"] is None for t in detected)} 次无法判断证据是否提前登记。'
              f'{counts["regression"]} 次观察到原先通过的行为回退，{counts["repair"]} 次发现要求一并修复的行为仍失败。'
              "同一试次可能有不同角色的登记。", "",
              f'其中 {counts["feedback"]} 次能定位到工具或收尾提示，{counts["matched"]} 次在紧随的逻辑请求中匹配完整提示摘要，'
              f'{counts["accepted"]} 次同时为执行请求且 HTTP 成功。'
              f'另有 {sum(t["accepted"] is None for t in detected)} 次无法判断该传输结果。', "",
              f'{counts["reply"]} 次可继续对上模型响应事件，{counts["written"]} 次之后有成功的非复现脚本写入。'
              f'单看回放顺序，{counts["changed"]} 次出现不同补丁，{counts["green"]} 次在同一登记版本下换补丁并通过原脚本。'
              f'严格要求同一条提示、下一执行请求、模型响应、写入和同版通过回执依次出现时，共 {counts["corrected"]} 次。', "",
              "提示按同一登记和补丁核对。只匹配下一次实际请求，重连不算新请求。相同文本可能已在更早的上下文中出现。"
              "HTTP 成功不能证明模型理解或采纳，截断和报错不计正常响应。"
              "写入可能涉及辅助文件，也可能有普通命令修改未被结构化写入捕获。回放转绿不等于独立评分通过。"
              "缺少能串联的事件时，只能确认原件记录了什么。", ""]
    if detected:
        lines += ["|题号|轮次|相邻目标|下一执行请求含提示且成功|响应后写入|同版转绿|最终相邻项|官方通过|",
                  "|---|---|---|---|---|---|---|---|"]
        labels = {True: "是", False: "否", None: "无法判断"}
        for t in detected:
            grade = labels[t["resolved"]] if t["valid"] else "不可判"
            lines.append(f'|{t["case"]}|{t["repeat"]}|{t["detected_kind"]}|{labels[t["accepted"]]}|{labels[t["written"]]}|'
                         f'{labels[t["green"]]}|{t["final_neighbor"] or "—"}|{grade}|')
    lines += ["", "## 未复验、漏检与未交付", "",
              f'CP 有 {sum(t["final_green"] and t["verified_failed"] for t in active)} 次送评入口和两项观察均通过，'
              "但官方评分仍失败。以下按题号与轮次列出入口未过、入口漏检或官方通过未交付的试次。", "",
              "|题号|轮次|版本|送评版复验|最终相邻项|官方评分|正常交付|",
              "|---|---|---|---|---|---|---|"]
    for t in rows:
        if t["unverified"] or t["verified_failed"] or t["passed_undelivered"]:
            grade = "通过" if t["resolved"] else "失败" if t["valid"] else "不可判"
            lines.append(f'|{t["case"]}|{t["repeat"]}|{t["arm"]}|{t["replay"]}|{t.get("final_neighbor") or "—"}|'
                         f'{grade}|{"是" if t["delivered"] else "否"}|')
    lines += ["", "[逐次机制明细](mechanism.csv) 包含每次差异对应的回放号、事件号和逻辑请求号。"
              "空白表示不适用或没有对应记录，事件号缺失用破折号。未将命令、题面、文件内容、观察值或原始反馈写入报告。", "",
              f"公告 SHA-256　{stamp}", ""]
    return "\n".join(lines)


def write_report(root=ROOT):
    """验证 root 下全部 32 条公开记录后按序读取受限证据，原子写入两份脱敏报告，返回输出目录。"""
    stamp, trials = analysis.load_rows(root)
    rows = [project(root, t, analysis.FAULTS) for t in trials]
    files = {"mechanism.md": markdown(rows, stamp), "mechanism.csv": csv_text(rows)}
    require(sha(contents(root / "evals/pair-v1/published.json")) == stamp, "公告在分析过程中变化")
    output = root / "output/pair-v1/real"
    require(output.resolve() == output, "输出目录越界")
    output.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        path = output / name
        require(path.resolve() == path, "输出文件越界")
        with NamedTemporaryFile(dir=output, delete=False) as file:
            file.write(text.encode("utf8"))
        try:
            Path(file.name).replace(path)
        finally:
            Path(file.name).unlink(missing_ok=True)
    return output


if __name__ == "__main__":
    try:
        print("机制证据核对完成", write_report().relative_to(ROOT).as_posix())
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as error:
        raise SystemExit(f"尚未验真解封或原件异常（{type(error).__name__}）") from None
