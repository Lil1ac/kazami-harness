"""将单试次传输证据、工具轨迹和独立评分交叉核对，只向工作台提供无正文的受限字段。"""

from collections import Counter
from datetime import datetime
import json
import re
import sys

import registry as r

# 仅在分析进程读取工作台契约。执行器子进程绝不导入工作区产品代码。
sys.path.insert(0, str(r.ROOT / "src"))
sys.path.insert(0, str(r.ROOT / "evals/versions"))
from paired_results import observations
from agent_harness.providers.usage import cache_counts
from agent_harness.evaluation.study_versions import Trial


def events(path):
    """逐行读取完整事件文件 path，损坏时禁止推测丢失的请求。"""
    with path.open(encoding="utf8") as stream:
        for line in stream:
            yield json.loads(line)


def network(slot):
    """核对 slot 的调用序号、对端 TLS 证据和重连上限，返回本地计量汇总。"""
    log = list(events(slot / "requests.jsonl"))
    starts = [x["n"] for x in log if x.get("started")]
    headers = [x for x in log if "status" in x]
    retries = Counter(x["n"] for x in log if "retry" in x)
    r.require(1 <= len(starts) <= 60 and starts == list(range(1, len(starts) + 1))
              and all(x["model"] == r.MODEL and x["size"] > 0 for x in log if "started" in x),
              "生成请求账本异常")
    r.require([x["n"] for x in headers] in (starts, starts[:-1])
              and all(re.fullmatch("[0-9a-f]{64}", x["peer"]) for x in headers)
              and set(retries) <= set(starts) and max(retries.values(), default=0) <= 2,
              "未确认的 HTTP 回执或重连")
    coverage = {key: value for x in log for key, value in x.get("coverage", {}).items()}
    return dict(calls=len(starts), statuses=[x["status"] for x in headers], reconnects=sum(retries.values()),
                coverage_pages=len(coverage), coverage_full=sum(coverage.values()),
                request_sha256=r.digest(slot / "requests.jsonl"), transport="https_counted")


def read_coverage(log):
    """按 log 中真实成功读取的文件版本、路径和页范围，返回读入字节与已覆盖部分（含部分重叠）。"""
    seen = {}
    read_bytes = duplicate_bytes = 0
    for line in log:
        if line["type"] != "tool_result" or line["payload"].get("name") != "read_file":
            continue
        result = line["payload"]["result"]
        data = result.get("data") or {}
        start, length = data.get("offset"), data.get("bytes_read")
        if not result["ok"] or not data.get("sha256") or not data.get("path") or type(start) is not int or type(length) is not int or length <= 0:
            continue
        end = start + length
        read_bytes += length
        chunks = seen.setdefault((data["path"], data["sha256"]), [])
        cursor = start
        for left, right in sorted(chunks):
            duplicate_bytes += max(0, min(end, right) - max(left, cursor))
            cursor = max(cursor, right)
        chunks.append((start, end))
    return dict(read_bytes=read_bytes, duplicate_bytes=duplicate_bytes)


def reproductions(log):
    """按 log 中实际执行的基线复现命令，统计观察到预期缺陷和无效调用；候选复验与额度拒绝不混入。"""
    commands = set()
    valid = invalid = 0
    first = None
    for event in log:
        p = event["payload"]
        if event["type"] == "assistant_message":
            for call in p["message"].get("tool_calls") or []:
                fn = call.get("function") or {}
                if fn.get("name") != "run_command":
                    continue
                try:
                    args = json.loads(fn["arguments"])
                except (KeyError, TypeError, ValueError):
                    continue
                argv = args.get("argv") if isinstance(args, dict) else None
                if isinstance(argv, list) and argv[:1] == ["harness-reproduce"]:
                    commands.add(call["id"])
        if event["type"] != "tool_result" or p["call_id"] not in commands:
            continue
        result = p["result"]
        if (result.get("error") or {}).get("code") == "skipped_limit":
            continue
        fact = result.get("data") or {}
        baseline = fact.get("baseline") or {}
        if result.get("ok") and baseline.get("status") == "failed" and not fact.get("next_action"):
            valid += 1
            first = first or event["seq"]
        else:
            invalid += 1
    return dict(invalid_reproductions=invalid, valid_reproductions=valid, first_reproduction_seq=first)


def case_feedback(log):
    """从 log 的工具回执读取执行器报出的场景计数和诊断次数，只供消融分析，不参与评分。"""
    counts = Counter()
    for event in log:
        if event["type"] != "tool_result" or event["payload"]["name"] != "run_command":
            continue
        data = event["payload"]["result"].get("data") or {}
        # 候选回执会捎带冻结基线。只检查当前执行侧，不能把旧的基线输出算作又执行了一遍。
        recorded = data.get("candidate") or data.get("baseline") or {}
        hit = re.search(r"^HARNESS_CASES ([1-9]\d{0,5})$", recorded.get("output", ""), re.MULTILINE)
        if hit:
            counts["case_observations"] += 1
            counts["multi_case_observations"] += int(int(hit.group(1)) > 1)
        if (recorded.get("next_action") or "").startswith(("复现脚本", "复验场景或预期", "复验入口与基线")):
            counts["case_diagnostics"] += 1
    return dict(counts)


def metering(usage, row, net):
    """从逐次 usage、执行记录 row 和 net 生成用量汇总；用量不全仅保留已知下限。"""
    known = [u for u in usage if u and type(u.get("total_tokens")) is int]
    complete = row["usage_complete"]
    if complete:
        r.require(len(known) == net["calls"] and net["statuses"] == [200] * len(known)
                  and sum(u["total_tokens"] for u in known) == row["known_tokens"], "完整用量交叉核验失败")
    counts = [cache_counts(u) for u in known]
    cache = bool(complete and counts and None not in counts)
    return dict(complete=complete, tokens=row["known_tokens"],
                peak=max(u["prompt_tokens"] for u in known) if complete else None,
                cached=sum(x[0] for x in counts) if cache else None,
                uncached=sum(x[1] for x in counts) if cache else None)


def native_responses(messages):
    """按原生 messages 顺序读取已返回的生成。格式错误由 mini 保存于用户侧中断，不能遗漏或补造。"""
    replies = []
    for message in messages:
        extra = message.get("extra") or {}
        payload = extra.get("response")
        if payload is None:
            continue
        r.require(message.get("role") == "assistant" or
                  (message.get("role") == "user" and extra.get("interrupt_type") == "FormatError"),
                  "未知的原生响应载体")
        replies.append(payload)
    return replies


def check_interruption(item, spec, row, net):
    """仅核验已封存的并发停机。item、spec 为登记，row 为执行器原件，net 仅追加未发出次数。

    两路证据、事件时序或计数有一项不符就拒绝收录。保留原始终态、用量完整性和独立评分。
    """
    import batches as b

    r.require(item["batch"] == "dev3" and spec == r.read(b.spec_path("dev3")), "意外的请求数差异")
    incident = b.amendment_for("dev3")["incident"]
    r.require(r.sha(json.dumps(incident, sort_keys=True).encode())
              == "a3452a3b6e94becd23c474bcb4c73f13c05f16ee44d2416a62335988f16c77ba",
              "中断证据已变化")
    blocked, trigger = incident["blocked"], incident["trigger"]
    peer, = [s for s in spec["slots"] if s["run"] == trigger]
    r.require(item in spec["slots"] and item["run"] == blocked and item["arm"] != peer["arm"]
              and all(item[k] == peer[k] for k in ("case", "batch", "repeat"))
              and row["http_attempts"] == row["model_calls"] == net["calls"] + 1
              and row["stop_reason"] == "internal_error" and not row["usage_complete"]
              and net["statuses"] == [200] * net["calls"], "非登记的并发中断")
    for uid in (blocked, trigger):
        slot = r.TRIALS / uid
        worker = slot / "worker.json"
        report = slot / "r/.evaluations" / r.read(worker)["id"] / "report.json"
        r.require(incident["artifacts"][uid] == dict(worker=r.digest(worker), report=r.digest(report),
                  ledger=r.digest(slot / "requests.jsonl"), events=r.digest(slot / "r" / uid / "events.jsonl")),
                  "并发中断原件变化")
    refusal = list(events(r.TRIALS / trigger / "requests.jsonl"))[-1]
    log = list(events(r.TRIALS / blocked / "r" / blocked / "events.jsonl"))
    attempts = [i for i, e in enumerate(log) if e["type"] == "model_http_attempt"]
    attempt, failure = log[attempts[-1]:attempts[-1] + 2]
    r.require(refusal.get("status") == 401 and len(attempts) == row["http_attempts"]
              and attempt["payload"]["model_turn"] == row["model_calls"]
              and failure["type"] == "runtime_error" and failure["payload"]["error_type"] == "ValueError"
              and refusal["at"] <= incident["pause_created"] <= datetime.fromisoformat(attempt["time_utc"]).timestamp()
              <= datetime.fromisoformat(failure["time_utc"]).timestamp(), "并发停机时序不符")
    net["blocked_before_send"] = 1  # 发生在宿主发单前，不增加实发量，也不把缺失用量补为零。


def collect(item, spec):
    """按冻结记录 item 和 spec 复核已执行试次，返回不含题面、代码和模型正文的完整回执。"""
    import materials

    slot = r.TRIALS / item["run"]
    worker = r.read(slot / "worker.json")
    net = network(slot)
    name = spec["sources"][item["arm"]]
    r.require(worker["run"] == item["run"] and worker["snapshot"] == spec["digests"][name]
              and worker["calls"] == net["calls"] and worker["reconnects"] == net["reconnects"],
              "执行器和传输身份不匹配")
    if item["batch"] == "tickets":
        from ticket_receipts import collect_ticket
        return collect_ticket(item, slot, worker, net)
    key = item["case"]
    directory = slot / "r/.evaluations" / worker["id"]
    report = r.read(directory / "report.json")
    cfg = r.read(directory / "protocol.json")["config"]
    env, _ = materials.material(key)
    r.require(report["id"] == worker["id"] and report["environments"] == {key: env}
              and cfg["requested_model"] == r.MODEL and cfg["provider"] == "custom-ecnu"
              and not cfg["memory"]["capture"] and not cfg["memory"]["use"]
              and all(cfg["limits"][k] == v for k, v in r.LIMITS.items()), "模型、环境或限额不符")
    pre, = report["preflight"]
    r.require(pre["baseline_valid"] and pre["reference"]["status"] == "passed" and pre["workspace_verified"]
              and r.digest(materials.preflight_folder(key) / "preflight-certificate.json")
              == r.read(slot / "progress.json")["certificate"], "预检证据缺失")
    row, = report["trials"]
    run = slot / "r" / item["run"]
    mini = item["arm"] == "M"
    if row["http_attempts"] != net["calls"]:
        check_interruption(item, spec, row, net)
    r.require((row["case_id"], row["strategy"], row["run_id"]) == (key, item["arm"], item["run"])
              and (row["executor"] == "mini_swe_agent") == mini
              and row["http_attempts"] == net["calls"] + net.get("blocked_before_send", 0)
              and row["connect_retries"] == net["reconnects"],
              "运行号、执行器或调用数不符")
    grade = row["grade"]
    if mini:
        summary = r.read(directory / (item["run"] + ".trajectory.json"))["harness_receipt"]
    else:
        summary = r.read(run / "summary.json")
    r.require(summary["cleanup_status"] in ("complete", "not_needed")
              and "cleanup_unconfirmed" not in (grade.get("reason"), row.get("stop_reason"), report.get("stop_reason")),
              "未确认试次清理")
    patch = directory / (item["run"] + ".patch")
    grades = directory / "grades" / item["run"]
    if row.get("patch_available"):
        r.require(r.digest(patch) == row["patch_sha256"], "最终补丁指纹变化")
    official = grade.get("official")
    valid = bool(grade["status"] in ("passed", "failed") and official is not None)
    if valid:
        r.require(official == r.read(grades / "official.json")
                  and r.digest(grades / "candidate.patch") == r.digest(patch)
                  and bool(official["resolved"]) == (grade["status"] == "passed"), "独立验收不一致")
    solved = valid and grade["status"] == "passed"
    entry = row.get("entry") or {}
    verified = None if mini else entry.get("status") == "verified"
    if verified:
        r.require(entry["submitted_sha256"] == entry["patch_sha256"] == row["patch_sha256"], "入口复验已失效")
    if not mini:
        usage, repeated, stats = observations(directory, run, row)
        stats.update(read_coverage(events(run / "events.jsonl")))
        stats.update(reproductions(events(run / "events.jsonl")))
        stats["triggered_mechanisms"] = [1] if net["coverage_pages"] else []
        feedback = case_feedback(events(run / "events.jsonl"))
        if feedback:
            stats.update(feedback)
            stats["triggered_mechanisms"].append(2)
        # 以实际注入历史的宿主反馈为准，不能仅凭候选编号或达到阈值宣称机制曾触发。
        notices = [e["payload"]["message"]["content"] for e in events(run / "events.jsonl")
                   if e["type"] == "pipeline_feedback" and
                   "交付预算检查" in e["payload"].get("message", {}).get("content", "")]
        if notices:
            stats.update(delivery_notices=len(notices), protected_batches=sum("整批" in m for m in notices))
            stats["triggered_mechanisms"].append(3)
    else:
        trajectory = directory / (item["run"] + ".trajectory.json")
        r.require(r.digest(trajectory) == row["trajectory_sha256"], "原生轨迹不符")
        replies = native_responses(r.read(trajectory)["messages"])
        usage, repeated = [m.get("usage") for m in replies], None
        stats = dict(models=dict(Counter(m["model"] for m in replies if m.get("model"))),
                     fingerprint_count=sum(bool(m.get("system_fingerprint")) for m in replies))
    stop = row.get("stop_reason") or row["execution_status"]
    public = Trial(batch=item["batch"], case=key, arm=item["arm"], repeat=item["repeat"], report=report["id"],
        calls=net["calls"], reconnects=net["reconnects"], stop=stop, valid=valid, resolved=solved,
        delivered=solved and row["execution_status"] == "completed", verified=verified,
        responses=stats.pop("models"), patch=row.get("patch_sha256"), tools=row["tool_calls"],
        rereads=repeated, seconds=round(row["agent_seconds"], 3), **metering(usage, row, net))
    if official:
        for kind, label in (("FAIL_TO_PASS", "target"), ("PASS_TO_PASS", "regression")):
            group = official["tests_status"][kind]
            stats[label] = [len(group["success"]), len(group["success"]) + len(group["failure"])]
    stats.update(status=row["execution_status"], grade=grade["status"], grade_reason=grade.get("reason"),
                 tool_exhausted=stop == "max_tool_calls", model_turns=row["model_calls"], host_stop=report.get("stop_reason"),
                 input_tokens=sum(u["prompt_tokens"] for u in usage) if public.complete else None,
                 output_tokens=sum(u["completion_tokens"] for u in usage) if public.complete else None,
                 first_write_turn=(row.get("first_write") or {}).get("model_turn"),
                 entry=entry.get("status"), context_actions=dict(Counter(row["context_actions"])),
                 model_seconds=row.get("model_seconds"), tool_seconds=row.get("tool_seconds"),
                 preparation_seconds=row["preparation_seconds"], grading_seconds=row["grading_seconds"],
                 raw_mode=report["mode"], source=worker["snapshot"], report_sha256=r.digest(directory / "report.json"))
    return dict(run=item["run"], public=public.model_dump(), stats=stats, net=net)
