"""独立基线的只读材料绑定、正式日程和签发。旧轮次仅作为不可变输入。"""

from importlib import util
import random
import sys
from pathlib import Path
from uuid import uuid5, NAMESPACE_URL

HERE = Path(__file__).resolve().parent  # 新批次的协议和公开投影。
ROOT = HERE.parents[1]  # 项目根目录，来自脚本本身。
HOME = ROOT / ".runtime/baseline-v1"  # 仅本批次可写的本地原件和状态。
PLAN = HOME / "plan.json"  # 首个发单之前封存。
TRIALS = HOME / "trials"  # 一次调用链只对应一个确定性试次目录。
LIB = ROOT / "evals/study-v5"  # 共用旧批次的纯执行和传输实现。
PHASES = ("formal", "tickets")  # 先仓库，后独立工单，最终一次解封。
CAPS = {"formal": 72, "tickets": 12}  # 56 次首试、16 次追加、12 次单臂验收。
ARMS = {"formal": ["H0", "M"], "tickets": ["H0"]}  # 未选出 Hstar，不重复相同源码。
STUDY = "baseline-v1"  # 与上轮 UUID 域不同。
OLD_PROTOCOL = "4e5c8696cdf58bb6e0a5ef3739fb2e0c3fe062f3c77a648770f9fad5c5e9b0db"  # 旧轮次正式保留名单。
OLD_PUBLIC = "4eb3507e3c302ad76b49ba8c3225cd2a51d6fa34ee72f5108d95a1d7af523b78"  # 旧轮次 76 份回执。
CERT = "a0f00d14b2650d37f17941eaccefa2cf906740ad7358451701e89f83459065c5"  # 工单容器预检。


def shared(name):
    """由固定 name 加载旧轮次实现，返回独立模块对象，不对原代码或原批次文件做任何改写。"""
    assert name in {"registry", "dispatch", "worker"}
    info = util.spec_from_file_location("shared_" + name, LIB / (name + ".py"))
    module = util.module_from_spec(info)
    info.loader.exec_module(module)
    return module


base = shared("registry")  # 只复用输入摘要、只写一次存储及 H0 挂载验证。
read, store, sha, digest, require, mount = base.read, base.store, base.sha, base.digest, base.require, base.mount
SEED, BASE, GOAL, TICKETS = base.SEED, base.BASE, base.GOAL, base.TICKETS  # 沿用同一冻结条件。
LIMITS, MODEL, ENDPOINT = base.LIMITS, base.MODEL, base.ENDPOINT  # 生成和容器限额不变。
sys.path.append(str(LIB))
import materials
import ticket_prepare as tp

# 工单接口只能由封存的命题人宿主调用。仅接口读取旧证书，新的运行记录写入 HOME。
tp.r = base
tp.PLAN = base.HOME / "ticket-plan.json"
materials.HOME = HOME
materials.DATA = HOME / "materials"  # 镜像生命周期另记，不追加旧登记。
sys.path.insert(0, str(HERE))


def design(phase, arms, roster):
    """按 phase、arms 和 roster 生成冻结计数与日程。轮次从 1 起，首试全结束后才追加复测。"""
    require(phase in PHASES and arms == ARMS[phase], "未登记组别")
    formal = phase == "formal"
    primary = roster[phase]
    extra = roster["stability"] if formal else []
    require(len(set(primary)) == len(primary) == (28 if formal else 12)
            and len(set(extra)) == len(extra) == (4 if formal else 0)
            and set(extra) <= set(primary), "题单或复测子集异常")
    if not formal:
        require(primary == [f"T{i:02d}" for i in range(1, 13)], "独立工单变动")
    detail = dict(id=phase, kind=phase, arms=arms, planned=30 if formal else 12,
                  eligible=len(primary), stable=len(extra), repeats=3 if formal else 1)
    slots = []
    for repeat in range(1, detail["repeats"] + 1):
        cases = list(primary if repeat == 1 else extra)
        random.Random(f"{SEED}/{phase}/{repeat}").shuffle(cases)
        for pos, key in enumerate(cases):
            first = (SEED + pos + repeat) % len(arms)
            for arm in arms[first:] + arms[:first]:
                run = str(uuid5(NAMESPACE_URL, f"{STUDY}/{phase}/{key}/{arm}/{repeat}"))
                slots.append(dict(run=run, case=key, repeat=repeat, arm=arm, batch=phase))
    require(len({s["run"] for s in slots}) == len(slots) == CAPS[phase], "试次数量不符")
    return detail, slots


def original():
    """核对未解封的原始公告和全部批准边界，返回旧协议。仅使用先前签发的题单。"""
    prior = read(base.PLAN)
    require(digest(base.PLAN) == digest(LIB / "protocol.json") == OLD_PROTOCOL
            and digest(LIB / "published.json") == OLD_PUBLIC and digest(tp.PLAN) == CERT
            and prior["base"] == BASE and prior["goal"] == GOAL and prior["tickets"] == TICKETS
            and prior["model"] == MODEL == "ecnu-plus" and prior["endpoint"] == ENDPOINT
            and prior["limits"] == LIMITS and prior["seed"] == SEED
            and not any((base.HOME / "batches" / (name + ".json")).exists() for name in PHASES),
            "留出集、旧协议或原始快照关系变化")
    return prior


def protocol():
    """从只读的签发材料返回本轮预登记正文，只包含题号和固定参数。"""
    prior = original()
    cases = {key: prior["cases"][key] for key in ("formal", "stability")}
    cases.update(tickets=[f"T{i:02d}" for i in range(1, 13)], dev=[], ablation=[])
    require(not set(cases["formal"]) & set(prior["cases"]["dev"]), "开发与正式题重叠")
    return dict(study=STUDY, cases=cases, base=BASE, goal=GOAL, previous=OLD_PROTOCOL, tickets=TICKETS,
                certificate=CERT, model=MODEL, endpoint=ENDPOINT, limits=LIMITS, seed=SEED, phases=CAPS,
                arms=ARMS, max_trials=84, max_calls=5040, context_limit_bytes=262144, generation_defaults="provider",
                packages=prior["packages"], python=prior["python"], hypotheses=digest(HERE / "preregistration.md"))

