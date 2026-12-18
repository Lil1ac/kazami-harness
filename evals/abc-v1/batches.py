"""独立实验的签发、恢复及资源准入。所有子进程都要核验自己的位置和驱动。"""

from importlib.metadata import version
from pathlib import Path
import shutil
import sys

import registry as r

SAFETY = r.HOME / "safety.pause"  # 硬停派，解除前须另行核对停止原因。
MANUAL = r.HOME / "manual.pause"  # 人工暂停只在试次之间生效。
JOBS = 2  # 一题内每次两个独立环境，排完本题再下载下一题。


def spec_path(phase):
    """只为已授权的 phase 返回唯一日程文件。"""
    r.require(phase == r.PHASE, "未登记阶段")
    return r.HOME / "single.json"


def check_health():
    """检查暂停与磁盘安全线。任一条件失败均不允许发单。"""
    r.require(not SAFETY.exists() and not MANUAL.exists(), "暂停发单")
    for root in {r.ROOT.anchor, Path.home().anchor}:
        r.require(shutil.disk_usage(root).free > 10 * 1024**3, "空间不足")


def drivers():
    """返回所有直接参与调度、连接及判分的文件相对路径和摘要，统计展示层不参与推理。"""
    paths = [r.HERE / name for name in ("registry.py", "batches.py", "worker.py", "dispatch.py", "preregistration.md")]
    paths += [r.LIB / name for name in ("registry.py", "worker.py", "materials.py", "receipts.py", "dispatch.py")]
    paths += [r.ROOT / name for name in ("evals/versions/paired_results.py", "evals/versions/paired.py",
              "src/agent_harness/evaluation/study_versions.py", "desktop/dist/native.js")]
    paths.append(r.HOME / "launch.cjs")
    return {p.relative_to(r.ROOT).as_posix(): r.digest(p) for p in paths}


def protocol():
    """从 study-v5 的开发名单和原始依赖还原研究设置，拒绝切换服务、工具额度或包版本。"""
    old = r.original()
    r.require(old["python"] == sys.version and all(version(k) == v for k, v in old["packages"].items())
              and r.digest(r.HOME / "launch.cjs") == "b04adceeef3429cdfc767327b96775bd0832c1fe58f8c2bdd856b8fe1f24baa4"
              and r.digest(r.ROOT / "desktop/dist/native.js") == "a9e5e43d2184263905e71c0b6ccef700eaaf4e93addbcecfaa7b850d751b895f",
              "宿主或连接依赖变化")
    return dict(study=r.STUDY, seed=r.SEED, cases={r.PHASE: old["cases"]["dev"]}, arms=r.ARMS,
                model=r.MODEL, endpoint=r.ENDPOINT, limits=r.LIMITS, packages=old["packages"], python=sys.version,
                base=r.BASE, previous=r.ORIGINAL, hypotheses=r.digest(r.HERE / "preregistration.md"),
                context_policy="hybrid_budgeted", context_limit_bytes=262144, generation_defaults="provider",
                jobs=JOBS, phases=r.CAPS, max_trials=48, max_calls=2880)


def registration(plan, archives):
    """以 plan 及版本 archives 重建应有日程、显式执行器映射与驱动校验项。"""
    detail, slots = r.design(r.PHASE, r.ARMS, plan["cases"])
    r.require(set(archives) == set(r.ARMS) and archives["H0"] == r.BASE and len(set(archives.values())) == 4,
              "候选未独立挂载")
    return dict(protocol=r.digest(r.PLAN), details=detail, slots=slots, sources={a: a for a in r.ARMS},
                digests=archives, jobs=JOBS, driver=drivers())


def load_batch(phase):
    """对照签发记录核验指定 phase，返回不可更改的执行参数。"""
    plan = r.read(r.PLAN)
    seal = r.read(r.HERE / "seal.json")
    spec = r.read(spec_path(phase))
    r.require(plan == protocol() and seal["protocol"] == r.digest(r.PLAN) == r.digest(r.HERE / "protocol.json")
              and seal["batch"] == r.digest(spec_path(phase)) and spec == registration(plan, seal["archives"])
              and spec["driver"] == seal["drivers"], "协议、日程或执行器漂移")
    return spec


def require_turn(phase, index):
    """只准入指定 phase 的合法 index。前一双进程批必须全部结束，未完成的同批同伴允许继续。"""
    spec = load_batch(phase)
    r.require(0 <= index < len(spec["slots"]), "试次越界")
    item = spec["slots"][index]
    r.require(all((r.TRIALS / t["run"] / "result.json").is_file() for t in spec["slots"][:index // JOBS * JOBS])
              and not (r.TRIALS / item["run"] / "result.json").exists()
              and r.read(r.HERE / "published.json")["state"] != "complete", "不在允许的派发位置")
    return item


def seal():
    """冻结 12 份开发题预检、三个单项源码和调度证据。已存在日程或请求时拒绝重新登记。"""
    check_health()
    r.require(not r.TRIALS.exists() and not (r.HERE / "seal.json").exists(), "不可重签")
    plan = protocol()
    r.mount("H0", r.BASE)
    for key in plan["cases"][r.PHASE]:
        _, suite = r.materials.material(key)
        case, = r.read(suite)["cases"]
        r.require(case["split"] == "dev" and case["id"] == key, "非开发题")
        r.materials.preflight_folder(key)
    r.store(r.PLAN, plan)
    r.store(r.HERE / "protocol.json", plan)
    archives, changes = {"H0": r.BASE}, {}
    for arm in r.ARMS[1:]:
        archives[arm], changes[arm] = r.capture(arm)
    spec = registration(plan, archives)
    backup = r.HOME / "drivers"
    backup.mkdir(parents=True, exist_ok=True)
    for key, stamp in spec["driver"].items():
        path = backup / stamp
        if not path.exists():
            with path.open("xb") as stream:
                stream.write((r.ROOT / key).read_bytes())
        r.require(r.digest(path) == stamp, "驱动归档失败")
    r.store(spec_path(r.PHASE), spec)
    r.store(r.HERE / "seal.json", dict(protocol=r.digest(r.PLAN), batch=r.digest(spec_path(r.PHASE)),
                                        archives=archives, changes=changes, drivers=spec["driver"]))
    return len(load_batch(r.PHASE)["slots"])

