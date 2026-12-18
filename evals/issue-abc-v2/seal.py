"""只签发完整的 12 × 3 日程。已签发后不接受新增槽位、换版本或更换项目。"""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import protocol as u
from protocol import r, p, tp


def drivers():
    """对正式调度器、运行适配、共享评测入口和预登记文字计算摘要，返回可移植路径字典。"""
    paths = [u.HERE / name for name in ("preregistration.md", "protocol.py", "adapter.py", "experiment.py",
                                         "seal.py", "dispatch.py", "run_slot.py", "launch.cjs", "smoke.py")]
    paths += [r.HERE / name for name in ("meter.py", "roster.py", "prepare.py", "freeze.py")]
    paths += [tp.PLAN.parent / "tickets/interface.py"]
    paths += [u.HERE.parent / "study-v5" / name for name in ("ticket_prepare.py", "ticket_worker.py",
                                                              "ticket_receipts.py", "registry.py")]
    return {path.relative_to(u.ROOT).as_posix(): r.digest(path) for path in paths}


def build():
    """核对既有工单及三组零请求联调，返回冻结的公开配置与本地证据索引。"""
    certificate = r.read(tp.PLAN)
    catalog = tp.validate_plan(certificate)
    u.frozen.snapshot(r.HOME)
    checks = {k:u.check(k, certificate) for k in sorted(catalog)}
    tested = {}
    for arm in "ABC":
        stamp = r.read(u.HOME / "smoke" / (arm + ".json"))
        path = u.HOME / "smoke" / stamp["folder"] / "result.json"
        row = r.read(path)
        r.require(r.digest(path) == stamp["sha"] and row["arm"] == arm and row["simulation"]
                  and row["reason"] == "no_changes" and row["smoke"] == "passed"
                  and row["public"] == "failed", "缺少空补丁拒绝证明")
        tested[arm] = stamp
    slots = u.schedule()
    r.require(len(slots) == len({s["run"] for s in slots}) == 36
              and {s["case"] for s in slots} == set(catalog), "对照日程不完整")
    return dict(stage="formal", slots=slots, seed=u.SEED, model=p.MODEL, endpoint=p.ENDPOINT, limits=p.LIMITS,
                image=certificate["image"], catalog=tp.SUITE, source=r.digest(tp.PLAN), checks=checks, tested=tested,
                old=r.digest(r.HOME / "sources.json"), current=u.files(u.HOME / "runtime"), drivers=drivers())


def revision():
    """仅允许替换不可评分终态的核验逻辑；原有四个入口逐字节存档，所有实验处理保持原身份。"""
    proof = r.read(u.HERE/"recovery-seal.json")
    old = u.HOME/"history/base"
    original = r.read(u.PLAN)["drivers"]
    changed = ("dispatch.py","run_slot.py","launch.cjs","seal.py")
    r.require(proof["base"] == r.digest(u.PLAN) and all(
        r.digest(old/name) == original["evals/issue-abc-v2/"+name] for name in changed)
        and proof["drivers"] == {name:r.digest(u.HERE/name) for name in (*changed,"quarantine.py")},
        "隔离核验补充协议不符")
    return {("evals/issue-abc-v2/"+name):proof["drivers"][name] for name in changed}


def load():
    """重新校验签发原件，任何构建输入与签发时不一致则立即拒绝运行。"""
    seal = r.read(u.SEAL)
    r.require(r.digest(u.PLAN) == seal["sha"], "工单签发摘要变化")
    expected = r.read(u.PLAN)
    expected["drivers"].update(revision())
    r.require(expected == build(), "工单实验协议漂移")
    return r.read(u.PLAN)


if __name__ == "__main__":
    u.snapshot()
    plan = build()
    summary = dict(sha=r.put(u.PLAN, plan), total=len(plan["slots"]), intake_max=12, image=plan["image"],
                   model=p.MODEL, old=plan["old"], current=tp.r.sha(tp.canonical(plan["current"])),
                   drivers=tp.r.sha(tp.canonical(plan["drivers"])), catalog=tp.SUITE)
    r.put(u.SEAL, summary)
    print(load()["stage"], summary["sha"])

