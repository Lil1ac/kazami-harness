"""Docker 不可用时封存原候选，恢复后仅运行冻结评分器；离线复核不产生模型请求。"""

from pathlib import Path
import runpy
import subprocess
import sys

from filelock import FileLock
from agent_harness.evaluation.campaign_budget import atomic_json
from agent_harness.storage.runs import RunStore

study = runpy.run_path(str(Path(__file__).with_name("run.py")))
OUT, BASE, old = study["OUT"], study["BASE"], study["old"]
docker_grade = old.grade  # 保留原冻结评分函数，以便单独复核。


def defer(case: dict, workspace: Path, folder: Path, batch: Path) -> dict:
    """登记原候选文件哈希和已有 Docker 错误；返回待评分状态，禁止把待评分记录当成成功。"""
    score = folder / "score.json"
    receipt = folder / "pending-grade.json"
    if not receipt.exists():
        atomic_json(receipt, {"case": case["id"], "candidate": old.inventory(workspace),
                              "previous": old.read_json(score) if score.exists() else None})
    return {"status": "pending_offline"}


def grade_if_ready(case: dict, workspace: Path, folder: Path, batch: Path) -> dict:
    """在引擎重新就绪后恢复同镜像逐题评分；引擎无响应时只封存候选，待评状态不算交付。"""
    try:
        probe = subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"], timeout=5,
                               capture_output=True)
    except (OSError, subprocess.TimeoutExpired):
        return defer(case, workspace, folder, batch)
    if probe.returncode == 0:
        score = docker_grade(case, workspace, folder, batch)
        if score["status"] in {"passed", "failed"}:
            return score
    return defer(case, workspace, folder, batch)


def score_pending(row: dict) -> dict:
    """核验已关闭试次的全目录哈希并获取独立盲测回执，缓存结果供账本单写入者采纳。"""
    folder = OUT / "live" / row["case"] / study["LABEL"][row["arm"]]
    receipt = old.read_json(folder / "pending-grade.json")
    work = folder / "work"
    assert receipt["case"] == row["case"] and receipt["candidate"] == old.inventory(work)
    cache = folder / "recovered-grade"
    path = cache / "score.json"
    with FileLock(str(folder / "offline-grade.lock"), timeout=50):
        if path.exists() and (score := old.read_json(path))["status"] in {"passed", "failed"}:
            return score
        case = old.read_json(BASE / "checkpoints" / (row["case"] + ".json"))
        return docker_grade(case, work, cache, BASE)


def collect() -> None:
    """从账本快照读取已封账的待评目录并写独立评分回执；允许模型批次继续，整个流程不改活动账本。"""
    state = old.read_json(OUT / "live.json")
    for row in state["trials"]:
        if row["grade"] == "pending_offline":
            score = score_pending(row)
            print(row["case"], row["arm"], score["status"], flush=True)
            if score["status"] == "error":
                return


def reconcile() -> None:
    """在单写入锁内对全部待评候选运行原 Docker 盲测，更新各自得分；同一试次不会再请求模型。"""
    path = OUT / "live.json"
    with FileLock(str(OUT / "batch.lock"), timeout=0):
        state = old.read_json(path)
        assert not state["active"]
        for row in state["trials"]:
            if row["grade"] != "pending_offline":
                continue
            folder = OUT / "live" / row["case"] / study["LABEL"][row["arm"]]
            score = score_pending(row)
            if score["status"] not in {"passed", "failed"}:
                print("Docker 评分未恢复", flush=True)
                return
            result = RunStore.read(OUT / "live/runs", row["run_id"]).result
            assert result is not None and result.stop_reason == row["stop"]
            passed = score["status"] == "passed"
            row.update(grade=score["status"], patch_passed=passed,
                       delivered=bool(passed and row["changed"] and result.execution_status == "completed"
                                      and result.cleanup_status in {"complete", "not_needed"} and result.final_answer))
            atomic_json(folder / "score.json", score)
            atomic_json(path, state)
            print(row["case"], row["arm"], row["grade"], flush=True)


if __name__ == "__main__":
    collect() if "--collect" in sys.argv else reconcile()
