"""封存二进制缓存或事后才核实清理的拒绝原件。保留不可评分终态，不启动模型，不删改工作树。"""

from hashlib import sha256
import json
from pathlib import Path
import sys

from filelock import FileLock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import protocol as u
from protocol import r, tp


def proof(item, folder):
    """对已终结 item 的 folder 重算实际文件指纹和所有回执，返回可复现的隔离结果；任一疑点保持暂停。"""
    import adapter as a
    from experiment import receipt
    data = folder / "artifacts"
    grade_path = data / "grade.json"
    run = folder / "r" / item["run"]
    manifest = r.read(run/"run.json")
    summary = r.read(run/"summary.json")
    execution = r.read(folder/"execution.json")
    info = r.read(folder/"intake.json")
    work = Path(manifest["task"]["workspace"])
    reason = r.read(grade_path).get("host_rejection")
    late = reason == "cleanup_unconfirmed"
    r.require(work.parent == u.HOME / "work" and work.resolve() == work and item in u.schedule()
              and folder == u.HOME/"trials"/item["run"] and str(summary["run_id"]) == item["run"]
              and reason in ("invalid_input","cleanup_unconfirmed") and not (data/"submission.json").exists()
              and not (data/"candidate.json").exists(), "非隔离范围内的拒绝")
    before = r.read(data/"baseline.json")
    catalog = tp.validate_plan(r.read(tp.PLAN))[item["case"]]
    r.require(tp.r.sha(tp.canonical(before)) == catalog["baseline_sha256"] and
              tp.r.sha(manifest["task"]["prompt"].encode()) == catalog["issue_sha256"], "原题身份不符")
    files, _ = a.public_tree(work)
    binary = []
    for name, raw in files.items():
        try:
            raw.decode()
        except UnicodeDecodeError:
            binary.append(name)
    r.require(late or binary and all(name.startswith("__pycache__/") and name.endswith(".pyc") for name in binary),
              "不能把非缓存故障按编译缓存处理")
    network = receipt(folder, execution["calls"])
    r.require(network["ok"] and network["sha"] == execution["ledger_sha"] and execution["measured"]
              and summary["usage_complete"] and summary["usage"]["total_tokens"] == execution["tokens"]
              and summary["model_turns"] == network["wire"] == execution["calls"] <= 60
              and summary["tool_calls"] == execution["tools"] <= 40 and summary["execution_status"] == execution["execution"]
              and summary["cleanup_status"] == execution["cleanup"]
              and (execution["cleanup"] in ("complete","not_needed") if not late else
                   execution["cleanup"]=="unknown" and summary["execution_status"]=="failed"
                   and summary["stop_reason"]=="cleanup_unconfirmed"), "终态或用量不完整")
    if item["arm"] == "B":
        r.require(receipt(folder/"intake",1)["ok"] and info["intake_sha"] == r.digest(folder/"intake/requests.jsonl"),
                  "未确认的工单理解")
    pending = []
    for path in (data / "commands").glob("ah-ticket-*.json"):
        if not path.name.endswith(".removed.json"):
            receipt = path.with_suffix(".removed.json")
            if not receipt.exists():
                pending.append(path)
            else:
                r.require(r.read(receipt)=={"removed":path.stem}, "清理回执不符")
    r.require(len(pending)==int(late), "未确认回执数不符")
    if late:
        check = r.read(data/"late-cleanup.json")
        r.require(check["name"]==pending[0].stem and check["source"]==r.digest(pending[0])
                  and check["run"]==item["run"] and check["listed"] is False and check["missing"] is True
                  and check["original"]=="unknown", "事后核实证据缺失")
    events = [json.loads(line) for line in (run/"events.jsonl").read_bytes().splitlines()]
    r.require(events[-1]["type"] == "run_finished", "执行未结束")
    raw_hashes = {name:sha256(raw).hexdigest() for name,raw in sorted(files.items())}
    changed = sorted(name for name in set(files)|set(before) if files.get(name) != (before[name].encode() if name in before else None))
    doc = dict(run=item["run"], content=raw_hashes, binary=sorted(binary), events=r.digest(run/"events.jsonl"),
               summary=r.digest(run/"summary.json"), manifest=r.digest(run/"run.json"), grade=r.digest(grade_path))
    if late:
        doc["late_cleanup"] = r.digest(data/"late-cleanup.json")
    sha = r.put(data/"quarantine.json", doc)
    # 采用原事件时钟，不把人工核验的等待时间算成推理或评分开销。
    start = r.read(folder/"started.json")["at"]
    first = (run/"run.json").stat().st_mtime
    last = (run/"summary.json").stat().st_mtime
    return dict(**item, **info, **execution, changed=changed, candidate_sha256=None, patch_sha256=None,
                public="blocked", reason=reason, checks={}, valid=False, correct=False, delivered=False,
                gate=False, supported=False, automatic=False, simulation=False, grade_sha=doc["grade"],
                public_sha=None, quarantine_sha=sha, elapsed=max(0,last-first), preparation=max(0,first-start),
                grading=max(0,grade_path.stat().st_mtime-last))


def recorded(folder, row):
    """检查 folder 的 row 是否是已有身份证据的不可评分终态，绝不将其改为有效评分或成功。"""
    data = folder / "artifacts"
    cert = data/"quarantine.json"
    reason = row.get("reason")
    return (row.get("valid") is False and reason in ("invalid_input","cleanup_unconfirmed")
            and not any(row[k] for k in ("delivered","correct","supported","automatic","gate"))
            and row.get("quarantine_sha") and r.digest(cert)==row["quarantine_sha"]
            and r.read(cert)["run"] == row["run"] and r.digest(data/"grade.json") == row["grade_sha"]
            and r.read(data/"grade.json") == {"host_rejection":reason}
            and (reason!="cleanup_unconfirmed" or
                 r.read(cert).get("late_cleanup")==r.digest(data/"late-cleanup.json")))


def close(item, folder):
    """为 item 写入不可评分的终态至专属 folder，不更改原候选和请求，返回结果行。"""
    row = proof(item, folder)
    r.require(recorded(folder,row), "无效隔离凭证")
    r.put(folder/"result.json", row)
    return row


if __name__ == "__main__":
    import seal
    with FileLock(str(u.HOME/"dispatch.lock"),timeout=0):
        plan = seal.load()
        index = int(sys.argv[1])
        item = plan["slots"][index]
        folder = u.HOME/"trials"/item["run"]
        r.require(u.STOP.exists() and not (folder/"result.json").exists(), "非待核验槽位")
        u.mount(item["arm"],plan["current"])
        row = close(item, folder)
        r.require(not any((u.HOME/"trials"/v["run"]).exists() for v in plan["slots"][index+1:]),
                  "存在其他未核验槽位")
        u.STOP.rename(folder/"reviewed.pause")
        print("quarantined", index, row["wire"], row["valid"], row["delivered"])

