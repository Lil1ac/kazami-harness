"""固定 32 次同题双轮试验，按发单记录和证据原件校验，不提供试跑或替补入口。"""

from importlib.metadata import version
from pathlib import Path
import shutil
import sys

import registry as r

SAFETY = r.HOME / "safety.pause"  # 安全停机同时禁止新请求。
MANUAL = r.HOME / "manual.pause"  # 人工暂停阻止后续发单。
JOBS = 2  # 同题同轮至多两个进程，第二个等到首个真实请求已入账。
LAUNCH = "9b30a9543dd250701b7dbbc3376a36452231bf2f6da198d8d9863ee27d18d360"  # 原在用连接，单批次入口。


def check_health():
    """验证人工暂停、安全停机和磁盘余量，无返回值，不足时阻止后续派发。"""
    r.require(not SAFETY.exists() and not MANUAL.exists(), "暂停中")
    for root in {Path.home().anchor, r.ROOT.anchor}:
        r.require(shutil.disk_usage(root).free > 10 * 1024**3, "磁盘不足")


def spec_path(phase):
    """只接受本轮唯一 phase，返回私有日程路径。"""
    r.require(phase == r.PHASE, "批次不符")
    return r.HOME / "schedule.json"


def drivers():
    """核对既有公共依赖和本次匿名管道，返回仅涉及试次运行与核算的文件摘要。"""
    files = r.read(r.PREV / "seal.json")["drivers"]
    r.require(r.digest(r.PREV / "seal.json") == r.SEAL and all(
        r.digest(r.ROOT / path) == stamp for path, stamp in files.items()), "公共依赖变化")
    paths = [r.HERE / name for name in ("preregistration.md", "registry.py", "dispatch.py", "worker.py",
             "batches.py", "build.py", "behavior_pair.py", "integration.patch", "candidate.json")]
    launcher = r.HOME / "launch.cjs"
    r.require(r.digest(launcher) == LAUNCH, "模型入口漂移")
    paths.extend([launcher, r.ROOT / "src/agent_harness/providers/usage.py"])
    return files | {p.relative_to(r.ROOT).as_posix(): r.digest(p) for p in paths}


def protocol():
    """从旧开发集和已验收版本重建研究设置。若依赖、题目或版本偏移则停止。"""
    old = r.original()
    r.require(set(r.CASES) <= set(old["cases"]["dev"]) and len(set(r.CASES)) == 8
              and sys.version == old["python"] and all(version(k) == v for k, v in old["packages"].items()),
              "开发题或执行环境不一致")
    registration = r.read(r.HERE / "candidate.json")
    r.require(registration["base"] == r.ARCHIVES["C"] and registration["candidate"] == r.ARCHIVES["CP"],
              "与阶段二版本不一致")
    return dict(study=r.STUDY, phase=r.PHASE, seed=r.SEED, cases={r.PHASE:r.CASES}, failures=list(r.FAILURES),
                controls=list(r.CONTROLS), arms=r.ARMS, model=r.MODEL, endpoint=r.ENDPOINT, limits=r.LIMITS,
                packages=old["packages"], python=sys.version, base=r.ARCHIVES["C"], previous=r.SEAL,
                hypotheses=r.digest(r.HERE / "preregistration.md"), context_policy="hybrid_budgeted",
                context_limit_bytes=262144, generation_defaults="provider", jobs=JOBS, phases=r.CAPS,
                max_trials=32, max_calls=1920, repeats=2)


def registration(plan):
    """按 plan 的受限参数重建 32 个唯一编号和两份独立装载来源。"""
    details, slots = r.design(r.PHASE, r.ARMS, plan["cases"])
    return dict(protocol=r.digest(r.PLAN), details=details, slots=slots, sources={a:a for a in r.ARMS},
                digests=r.ARCHIVES, jobs=JOBS, driver=drivers())


def load_batch(phase):
    """按 phase 复核私有和公开协议、日程、依赖及版本，返回唯一日程。"""
    spec = r.read(spec_path(phase))
    seal = r.read(r.HERE / "seal.json")
    plan = r.read(r.PLAN)
    r.require(plan == protocol() and seal["protocol"] == r.digest(r.PLAN) == r.digest(r.HERE / "protocol.json")
              and seal["batch"] == r.digest(spec_path(phase)) and seal["archives"] == r.ARCHIVES
              and spec == registration(plan) and seal["drivers"] == spec["driver"]
              and r.read(r.HOME / "registration.json")["seal"] == r.digest(r.HERE / "seal.json"), "研究证据变化")
    return spec


def require_turn(phase, index):
    """为 phase 的零起点序号 index 校验既往终态及并发次序，返回准入项，已发送项禁止执行。"""
    check_health()
    spec = load_batch(phase)
    slots = spec["slots"]
    r.require(0 <= index < len(slots) and r.read(r.HERE / "published.json")["state"] == "running", "未在执行中")
    item = slots[index]
    slot = r.TRIALS / item["run"]
    r.require(all((r.TRIALS / t["run"] / "result.json").is_file() for t in slots[:index // JOBS * JOBS])
              and all(not (slot / key).exists() for key in ("requests.jsonl", "worker.json", "result.json")),
              "前轮未终结或试次已派发")
    if index % JOBS:
        previous = r.TRIALS / slots[index-1]["run"] / "requests.jsonl"
        r.require(previous.exists() and previous.stat().st_size > 0, "起始次序不符")
    return item


def seal():
    """只在首次执行前冻结协议、八份证书摘要、依赖备份及日程，返回签发总量，禁止重签。"""
    check_health()
    r.require(not r.TRIALS.exists() and not (r.HERE / "seal.json").exists(), "不可重签")
    plan = protocol()
    drivers()
    for label, fingerprint in r.ARCHIVES.items():
        r.mount(label, fingerprint)
    certificates = {}
    for key in r.CASES:
        _, suite = r.materials.material(key)
        case, = r.read(suite)["cases"]
        r.require((case["id"], case["split"]) == (key, "dev"), "非批准开发题")
        certificates[key] = r.digest(r.materials.preflight_folder(key) / "preflight-certificate.json")
    r.store(r.PLAN, plan)
    r.store(r.HERE / "protocol.json", plan)
    spec = registration(plan)
    for key, stamp in spec["driver"].items():
        archive = r.HOME / "drivers" / stamp
        archive.parent.mkdir(parents=True, exist_ok=True)
        if not archive.exists():
            with archive.open("xb") as out:
                out.write((r.ROOT / key).read_bytes())
        r.require(r.digest(archive) == stamp, "依赖留档不符")
    r.store(spec_path(r.PHASE), spec)
    r.store(r.HERE / "seal.json", dict(protocol=spec["protocol"], batch=r.digest(spec_path(r.PHASE)),
            archives=r.ARCHIVES, drivers=spec["driver"], certificates=certificates,
            changes={"CP":r.read(r.HERE / "candidate.json")["changes"]}))
    r.store(r.HOME / "registration.json", dict(seal=r.digest(r.HERE / "seal.json")))
    return len(load_batch(r.PHASE)["slots"])
