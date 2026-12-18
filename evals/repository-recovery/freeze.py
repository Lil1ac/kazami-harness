"""封存超时恢复迭代的基线、历史暴露范围和独立验收题单。"""

import hashlib
import json
import runpy
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pyarrow.parquet as pq


ROOT = Path(__file__).resolve().parents[2]  # 当前项目根目录。
HERE = Path(__file__).resolve().parent  # 公开协议位置，仅包含题目元数据。
PRIVATE = ROOT / ".runtime/hv3"  # 基线压缩包与宿主私有的评分材料。
SEED = "agentharness-recovery-20261119-v1"  # 抽样、排序均只使用元数据。
BASE = "cad94284aca17685b1bbf41812d5b9b7657591b3"  # 实现修改前的干净工作树。


def freeze(source: Path) -> None:
    """核对 source 数据集与 Git 基线，按历史排除表冻结题单；重放发现字节差异时报错。"""
    previous = ROOT / "evals/repository-comparison"
    helpers = runpy.run_path(str(previous / "freeze.py"))
    allocate, put = helpers["allocate"], helpers["put"]
    old = json.loads((previous / "protocol.json").read_bytes())
    with source.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != old["dataset_sha256"]:
            raise ValueError("数据快照不匹配")
    archive = PRIVATE / "baseline/AgentHarness.zip"
    archive.parent.mkdir(parents=True, exist_ok=True)
    raw = subprocess.check_output(["git", "archive", "--format=zip", BASE], cwd=ROOT)
    if not archive.exists():
        archive.write_bytes(raw)
    if raw != archive.read_bytes():
        raise ValueError("归档无法从基线重建")
    rows = pq.read_table(source, columns=["instance_id", "repo", "difficulty", "base_commit"]).to_pylist()
    target = HERE / "protocol.json"
    if target.exists():
        excluded = json.loads(target.read_bytes())["excluded"]
    else:
        seen = set(old["excluded"]) | set(old["development"]) | set(helpers["history"]())
        seen.update(row["instance_id"] for row in old["cases"])
        seen.update(path.name for path in (ROOT / ".runtime/hv2/cases").iterdir())
        excluded = sorted(seen & {row["instance_id"] for row in rows})
    eligible = [row for row in rows if row["instance_id"] not in excluded]
    chosen = []
    for repo, seats in allocate(Counter(row["repo"] for row in eligible), 20).items():
        pool = [row for row in eligible if row["repo"] == repo]
        for difficulty, count in allocate(Counter(row["difficulty"] for row in pool), seats).items():
            group = [row for row in pool if row["difficulty"] == difficulty]
            chosen.extend(sorted(group, key=lambda r: rank("pick", r))[:count])
    chosen.sort(key=lambda row: rank("order", row))
    assert len(rows) == 500 and len({row["instance_id"] for row in chosen}) == 20
    # 先完成抽样，题面和评分测试只写宿主私有目录。
    records = pq.read_table(source, filters=[("instance_id", "in", [row["instance_id"] for row in chosen])]).to_pylist()
    for index, row in enumerate(chosen):
        case = row["instance_id"]
        record = next(item for item in records if item["instance_id"] == case)
        folder = PRIVATE / "cases" / case
        row["record_sha256"] = put(folder / "record.json", record)
        put(folder / "suite.json", {"name": case, "version": "20261119", "provenance": old["revision"],
            "cases": [{"id": case, "project": row["repo"], "category": row["difficulty"], "split": "test",
                       "prompt": record["problem_statement"], "backend": "swebench", "source": "record.json"}]})
        arms = ["baseline", "candidate", "mini"]
        row["order"] = arms[index % 3:] + arms[:index % 3]
    checksum = put(target, {"baseline_commit": BASE, "baseline_archive_sha256": hashlib.sha256(raw).hexdigest(),
        "dataset_sha256": old["dataset_sha256"], "revision": old["revision"], "seed": SEED,
        "config_sha256": old["config_sha256"], "mini": old["groups"]["A"], "excluded": excluded,
        "eligible": len(eligible), "cases": chosen, "paid_budget_usd": None,
        "grading": "每组每题首次运行；同模型和预算，独立官方评分。另报完整交付、无效对、未运行、请求和成本。"})
    print("excluded", len(excluded), "eligible", len(eligible), "selected", len(chosen), "protocol", checksum)


def rank(domain: str, row: dict) -> bytes:
    """按 domain 区分抽样和运行顺序，对 row 的题号生成稳定排序键。"""
    return hashlib.sha256(f"{SEED}:{domain}:{row['instance_id']}".encode()).digest()


if __name__ == "__main__":
    freeze(Path(sys.argv[1]))
