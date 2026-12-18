"""独立工单的证据封装、判分校验和工作台投影。评分发生在模型运行终结之后。"""

from collections import Counter
from difflib import unified_diff
import json
from pathlib import Path
import sys
import time
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry as r
import ticket_prepare as tp


def changes(baseline, files):
    """返回 baseline 到完整 files 的统一差异字节，含增删、末尾换行和未授权文件，空改动为零字节。"""
    parts = []
    for name in sorted(baseline.keys() | files.keys()):
        if baseline.get(name) == files.get(name):
            continue
        left, right = "a/" + name, "b/" + name
        parts.append(f"diff --git {left} {right}\n")
        if name not in baseline:
            parts.append("new file mode 100644\n")
            left = "/dev/null"
        if name not in files:
            parts.append("deleted file mode 100644\n")
            right = "/dev/null"
        for line in unified_diff(baseline.get(name, "").splitlines(True), files.get(name, "").splitlines(True),
                                 fromfile=left, tofile=right):
            parts.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(parts).encode()


def freeze(directory, baseline, files):
    """保存 directory 中的完整 files 和相对 baseline 的补丁，返回两个独立摘要。越界时不截断。"""
    payload = tp.canonical({"files": files})
    r.require(len(payload) <= tp.MAX_BYTES, "送评候选过大")
    patch = changes(baseline, files)
    for name, content in (("candidate.json", payload), ("candidate.patch", patch)):
        with (directory / name).open("xb") as output:
            output.write(content)
    return dict(candidate_sha256=r.sha(tp.canonical(files)), patch_sha256=r.sha(patch))


def check_files(directory, fingerprints, catalog):
    """从 directory 重新核验封存的 fingerprints、公开基线 catalog 和补丁，返回唯一可送评的原始字节。"""
    payload = (directory / "candidate.json").read_bytes()
    files = json.loads(payload)["files"]
    base = r.read(directory / "baseline.json")
    r.require(tp.canonical({"files": files}) == payload and len(payload) <= tp.MAX_BYTES
              and r.sha(tp.canonical(base)) == catalog["baseline_sha256"]
              and r.sha(tp.canonical(files)) == fingerprints["candidate_sha256"]
              and r.sha(changes(base, files)) == r.digest(directory / "candidate.patch") == fingerprints["patch_sha256"],
              "送评候选或补丁变化")
    return payload


def score(directory, plan, key, fingerprints):
    """对以 plan 和 key 定位、经 fingerprints 复核的固定提交评分一次，返回原始回执及耗时，绝不请求模型。"""
    payload = check_files(directory, fingerprints, tp.validate_plan(plan)[key])
    started = time.monotonic()
    code, receipt = tp.interface("grade", key, "--image", plan["image"], payload=payload)
    return dict(code=code, receipt=receipt, seconds=time.monotonic() - started, **fingerprints)


def evaluate_grade(grade, plan, key, fingerprints):
    """依 plan 中 key 对应环境核验 grade 和提交 fingerprints，返回是否可判、是否通过及统计状态。"""
    receipt = grade["receipt"]
    reason = receipt["reason"]
    passed = reason == "passed"
    scorable = reason in ("passed", "regression", "target", "no_changes", "out_of_scope")
    r.require((scorable or reason in ("invalid_input", "execution", "infrastructure", "integrity", "preflight_failed"))
              and all(grade[k] == v for k, v in fingerprints.items())
              and receipt["scorable"] is scorable and receipt["passed"] is passed
              and grade["code"] == (0 if scorable else 2), "评分结论冲突")
    identity = dict(schema=tp.SCHEMA, suite_sha256=tp.SUITE, ticket_id=key, image=plan["image"],
                    candidate_sha256=fingerprints["candidate_sha256"])
    r.require(all(receipt.get(k) == v for k, v in identity.items() if passed or k in receipt)
              and (not scorable or (receipt.get("schema"), receipt.get("suite_sha256")) == (tp.SCHEMA, tp.SUITE)),
              "验收身份与候选不一致")
    checks = receipt["checks"]
    if checks or passed:
        r.require(set(checks) == {"smoke", "regression", "target"}
                  and all(type(c["passed"]) is int and type(c["total"]) is int and 0 <= c["passed"] <= c["total"]
                          for c in checks.values()), "验收计数无效")
    if passed:
        r.require(fingerprints["patch_sha256"] != r.sha(b"") and
                  fingerprints["candidate_sha256"] != tp.validate_plan(plan)[key]["baseline_sha256"]
                  and all(c["total"] == c["passed"] > 0 for c in checks.values()), "空补丁或部分通过不能记成功")
    status = ("passed" if passed else "failed" if scorable else
              "unscorable" if reason == "execution" else "infrastructure_error")
    return scorable, passed, status


def collect_ticket(item, slot, worker, net):
    """从 item 的 slot 原件与 worker、net 身份交叉核验，返回沿用公共驱动字段的脱敏结果。"""
    import receipts

    plan = r.read(tp.PLAN)
    key, run = item["case"], slot / "r" / item["run"]
    catalog = tp.validate_plan(plan)[key]
    directory = slot / "r/.evaluations" / worker["id"]
    report = r.read(directory / "report.json")
    row, = report["trials"]
    execution = r.read(directory / "execution.json")
    manifest, summary = r.read(run / "run.json"), r.read(run / "summary.json")
    cfg = manifest["config"]
    log = list(receipts.events(run / "events.jsonl"))
    r.require(report["id"] == worker["id"] and report["certificate"] == r.digest(tp.PLAN)
              and report["slot"] == item and report["catalog"] == catalog
              and (row["run_id"], row["case_id"], row["strategy"]) == (item["run"], key, item["arm"])
              and execution == {k: v for k, v in row.items() if k not in ("submission", "grading_seconds")}
              and report["image"] == plan["image"] and manifest["run_id"] == summary["run_id"] == item["run"]
              and r.sha(manifest["task"]["prompt"].encode()) == catalog["issue_sha256"]
              and report["events_sha256"] == r.digest(run / "events.jsonl")
              and report["manifest_sha256"] == r.digest(run / "run.json")
              and log[-1]["type"] == "run_finished" and log[-1]["payload"]["result"] == summary,
              "运行原件、工单或预检证书漂移")
    r.require(cfg["provider"] == "custom-ecnu" and cfg["requested_model"] == r.MODEL and cfg["tools"] == tp.TOOLS
              and not cfg["memory"]["capture"] and not cfg["memory"]["use"]
              and all(cfg["limits"][k] == v for k, v in r.LIMITS.items())
              and cfg["context"]["max_input_bytes"] == 262144 and cfg["context"]["compression"] == "hybrid"
              and cfg["context"]["budget_projection"] and cfg["context"]["root_handoff"]
              and row["executor"] == "agent_harness" and row["context_policy"] == tp.CONTEXT
              and row["http_attempts"] == net["calls"] and row["connect_retries"] == net["reconnects"]
              and row["model_calls"] == summary["model_turns"] <= r.LIMITS["max_model_turns"]
              and row["tool_calls"] <= r.LIMITS["max_tool_calls"]
              and row["known_tokens"] == summary["usage"]["total_tokens"]
              and all(row[k] == summary[k] for k in ("tool_calls", "usage_complete", "http_attempts",
                                                   "connect_retries", "execution_status", "stop_reason")),
              "工单运行配置、终态或计量异常")
    records = list((directory / "commands").glob("ah-ticket-*.json"))
    r.require(report["commands"] == {p.name: r.digest(p) for p in records}, "命令登记或清理回执缺失")
    for record in records:
        if record.name.endswith(".removed.json"):
            continue
        name = record.stem
        r.require(r.read(record) == {"name": name, "image": plan["image"]}
                  and r.read(record.with_suffix(".removed.json")) == {"removed": name}, "容器清理未确认")
    fingerprints = row["submission"]
    grade = r.read(directory / "grade.json")
    r.require(report["grade_sha256"] == r.digest(directory / "grade.json"), "评分原件变化")
    if fingerprints:
        r.require(fingerprints == r.read(directory / "submission.json"), "送评摘要与原件不符")
        check_files(directory, fingerprints, catalog)
        valid, solved, status = evaluate_grade(grade, plan, key, fingerprints)
        reason, checks = grade["receipt"]["reason"], grade["receipt"]["checks"]
    else:
        reason, checks = grade["host_rejection"], {}
        r.require(reason in ("invalid_input", "infrastructure", "cleanup_unconfirmed"), "未知送评状态")
        valid, solved = False, False
        status = "unscorable" if reason == "invalid_input" else "infrastructure_error"
    r.require(summary["cleanup_status"] in ("complete", "not_needed"), "工具回收未确认")
    usage, repeated, stats = receipts.observations(directory, run, row)
    stats.update(receipts.read_coverage(log))
    stop = row["stop_reason"] or row["execution_status"]
    public = receipts.Trial(batch=item["batch"], case=key, arm=item["arm"], repeat=item["repeat"],
        report=worker["id"], calls=net["calls"], reconnects=net["reconnects"], stop=stop, valid=valid,
        resolved=solved, delivered=solved and row["execution_status"] == "completed", verified=None,
        responses=stats.pop("models"), patch=fingerprints.get("patch_sha256"), tools=row["tool_calls"],
        rereads=repeated, seconds=round(row["agent_seconds"], 3), **receipts.metering(usage, row, net))
    stats.update({kind: [c["passed"], c["total"]] for kind, c in checks.items()})
    stats.update(status=row["execution_status"], grade=status, grade_reason=reason, entry=None,
                 category=catalog["category"], candidate_sha256=fingerprints.get("candidate_sha256"),
                 tool_exhausted=stop == "max_tool_calls", model_turns=row["model_calls"], host_stop=report["stop_reason"],
                 input_tokens=sum(u["prompt_tokens"] for u in usage) if public.complete else None,
                 output_tokens=sum(u["completion_tokens"] for u in usage) if public.complete else None,
                 first_write_turn=(row.get("first_write") or {}).get("model_turn"),
                 context_actions=dict(Counter(row["context_actions"])), model_seconds=row["model_seconds"],
                 tool_seconds=row["tool_seconds"], preparation_seconds=row["preparation_seconds"],
                 grading_seconds=row["grading_seconds"], raw_mode=report["mode"], source=worker["snapshot"],
                 triggered_mechanisms=[1] if net.get("coverage_pages") else [],
                 report_sha256=r.digest(directory / "report.json"))
    return dict(run=item["run"], public=public.model_dump(), stats=stats, net=net)


def rescore(run):
    """按已人工确认的评分环境故障重评 run 一次，返回新回执路径。仅允许暂停期间原样重评，不写首评或公告。"""
    from batches import load_batch, SAFETY

    r.require(str(UUID(run)) == run and SAFETY.is_file(), "必须在安全暂停期间选择原试次")
    batch = load_batch("tickets")
    item, = [v for v in batch["slots"] if v["run"] == run]
    slot = r.TRIALS / run
    first = r.read(slot / "result.json")
    worker = r.read(slot / "worker.json")
    r.require(first["run"] == worker["run"] == run and str(UUID(worker["id"])) == worker["id"]
              and worker["snapshot"] == batch["digests"][item["arm"]]
              and first["stats"]["grade_reason"] == "infrastructure", "只允许原评分环境故障恢复")
    directory = slot / "r/.evaluations" / worker["id"]
    path = directory / "regrade.json"
    report = r.read(directory / "report.json")
    grade = r.read(directory / "grade.json")
    proposal = r.read(directory / "submission.json")
    plan = r.read(tp.PLAN)
    r.require(not path.exists() and directory.resolve() == directory and report["slot"] == item
              and report["certificate"] == r.digest(tp.PLAN)
              and r.digest(directory / "report.json") == first["stats"]["report_sha256"]
              and r.digest(directory / "grade.json") == report["grade_sha256"]
              and grade["receipt"]["reason"] == "infrastructure"
              and proposal["patch_sha256"] == first["public"]["patch"]
              and proposal["candidate_sha256"] == first["stats"]["candidate_sha256"],
              "已有恢复回执或原件不匹配")
    evaluate_grade(grade, plan, item["case"], proposal)
    recovered = score(directory, plan, item["case"], proposal)
    r.store(path, dict(original_sha256=report["grade_sha256"], regrade=recovered))
    evaluate_grade(recovered, plan, item["case"], proposal)
    return path


if __name__ == "__main__":
    import argparse
    from filelock import FileLock

    parser = argparse.ArgumentParser(description="仅独立评分环境故障可重评同一候选，不发起推理。")
    parser.add_argument("--confirmed-infrastructure", required=True, metavar="RUN_ID")
    args = parser.parse_args()
    with FileLock(str(r.HOME / "dispatch.lock"), timeout=0):
        rescore(args.confirmed_infrastructure)
        print("保存工单重评回执，原评分和公告未改动。")
