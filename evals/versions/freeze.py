"""从本地固定快照抽题，独立封存两份源码。整个过程不接触模型与网络。"""

from collections import Counter
import hashlib
import io
import json
from pathlib import Path
import re
import runpy
import subprocess
import sys
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[2]  # 从项目根读取版本和历史实验。
HERE = Path(__file__).resolve().parent  # 只公开协议和不含答案的题号。
DATA = ROOT / ".runtime/v4"  # 压缩包、评分记录与源码留在私有工作区。
BASE = "cad94284aca17685b1bbf41812d5b9b7657591b3"  # 上次提交的旧执行器。
SEED = "versions-20261211-01"  # 每一抽样用途单独派生排序。
HELPERS = runpy.run_path(str(ROOT / "evals/repository-comparison/freeze.py"))  # 沿用只写一次和最大余数算法。


def snapshot():
    """首次封存当前 Git 项目源码（含未跟踪文件），返回两版归档哈希；后续只校验不替换。"""
    DATA.mkdir(parents=True, exist_ok=True)
    meta = DATA / "sources.json"
    if not meta.exists():
        old = subprocess.check_output(["git", "archive", "--format=zip", BASE], cwd=ROOT)
        files = subprocess.check_output(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=ROOT
        ).decode().split("\0")
        buf = io.BytesIO()
        with ZipFile(buf, "w") as out:
            for name in sorted(set(files)):
                path = ROOT / name
                if not name or name.startswith("evals/versions/") or not path.is_file():
                    continue
                if path.is_symlink() or not path.resolve().is_relative_to(ROOT):
                    raise ValueError("源码快照含外部路径")
                out.writestr(ZipInfo(name), path.read_bytes(), compress_type=ZIP_DEFLATED)
        versions = {}
        for arm, raw in (("B", old), ("C", buf.getvalue())):
            with (DATA / f"{arm}.zip").open("xb") as stream:
                stream.write(raw)
            versions[arm] = HELPERS["digest"](raw)
        HELPERS["put"](meta, versions)
    versions = json.loads(meta.read_bytes())
    for arm in ("B", "C"):
        if HELPERS["digest"]((DATA / f"{arm}.zip").read_bytes()) != versions[arm]:
            raise ValueError("冻结归档损坏")
    return versions


def choose(pool, count, domain):
    """在未暴露题 pool 中按仓库和难度选 count 题，返回按 domain 独立打乱的结果。"""
    def rank(row):
        """按 row 的实例号计算当前分区的确定性排序键。"""
        return HELPERS["digest"](f"{SEED}/{domain}/{row['instance_id']}".encode())

    result = []
    allocate = HELPERS["allocate"]
    for repo, seats in allocate(Counter(r["repo"] for r in pool), count).items():
        project = [r for r in pool if r["repo"] == repo]
        for level, n in allocate(Counter(r["difficulty"] for r in project), seats).items():
            result.extend(sorted([r for r in project if r["difficulty"] == level], key=rank)[:n])
    return sorted(result, key=rank)


def freeze(source):
    """读取 source 指向的官方 parquet，核对历史排除表、评分材料与版本，写入不可覆盖的协议。"""
    versions = snapshot()
    previous = json.loads((ROOT / "evals/repository-recovery/protocol.json").read_bytes())
    if HELPERS["digest"](source.read_bytes()) != previous["dataset_sha256"]:
        raise ValueError("数据源指纹变化")
    rows = pq.read_table(source, columns=["instance_id", "repo", "difficulty", "base_commit"]).to_pylist()
    ids = {row["instance_id"] for row in rows}
    if len(ids) != 500 or len(rows) != 500:
        raise ValueError("题单不完整")
    target = HERE / "protocol.json"
    seen = set(previous["excluded"]) | {r["instance_id"] for r in previous["cases"]}
    if target.exists():
        seen.update(json.loads(target.read_bytes())["excluded"])
    else:
        seen.update(HELPERS["history"]())
        for path in (ROOT / "evals").glob("*/protocol.json"):
            if path != target:
                seen.update(re.findall(r"[\w.-]+__[\w.-]+-\d+", path.read_text(encoding="utf8")))
    pool = [r for r in rows if r["instance_id"] not in seen]
    formal = choose(pool, 30, "formal")
    dev = choose([r for r in pool if r not in formal], 4, "dev")
    stability = choose(formal, 6, "stability")
    chosen = dev + formal
    if len({r["instance_id"] for r in chosen}) != 34 or len(stability) != 6:
        raise ValueError("试次样本数不符")
    records = pq.read_table(source, filters=[("instance_id", "in", [r["instance_id"] for r in chosen])])
    lookup = {r["instance_id"]: r for r in records.to_pylist()}
    put = HELPERS["put"]
    for row in chosen:
        key = row["instance_id"]
        record = lookup[key]
        folder = DATA / "cases" / key
        split = "dev" if row in dev else "test"
        row.update(split=split, stability=row in stability)
        row["record_sha256"] = put(folder / "record.json", record)
        row["suite_sha256"] = put(folder / "suite.json", dict(
            name=key, version=SEED, provenance=previous["revision"],
            cases=[dict(id=key, project=row["repo"], category=row["difficulty"], split=split,
                        prompt=record["problem_statement"], backend="swebench", source="record.json")]))
    schedule = []
    for repeat, subset in ((0, dev), (0, formal), (1, stability), (2, stability)):
        for index, row in enumerate(subset):
            first = (index + repeat) % 3
            for arm in ("ABC" * 2)[first:first + 3]:
                schedule.append(dict(case=row["instance_id"], arm=arm, repeat=repeat))
    digest = put(target, dict(seed=SEED, revision=previous["revision"], dataset_sha256=previous["dataset_sha256"],
        excluded=sorted(seen & ids), eligible=len(pool), baseline=BASE, archives=versions, cases=chosen,
        arms={"A": "mini-SWE-agent 2.4.6", "B": "AgentHarness cad9428", "C": "AgentHarness 工作区 2026-12-11"},
        schedule=schedule, grader="swebench==4.1.0", limits=dict(cpus=2, memory_gib=4, network="none",
        agent_seconds=1200, requests=60), model=None, approved_model_requests=0))
    print(digest, len(pool), len(schedule), Counter(r["repo"] for r in chosen))


if __name__ == "__main__":
    freeze(Path(sys.argv[1]))
