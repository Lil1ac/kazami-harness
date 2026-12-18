"""在正式 A/C 签发前，按已核验的漏标证据在原留出槽位顺序补入同难度候补。"""

import argparse
from copy import deepcopy
from functools import lru_cache
import json

from filelock import FileLock
from agent_harness.evaluation.engine import fingerprint

import invalid_evidence
import reserves
import roster as r

LIMIT = 4  # 额外候补总数，候补本身漏标也计入。禁止按成绩淘汰或跨档补齐。
FIRST_BAD = "django__django-7530"  # 首次触发修订的原第 4 题。
FIRST_REPORT = "5d72f8fad6e0e3ae925dae14a383ab1cbaf74d6ca15c6e2e4369b6ee64cf9969"  # 原始预检报告。
INITIAL_INDEX = "10c4fbd4b9cb845944bff3a01e44c34823067c34a4f137657fd855e8f9951ea1"  # 修订前 12 条基线。


@lru_cache(maxsize=1)
def reserve_index(encoded):
    """按完整原题单 encoded 只在当前进程复用候补索引，返回快照与各档队列。独立签发进程重新核验。"""
    return reserves.pool(json.loads(encoded))


def replace_one(plan, key, report_id, rows, queues, *, write=False):
    """按 plan 当前槽位校验 key 的 report_id，取 rows 与 queues 的同档下一题，返回唯一补位凭证。

    原地更新内存中的 plan。仅显式 write=True 时冻结候补题面，不下载镜像，不接触模型。
    """
    swaps = plan.setdefault("replacements", [])
    r.require(len(swaps) < LIMIT and key in plan["test"] and key not in plan["dev"], "补位超限或题位无效")
    r.require(not (r.HOME / "checks" / (key + ".json")).exists(), "不可替换已有通过证书的题")
    proof = invalid_evidence.verify(plan, key, report_id)
    r.require(swaps or (key == FIRST_BAD and proof["report_sha256"] == FIRST_REPORT),
              "首个漏标事实与获批修订不符")
    slot = plan["test"].index(key)
    level = plan["catalog"][key]["tier"]
    offset = sum(s["tier"] == level for s in swaps)
    r.require(offset < len(queues[level]), "同档独立候补不足，禁止跨档或缩减分母")
    new = queues[level][offset]
    r.require(new not in plan["catalog"] and r.tier(rows[new]) == level, "候补重复或难度不符")
    revision = r.read(r.ROOT / "evals/versions/protocol.json")["revision"]
    if write:
        r.freeze(rows, revision, "test", new)
    folder = r.HOME / "cases" / new
    record, suite = folder / "record.json", folder / "suite.json"
    r.require(r.read(record) == rows[new] and r.read(suite) == r.suite_for(rows[new], revision, "test", new),
              "候补题面或评分材料与快照不符")
    plan["test"][slot] = new
    del plan["catalog"][key]
    plan["catalog"][new] = dict(repo=r.PROJECT, split="test", tier=level, version=rows[new]["version"],
                               record=r.digest(record), suite=r.digest(suite))
    # 对外仅展示题位及证据指纹。带报告标识的完整凭证留在本机。
    change = dict(position=slot + 1, removed=key, added=new, tier=level, evidence=fingerprint(proof))
    swaps.append(change)
    return dict(change=change, proof=proof, selection=fingerprint(plan))


def current(original):
    """从 original 和追加的私有凭证重建完整清单，拒绝缺号、改序、跳过候补或原件变化。"""
    from continuation import SELECTION

    r.require(fingerprint(original) == SELECTION, "原题单不是获批研究")
    folder = r.HOME / "replacements"
    tickets = sorted(folder.glob("*.json"))
    r.require(0 < len(tickets) <= LIMIT, "未登记有效补位或已超出上限")
    plan = deepcopy(original)
    rows, queues = reserve_index(json.dumps(original, sort_keys=True))
    for number, path in enumerate(tickets, 1):
        r.require(path.name == f"{number:02}.json", "补位序号不连续")
        saved = r.read(path)
        actual = replace_one(plan, saved["change"]["removed"], saved["proof"]["report_id"], rows, queues)
        r.require(saved == actual, "补位与顺序或原始证据不符")
    return plan


def register(key, report_id):
    """以预检失败的 key、report_id 追加一次修订，返回公开变更。签发、暂停或锁定最终题单后拒绝修改。"""
    import run
    from continuation import SELECTION

    old = r.HOME / "study-ac"
    run.ROOT.mkdir(exist_ok=True, parents=True)
    with FileLock(str(run.ROOT / "study.lock"), timeout=0), FileLock(str(old / "study.lock"), timeout=0):
        r.require(r.digest(old / "journal.json") == INITIAL_INDEX
                  and not any((old / k).exists() for k in ("approved-full.json", "winners.json", "pause"))
                  and not any(p.name != "study.lock" for p in run.ROOT.iterdir())
                  and not (run.OUTPUT / "selection-ac.json").exists(), "研究已签发、暂停或题单已锁定")
        original = r.original()
        r.require(fingerprint(original) == SELECTION, "原题单不符")
        plan = r.registry()
        rows, queues = reserve_index(json.dumps(original, sort_keys=True))
        ticket = replace_one(plan, key, report_id, rows, queues, write=True)
        number = len(plan["replacements"])
        r.put(r.HOME / "replacements" / f"{number:02}.json", ticket)
        r.require(r.registry() == plan, "落盘后补位清单校验失败")
        return ticket["change"]


def main():
    """接收原留出题号和预检报告 UUID，离线冻结下一个同档候补并打印变更，无容器及模型调用。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", required=True)
    parser.add_argument("--report", required=True)
    args = parser.parse_args()
    print(register(args.case, args.report))


if __name__ == "__main__":
    main()
