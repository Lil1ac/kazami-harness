"""固定执行代码、样本次序、审阅/修复实验身份。公开信息不包含候选答案或密钥。"""

from collections import Counter
from itertools import permutations
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5
import sys
from importlib import metadata

sys.path.insert(0, str(Path(__file__).resolve().parent))
import roster as r
import prepare as p

GROUPS = {"A": None, "B": "after_write", "C": "reserve"}  # 主比较 C−A，A 仍接收工单。
STAGES = {"dev": 18, "formal": 504, "ablation": 48}  # 真实执行上限，稳定性与首试同一题但独立目录。


def snapshot(base):
    """只返回预检启动前已封存的 base 源码清单；日常工单分支不会被重新读入。"""
    r.require(r.digest(base/"sources.json")=="3fd085535fceb0ab363d586c73f70db2308c30bab1b3223316a9d9b09c52a43a",
              "运行时清单变化")
    r.require(r.digest(base/"dependencies.json")=="612b65db37ca7b5c2578449ce979b8b3e625323f99b6f523f3e234187ffff059",
              "版本基准变化")
    installed = {dist.metadata["Name"].lower():dist.version for dist in metadata.distributions()}
    expected = {k.lower():v for k,v in r.read(base/"dependencies.json").items()}
    r.require(installed == expected, "评测依赖版本漂移")
    return r.read(base/"sources.json")


def mount(base, hashes):
    """逐文件核验 base 的冻结模块集合 hashes，将其置于本次独立解释器的首个导入位置。"""
    tree = base/"runtime"
    r.require(r.digest(tree/"agent_harness"/"ecnu.toml")=="7d5319d93f7dc95a197a1ebedc32e843b29339aeba7a5ad19c86ef081bc96454",
              "默认模型目录变化")
    actual = {p.relative_to(tree).as_posix():r.digest(p) for p in tree.rglob("*.py")}
    r.require(actual == hashes == snapshot(base) and "agent_harness" not in sys.modules, "冻结源码完整性异常")
    sys.path.insert(0, str(tree))
    import agent_harness
    r.require(Path(agent_harness.__file__).resolve().parent == tree/"agent_harness","核心导入目录异常")


def check(key):
    """在派发前检查 key 的双侧环境证书和零请求证明，返回索引加决定文件摘要。"""
    path = p.DECISIONS/(key+".json")
    d = r.read(path)
    r.require(d["case"] == key and d["status"] == "passed", "题目未获准 " + key)
    file = r.RUNS/".evaluations"/d["report"]/"preflight-certificate.json"
    r.require(r.digest(file) == d["certificate"] and r.read(file)["external_model_requests"] == 0,
              "证书发生变化 " + key)
    return dict(d,sha=r.digest(path))


def schedule(stage, ids, repeats):
    """为 stage 中的 ids 平衡组序并安排额外两轮 repeats，返回全局唯一的固定槽位列表。"""
    orders = list(permutations("ABC" if stage != "ablation" else "DE"))
    slots = []
    for i,key in enumerate(ids):
        for repeat in range(3 if key in repeats else 1):
            # 首试同位置均衡，复测循环移位；同题使用同一个镜像、全新的会话与工作副本。
            arms = orders[i % len(orders)]
            for arm in arms[repeat:] + arms[:repeat]:
                run = str(uuid5(NAMESPACE_URL, f"{r.SEED}/{stage}/{key}/{repeat}/{arm}"))
                slots.append(dict(case=key,arm=arm,repeat=repeat,run=run))
    r.require(len(slots) == len({row["run"] for row in slots}) == STAGES[stage],"不完整的试次计划")
    return slots


def driver_hashes():
    """冻结运行与调度代码，统计和页面可在不修改运行器的情况下追加。"""
    return {name:r.digest(r.HERE/name) for name in ("roster.py","prepare.py","freeze.py","worker.py","meter.py","dispatch.py","isolated.py")}


def create(stage):
    """仅在确定全部可运行的题号后一次性签发 stage，不读正式模型得分。"""
    order = r.registry()
    invalid = {f.stem for f in p.DECISIONS.glob("*.json") if r.read(f)["status"] == "rejected"}
    cases, extra = r.choose(order,invalid)
    repeats = []
    if stage == "dev":
        cases = r.DEV
    elif stage == "formal":
        r.require((r.HOME/"pilot-verified.json").exists(), "开发阶段尚未验收")
        repeats = sorted(cases,key=lambda k:r.rank("stability/"+k))[:24]
    else:
        r.require(stage == "ablation" and r.read(r.HOME/"ablation-gate.json")["execute"], "消融条件未达成")
        frozen = load("formal")["checks"]
        cases = [k for k in order["catalog"] if k not in invalid and k not in frozen and k not in r.DEV][:24]
    checks = {key:check(key) for key in cases}
    for key in cases:
        p.material(order,key)
    groups = GROUPS if stage != "ablation" else {"D":"after_write","E":"reserve"}
    plan = dict(stage=stage,selection=r.digest(r.ORDER), preregistration=order["registration"],
                model=p.MODEL,endpoint=p.ENDPOINT,limits=p.LIMITS,groups=groups,checks=checks,
                snapshot=snapshot(r.HOME), drivers=driver_hashes(),repeats=repeats,
                slots=schedule(stage,cases,repeats))
    path = r.HOME/(stage+".json")
    summary = dict(stage=stage,sha=r.put(path,plan),total=len(plan["slots"]),selection=plan["selection"],
                   model=plan["model"],limits=p.LIMITS,groups=groups,stable=repeats,
                   by_repo=Counter(order["catalog"][k]["repo"] for k in cases),
                   by_tier=Counter(order["catalog"][k]["tier"] for k in cases))
    r.put(r.HERE/(stage+"-seal.json"),summary)
    return summary


def load(stage):
    """核验 stage 的签发摘要、执行配置和模型白名单，返回完整冻结协议。"""
    path = r.HOME/(stage+".json")
    r.require(stage in STAGES and r.digest(path) == r.read(r.HERE/(stage+"-seal.json"))["sha"],"协议摘要变化")
    plan = r.read(path)
    drivers=plan["drivers"]
    if stage=="dev":
        proof=r.read(r.HERE/"dev-isolation.json")
        archived=r.HOME/"driver-history"/"dev-original"
        r.require(proof["base"]==r.digest(path) and all(r.digest(archived/name)==digest for name,digest in drivers.items()),
                  "开发原件不可核验")
        drivers=proof["drivers"]
    r.require(plan["stage"] == stage and plan["selection"] == r.digest(r.ORDER)
              and plan["limits"] == p.LIMITS and drivers == driver_hashes()
              and plan["model"] == p.MODEL and plan["endpoint"] == p.ENDPOINT, "冻结配置发生变化")
    return plan


if __name__ == "__main__":
    print(create(sys.argv[1]))
