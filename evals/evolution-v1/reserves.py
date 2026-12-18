"""只读复算原始题单和分档候补，不改动题库、登记、预检证书或研究账本。"""

import csv
from hashlib import sha256
import json

import roster as r


def _digest(data: dict) -> str:
    """按 roster.put 原有编码计算 data 的文件摘要，保留键序和结尾换行，全程不写文件。"""
    raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    return sha256(raw).hexdigest()


def _catalog(rows: dict, revision: str, dev: list[str], test: list[str]) -> dict:
    """由 rows 和快照 revision 复算 dev、test 的原始材料摘要，核验题号、版本、分档和分区。"""
    catalog = {}
    for split, keys in (("dev", dev), ("test", test)):
        for key in keys:
            row = rows[key]
            suite = r.suite_for(row, revision, split, key)
            catalog[key] = dict(repo=r.PROJECT, split=split, tier=r.tier(row), version=row["version"],
                                record=_digest(row), suite=_digest(suite))
    return catalog


def _queues(rows: dict, free: set[str], protected: set[str]) -> dict[str, list[str]]:
    """从快照 rows 的剩余集合 free 中排除 protected 及其同源题，按固定优先级生成互斥的同档队列。"""
    blocked, used = set(), set()
    for key in protected.intersection(rows):
        blocked.update(r.adjacent(key))
        used.update(r.signatures(rows[key]))
    queues = {level: [] for level in r.TIERS}
    # 各档共享冲突集合。即使某个候补尚未被使用，后续任何档位也不能再出现它的相邻或同源题。
    for key in sorted(free.intersection(rows), key=r.rank):
        if key in blocked:
            continue
        facts = r.signatures(rows[key])
        if facts.isdisjoint(used):
            queues[r.tier(rows[key])].append(key)
            blocked.update(r.adjacent(key))
            used.update(facts)
    return queues


def pool(original: dict) -> tuple[dict, dict[str, list[str]]]:
    """核对 original 原登记与本地快照、历史曝光和选题规则，返回 Django 全量索引及分档候补。

    任一原始材料、顺序或版本漂移时抛 ValueError。候补不足的档位保持空队列，不跨档借题。
    全量索引含私有评分材料，仅供宿主按题号冻结，不能公开或发送给模型。
    """
    import pyarrow.parquet as pq

    r.require(r.digest(r.ORDER) == r.read(r.HOME / "registration.json")["sha"]
              and r.read(r.ORDER) == original, "原始选题登记与输入不一致")
    source = r.read(r.ROOT / "evals/versions/protocol.json")
    r.require(r.digest(r.SOURCE) == source["dataset_sha256"] == original["snapshot"], "Verified 快照不符")
    history = r.ROOT / "output/baseline-v1/results.csv"
    r.require(r.digest(history) == original["historical"] and r.OLD_SHA == original["old_registry"],
              "历史基线或旧研究登记不符")
    with history.open(encoding="utf-8-sig", newline="") as stream:
        known = {row["case"] for row in csv.DictReader(stream) if r.KEY.fullmatch(row["case"])}
    legacy, free = r.reserved()
    protected = legacy | r.exposure() | known
    r.require(len(protected) == original["excluded"]
              and r.rank("|".join(sorted(protected))) == original["protected"], "历史曝光或预留范围变化")

    dataset = pq.read_table(r.SOURCE)
    r.require(dataset.num_rows == 500, "需要完整的 Verified 快照")
    rows = {}
    for row in dataset.to_pylist():
        if row["repo"] == r.PROJECT:
            key = row["instance_id"]
            r.require(r.KEY.fullmatch(key) and key not in rows, "快照含非法或重复 Django 题号")
            rows[key] = row
    dev = r.select(rows, known, legacy, "dev")
    test = r.select(rows, free, protected, "test")
    r.require(original["seed"] == r.SEED and original["project"] == r.PROJECT
              and original["dev"] == dev and original["test"] == test
              and original["catalog"] == _catalog(rows, source["revision"], dev, test),
              "原始选题、分区或材料版本无法复现")
    # 被判无效的原题也永久排除，防止其近邻或同源题借补位再次进入评测。
    return rows, _queues(rows, free, protected | set(dev) | set(test))
