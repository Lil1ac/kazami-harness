"""研究各阶段的注册与准入。发布层不可改变日程，已有请求的槽位不重新生成。"""

from importlib.metadata import version
import shutil
import sys
from pathlib import Path

import registry as r

BATCHES = r.HOME / "batches"  # 私有计划，启动后核验摘要而不重写。
SAFETY = r.HOME / "safety.pause"  # 需要人工核查具体原因的安全暂停，不由工作台解除。
MANUAL = r.HOME / "manual.pause"  # 工作台人工暂停，只在试次边界停止派发。
DRIVER_FILES = ("registry.py", "worker.py", "batches.py", "materials.py", "dispatch.py", "receipts.py")  # 参与发单、计量或评分的宿主代码。
AMENDED = {
    "calibration": "bdb943386410397162076dcf3238f4b9bd2e277496853b4901b1d89ecac1f323",  # 原生格式纠错的用量。
    "dev3": "64370e7dc25e5ae4e99a4c718bbb94ba718efecffd6d9fc0f82eb2d21058cc03",  # 401 并发停机，另一路未发出的意图。
}  # 允许离线计量勘误的原始登记摘要，不授权修改执行、计分或题单。


def check_health():
    """拒绝在人工暂停、安全暂停或磁盘余量不足时派发新试次。"""
    r.require(not MANUAL.exists() and not SAFETY.exists(), "当前处于暂停状态")
    for path in {r.ROOT.anchor, Path(sys.executable).anchor, Path.home().anchor}:
        r.require(shutil.disk_usage(path).free >= 10 * 1024**3, "磁盘空间不足 10 GiB，停止派发")


def spec_path(phase):
    """返回规定的 phase 批次文件名，未知名称禁止用于路径拼接。"""
    r.require(phase in r.PHASES, "未登记阶段")
    return BATCHES / (phase + ".json")


def validate_plan():
    """检查研究目标、模型、题单和依赖后返回本轮主协议。"""
    plan = r.read(r.PLAN)
    r.require(plan["base"] == r.BASE and r.digest(r.HOME / "goal.md") == plan["goal"] == r.GOAL
              and plan["tickets"] == r.TICKETS and plan["context_limit_bytes"] == 262144
              and plan["limits"] == r.LIMITS and plan["phases"] == r.CAPS and plan["max_trials"] == 256
              and plan["max_calls"] == 15360 and plan["endpoint"] == r.ENDPOINT and plan["model"] == r.MODEL,
              "实验主协议漂移")
    r.require(plan["roster"] == r.digest(r.ROSTER)
              and plan["selection"] == r.digest(r.HERE / "selection.json")
              and plan["hypotheses"] == r.digest(r.HERE / "preregistration.md")
              and r.digest(r.PLAN) == r.digest(r.HERE / "protocol.json"), "题集、假设或公开协议漂移")
    r.require(plan["python"] == sys.version and all(version(k) == v for k, v in plan["packages"].items()),
              "解释器或依赖漂移")
    return plan


def drivers(phase):
    """返回 phase 所用的调度与评分实现的内容摘要。正式和工单固定各自的检查器。"""
    names = list(DRIVER_FILES)
    if phase in ("formal", "tickets"):
        names.extend(("ticket_worker.py", "ticket_prepare.py", "ticket_receipts.py", "tickets.md"))
    paths = [r.HERE / name for name in names] + [r.ROOT / "evals/versions/paired_results.py",
             r.ROOT / "evals/versions/paired.py", r.ROOT / "src/agent_harness/evaluation/study_versions.py",
             r.HOME / "launch.cjs"]
    if phase in ("formal", "tickets"):
        paths.append(r.HOME / "ticket-plan.json")
    return {path.relative_to(r.ROOT).as_posix(): r.digest(path) for path in paths}


def register(phase, arms, jobs):
    """冻结一轮 phase 的 arms 与最大并发 jobs（1 或 2）。返回计划并拒绝重复或越序注册。"""
    plan = validate_plan()
    info, slots = r.design(phase, arms, plan["cases"])
    path = spec_path(phase)
    r.require(not path.exists() and jobs in (1, 2), "该阶段已登记或并发越界")
    r.require(jobs == 1 or phase != "calibration", "M 校准采用单并发")
    previous = [k for k in r.PHASES if spec_path(k).is_file()]
    if phase == "calibration":
        r.require(not previous, "禁止追补校准")
    else:
        r.require(previous and previous[0] == "calibration"
                  and r.PHASES.index(previous[-1]) < r.PHASES.index(phase), "请按顺序登记研究")
        if phase.startswith("dev"):
            r.require(previous[-1] == ("calibration" if phase == "dev1" else "dev" + str(int(phase[-1]) - 1)),
                      "缺少上轮开发记录")
        if phase == "tickets":
            r.require(previous[-1] == "formal", "独立验收前先完成正式试次")
        if phase in ("formal", "ablation"):
            r.require(any(p.startswith("dev") for p in previous), "缺少候选筛选证据")
        for prior in previous:
            for item in r.read(spec_path(prior))["slots"]:
                r.require((r.TRIALS / item["run"] / "result.json").is_file(), "上一阶段未收齐终态")
    sources = {arm: "H0" if arm == "M" else arm for arm in arms}
    digests = {name: r.digest(r.HOME / (name + ".zip")) for name in set(sources.values())}
    for name, stamp in digests.items():
        r.mount(name, stamp)
    r.require(digests.get("H0", r.BASE) == r.BASE, "H0 不符")
    if phase == "tickets":
        r.require(drivers(phase) == r.read(spec_path("formal"))["driver"], "盲测期间工单或宿主漂移")
        r.require(digests == {k: v for k, v in r.read(spec_path("formal"))["digests"].items()
                              if k in ("H0", "Hstar")}, "独立工单与正式组快照不同")
    spec = dict(protocol=r.digest(r.PLAN), details=info, slots=slots, sources=sources, digests=digests,
                jobs=jobs, driver=drivers(phase), note=r.digest(r.HERE / (phase + ".md")))
    # 留存完整驱动副本，后续故障修复不能抹除既有实验的原始实现。
    for name, stamp in spec["driver"].items():
        target = r.HOME / "drivers" / stamp
        if not target.is_file():
            target.parent.mkdir(exist_ok=True, parents=True)
            with target.open("xb") as stream:
                stream.write((r.ROOT / name).read_bytes())
        r.require(r.digest(target) == stamp, "驱动归档不符")
    r.store(path, spec)
    return spec


def amendment_for(phase):
    """按已封存的 phase 核对计量勘误和驱动存档，返回两份内容一致的记录之一，异常时拒绝恢复。"""
    filename = phase + "-metering.json"
    amendment = r.read(BATCHES / filename)
    changes = amendment["changes"]
    r.require(amendment["batch"] == r.digest(spec_path(phase)) == AMENDED[phase]
              and amendment == r.read(r.HERE / filename) and amendment["generated_again"] == 0
              and set(changes) == {"evals/study-v5/receipts.py", "evals/study-v5/batches.py"}
              and all(r.digest(r.HOME / "drivers" / stamp) == stamp for stamp in changes.values()),
              "计量勘误与原批次或归档不符")
    return amendment


def load_batch(phase):
    """调度前核对 phase 的注册日程、宿主代码和目标，返回只读批次。"""
    plan = validate_plan()
    spec = r.read(spec_path(phase))
    details, slots = r.design(phase, spec["details"]["arms"], plan["cases"])
    expected = spec["driver"]
    if phase in AMENDED:
        expected = {**expected, **amendment_for(phase)["changes"]}
    r.require(details == spec["details"] and slots == spec["slots"]
              and spec["protocol"] == r.digest(r.PLAN) and expected == drivers(phase)
              and spec["note"] == r.digest(r.HERE / (phase + ".md")), "批次与预登记不符")
    r.require(spec["sources"] == {a: "H0" if a == "M" else a for a in details["arms"]}
              and spec["digests"].get("H0", r.BASE) == r.BASE and spec["jobs"] in (1, 2),
              "执行快照不符合分组")
    return spec


if __name__ == "__main__":
    if sys.argv[1] == "seal":
        print(r.seal()["max_calls"])
    elif sys.argv[1] == "capture":
        print(r.capture(sys.argv[2]))
    elif sys.argv[1] == "register":
        print(register(sys.argv[2], sys.argv[4:], int(sys.argv[3]))["details"])
    else:
        print(load_batch(sys.argv[2])["details"])
