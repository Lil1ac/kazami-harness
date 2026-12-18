"""固定两阶段所有槽位，负责准入、阶段先后和独立驱动的内容验证。"""

from importlib.metadata import version
import shutil
import sys
from pathlib import Path

import registry as r

SAFETY = r.HOME / "safety.pause"  # 触发后不再派发，必须先解除原因为真的故障。
MANUAL = r.HOME / "manual.pause"  # 人工暂停在槽位边界生效。
JOBS = {"formal": 2, "tickets": 1}  # 同题至多两个执行器，工单独占一个容器。


def spec_path(phase):
    """只接受登记的 phase，返回本轮独立批次路径。"""
    r.require(phase in r.PHASES, "未登记批次")
    return r.HOME / "batches" / f"{phase}.json"


def check_health():
    """在新试次前检查暂停和余量；任一异常阻断，不删除任何资料。"""
    r.require(not SAFETY.exists() and not MANUAL.exists(), "暂停派发")
    for root in {r.ROOT.anchor, Path.home().anchor}:
        r.require(shutil.disk_usage(root).free > 10 * 1024**3, "磁盘余量不足")


def drivers():
    """返回实际影响调度、凭据传递、计量和评分的驱动摘要，展示和解封后分析不改变推理。"""
    paths = [r.HERE / name for name in ("registry.py", "batches.py", "worker.py", "dispatch.py", "preregistration.md")]
    paths += [r.LIB / name for name in ("registry.py", "worker.py", "materials.py", "receipts.py", "dispatch.py",
                                       "ticket_prepare.py", "ticket_worker.py", "ticket_receipts.py")]
    paths += [r.ROOT / name for name in ("evals/versions/paired_results.py", "evals/versions/paired.py",
                                        "src/agent_harness/evaluation/study_versions.py", "desktop/dist/native.js")]
    paths.extend((r.HOME / "launch.cjs", r.tp.PLAN))
    return {p.relative_to(r.ROOT).as_posix(): r.digest(p) for p in paths}


def validate_plan():
    """核验两份协议与当前解释器、依赖和宿主，返回不可变计划。"""
    plan = r.read(r.PLAN)
    r.require(plan == r.protocol() and r.digest(r.PLAN) == r.digest(r.HERE / "protocol.json")
              and plan["python"] == sys.version and plan["packages"]["mini-swe-agent"] == "2.4.6"
              and all(version(k) == v for k, v in plan["packages"].items()), "协议或依赖漂移")
    return plan


def registration(phase, plan, stamps):
    """由给定 phase、plan 和驱动 stamps 重建一个只读批次的全部登记字段。"""
    arms = r.ARMS[phase]
    detail, slots = r.design(phase, arms, plan["cases"])
    return dict(protocol=r.digest(r.PLAN), details=detail, slots=slots, sources={a: "H0" for a in arms},
                digests={"H0": r.BASE}, jobs=JOBS[phase], driver=stamps)


def load_batch(phase):
    """从只读的 phase 还原并检查原始版本、日程及宿主指纹，返回验真的批次。"""
    plan = validate_plan()
    spec = r.read(spec_path(phase))
    r.require(spec == registration(phase, plan, drivers()) and
              r.digest(spec_path(phase)) == r.read(r.HERE / "seal.json")["batches"][phase],
              "驱动或批次发生变化")
    return spec


def require_turn(phase, index):
    """验证当前 phase 的 index 之前所有题组都已收齐。只允许同题同轮两臂并行。"""
    spec = load_batch(phase)
    r.require(0 <= index < len(spec["slots"]), "槽位越界")
    current = spec["slots"][index]
    if phase == "tickets":
        prior = load_batch("formal")["slots"]
    else:
        prior = []
    prior += [s for s in spec["slots"][:index] if (s["case"], s["repeat"]) != (current["case"], current["repeat"])]
    r.require(all((r.TRIALS / x["run"] / "result.json").is_file() for x in prior)
              and r.read(r.HERE / "published.json")["state"] != "complete", "前序批次未结束或已结案")
    return current


def seal():
    """一次性签发预登记、驱动快照和两个阶段，复核全部预检证书，仅返回非敏感计数。"""
    check_health()
    r.require(not r.TRIALS.exists() and not (r.HERE / "seal.json").exists(), "已有登记或试次")
    plan = r.protocol()
    r.mount("H0", r.BASE)
    for case in plan["cases"]["formal"]:
        _, suite = r.materials.material(case)
        selected, = r.read(suite)["cases"]
        r.require(selected["split"] == "test", "仓库样本划分异常")
    expected = r.read(r.tp.PLAN)
    catalog = r.tp.validate_plan(expected)
    code, observed = r.tp.interface("catalog")
    r.require(code == 0 and observed == expected["catalog"] and set(catalog) == set(plan["cases"]["tickets"]),
              "工单封存身份异常")
    r.store(r.PLAN, plan)
    r.store(r.HERE / "protocol.json", plan)
    stamps = drivers()
    directory = r.HOME / "drivers"
    directory.mkdir(parents=True, exist_ok=True)
    for name, digest in stamps.items():
        dest = directory / digest
        if not dest.exists():
            with dest.open("xb") as stream:
                stream.write((r.ROOT / name).read_bytes())
        r.require(r.digest(dest) == digest, "驱动归档异常")
    for phase in r.PHASES:
        r.store(spec_path(phase), registration(phase, validate_plan(), stamps))
    r.store(r.HERE / "seal.json", dict(protocol=r.digest(r.PLAN), driver=stamps,
                                      batches={p: r.digest(spec_path(p)) for p in r.PHASES}))
    return {phase: len(load_batch(phase)["slots"]) for phase in r.PHASES}

