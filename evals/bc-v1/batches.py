"""两阶段同时签发，独立计数、解封与查重。约束旧运行器只能领取本次唯一登记的任务。"""

from importlib.metadata import version
from pathlib import Path
import shutil
import sys
import registry as r

SAFETY = r.HOME / "safety.pause"  # 安全暂停时两个阶段都停止。
MANUAL = r.HOME / "manual.pause"  # 人工暂停只允许已派出项收尾。
JOBS = 2  # 同题并发两个独立工作区。
BOOK = r.HOME / "registration.json"  # 两阶段联合登记，禁止重签。
LAUNCH = "aff83cf450a33011420e91fe7966f5c47df3993ce9e46fcd9e630fd94dafe0dd"  # 原匿名管道入口，固定本次两个阶段。


def check_health():
    """检测两种暂停及两个卷的容量。失败抛异常，下载前另有原镜像生命周期准入检查。"""
    r.require(not SAFETY.exists() and not MANUAL.exists(), "暂停发单")
    for root in {r.ROOT.anchor, Path.home().anchor}:
        r.require(shutil.disk_usage(root).free > 10 * 1024**3, "空间不足")


def spec_path(phase):
    """返回 phase 的私有日程文件，不接收自由路径。"""
    r.require(phase in r.PHASES, "阶段不在计划")
    return r.HOME / phase / "schedule.json"


def drivers():
    """核对共用执行器与桌面宿主的来源，返回驱动文件的相对路径和内容指纹。"""
    files = r.read(r.PREV / "seal.json")["drivers"]
    r.require(r.digest(r.PREV / "seal.json") == r.SEAL and
              all(r.digest(r.ROOT / k) == stamp for k, stamp in files.items()), "共享驱动变化")
    paths = [r.HERE / name for name in ("registry.py", "worker.py", "dispatch.py", "batches.py", "preregistration.md")]
    paths.append(r.HOME / "launch.cjs")
    r.require(r.digest(paths[-1]) == LAUNCH, "桌面入口变化")
    return files | {p.relative_to(r.ROOT).as_posix(): r.digest(p) for p in paths}


def protocol(phase):
    """从基线原始协议和单项登记构建 phase 的不可变参数。运行环境或抽样变化将触发停派。"""
    old = r.original()
    r.require(sys.version == old["python"] and all(version(k) == v for k, v in old["packages"].items()),
              "执行环境变化")
    return dict(study=r.STUDY, phase=phase, seed=r.SEED, cases={phase: r.cases(phase)}, arms=r.ARMS[phase],
                model=r.MODEL, endpoint=r.ENDPOINT, limits=r.LIMITS, packages=old["packages"], python=sys.version,
                base=r.BASE, previous=r.SEAL, hypotheses=r.digest(r.HERE / "preregistration.md"),
                context_policy="hybrid_budgeted", context_limit_bytes=262144, generation_defaults="provider",
                jobs=JOBS, phases={phase: r.CAPS[phase]}, max_trials=r.CAPS[phase], max_calls=60*r.CAPS[phase])


def registration(phase, archives):
    """用 phase 与各组 archives 的摘要重建完整日程，包含声明来源及固定驱动。"""
    details, slots = r.design(phase, r.ARMS[phase], {phase: r.cases(phase)})
    stamps = {arm: archives[arm] for arm in r.ARMS[phase]}
    r.require(len(set(stamps.values())) == len(stamps) and stamps["H0"] == r.BASE, "版本错误")
    return dict(protocol=r.digest(r.HOME / phase / "plan.json"), details=details, slots=slots,
                sources={a: a for a in stamps}, digests=stamps, jobs=JOBS, driver=drivers())


def load_batch(phase):
    """从联合登记核对指定 phase 的题目、限额、快照和执行依赖，返回同一份固定日程。"""
    public = r.HERE / phase
    book = r.read(BOOK)
    plan = r.HOME / phase / "plan.json"
    spec = r.read(spec_path(phase))
    seal = r.read(public / "seal.json")
    r.require(r.digest(public / "seal.json") == book["seals"][phase] and
              r.read(plan) == protocol(phase) and r.digest(plan) == seal["protocol"] == r.digest(public / "protocol.json")
              and r.digest(spec_path(phase)) == seal["batch"] and seal["drivers"] == spec["driver"]
              and book["archives"] == r.sources()[0] | {"BC": r.digest(r.HOME / "BC.zip")}
              and spec == registration(phase, book["archives"]) and spec["digests"] == seal["archives"],
              "登记、日程或版本漂移")
    return spec


def phase_gate(phase):
    """确认 phase 尚未发布，并在组合阶段核对第一阶段已验真解封的终态和不可变摘要。"""
    r.require(phase == r.PHASE and r.read(r.HERE / phase / "published.json")["state"] != "complete",
              "阶段切换或已结束")
    if phase == "combo":
        path = r.HERE / "formal" / "published.json"
        previous = r.read(path)
        r.require(previous["state"] == "complete" and previous["unsealed"] and previous["started"] == 24
                  and len(previous["trials"]) == 24 and r.digest(path) == r.read(r.HOME / "formal/verified.json")["publication"]
                  and previous["protocol"] == r.digest(r.HOME / "formal/plan.json"), "复验尚未核验结案")


def require_turn(phase, index):
    """子进程按 phase 及固定序号 index 唯一领取任务，禁止跳批次或再次执行已有发送记录的项。"""
    r.select_phase(phase)
    phase_gate(phase)
    spec = load_batch(phase)
    r.require(0 <= index < len(spec["slots"]), "序号越界")
    item = spec["slots"][index]
    slot = r.TRIALS / item["run"]
    r.require(all((r.TRIALS / t["run"] / "result.json").is_file() for t in spec["slots"][:index // JOBS * JOBS])
              and all(not (slot / name).exists() for name in ("result.json", "requests.jsonl", "worker.json")),
              "先前项未完成或已有发送记录")
    return item


def seal():
    """一次冻结两阶段的所有题单、源码、材料与依赖。失败可核对等值的未完成写入，禁止覆盖或重签。"""
    check_health()
    r.require(not BOOK.exists() and not r.TRIALS.exists(), "不可覆盖登记")
    archives, delta = r.sources()
    archives["BC"] = r.combine()
    for arm, stamp in archives.items():
        r.mount(arm, stamp)
    seals, runs = {}, set()
    for phase in r.PHASES:
        plan = protocol(phase)
        for key in plan["cases"][phase]:
            _, suite = r.materials.material(key)
            case, = r.read(suite)["cases"]
            r.require(case["id"] == key and case["split"] == ("test" if phase == "formal" else "dev"), "划分不符")
            r.materials.preflight_folder(key)
        directory = r.HERE / phase
        r.store(r.HOME / phase / "plan.json", plan)
        r.store(directory / "protocol.json", plan)
        spec = registration(phase, archives)
        runs.update(s["run"] for s in spec["slots"])
        r.store(spec_path(phase), spec)
        r.store(directory / "seal.json", dict(protocol=spec["protocol"], batch=r.digest(spec_path(phase)),
                                              archives=spec["digests"], drivers=spec["driver"],
                                              changes={a: delta if a == "BC" else r.read(r.PREV / "seal.json")["changes"][a]
                                                       for a in r.ARMS[phase] if a != "H0"}))
        seals[phase] = r.digest(directory / "seal.json")
    r.require(len(runs) == sum(r.CAPS.values()) == 72, "重复试次")
    backup = r.HOME / "drivers"
    backup.mkdir(parents=True, exist_ok=True)
    for key, stamp in drivers().items():
        path = backup / stamp
        if not path.exists():
            with path.open("xb") as out:
                out.write((r.ROOT / key).read_bytes())
        r.require(r.digest(path) == stamp, "驱动归档失败")
    r.store(BOOK, dict(archives=archives, seals=seals))
    return len(runs)

