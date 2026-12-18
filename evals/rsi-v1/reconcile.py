"""只恢复已确认没有任何模型请求的环境准备中断，保留原始证据与签发顺序。"""

from pathlib import Path
import sys
from filelock import FileLock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import roster as r
import freeze as f
import isolated


def preflight_only(stage):
    """在调度器停机时核验 stage 的全部账本；仅零请求且有环境错误证明的槽位可解除暂停。"""
    stop = r.HOME / "safety.pause"
    r.require(stop.is_file() and not (r.HOME / "frozen.pause").exists(), "不是准备阶段待核查暂停")
    failures = []
    for index, item in enumerate(f.load(stage)["slots"]):
        folder = r.HOME / "trials" / item["run"]
        result = folder / "result.json"
        if result.exists():
            data = r.read(result)
            r.require(data["measured"] and data["valid"] and data["ledger_sha"] == r.digest(folder/"requests.jsonl")
                      and all(data[k] == v for k,v in item.items()), "存在未核准完成的试次")
            continue
        r.require(not (folder/"requests.jsonl").exists(), "有未确认的模型发单记录")
        if not (folder/"started.json").exists():
            continue
        root = isolated.run_root(stage, index)
        receipt = r.read(folder / "progress.json")
        path = root / ".evaluations" / receipt["report"] / "report.json"
        rep = r.read(path)
        r.require(rep["state"] == "stopped" and rep["stop_reason"] == "preflight_environment"
                  and rep["preflight_error"]["case_id"] == item["case"] and not rep["trials"]
                  and rep.get("active_trial") is None and not (root / item["run"]).exists(),
                  "非已确认的环境准备异常")
        original = dict(stage=stage, index=index, slot=item, previous=r.read(folder/"started.json"),
                        receipt=receipt, report=r.digest(path), error=rep["preflight_error"], requests=0)
        r.put(r.HOME / "recovery" / (receipt["report"] + ".json"), original)
        failures.append((index, receipt["report"]))
    r.require(failures, "没有未发单的准备失败")
    destination = r.HOME / "recovery" / (failures[0][1] + ".pause")
    r.require(not destination.exists(), "该故障已经核验过")
    stop.rename(destination)
    print("reconciled", stage, failures)


if __name__ == "__main__":
    with FileLock(str(r.HOME / "dispatch.lock"), timeout=0):
        preflight_only(sys.argv[1])

