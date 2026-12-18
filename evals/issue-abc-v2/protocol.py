"""十二张合成工单的对照协议。题面只走公开接口，隐藏验收与模型进程分离。"""

import asyncio
import shutil
import sys
from hashlib import sha256
from itertools import permutations
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

HERE = Path(__file__).resolve().parent  # 独立研究目录，避免覆盖历史对照。
ROOT = HERE.parents[1]  # 项目根目录。
HOME = ROOT / ".runtime/issue-abc-v2"  # 仅本地保留日志、源码副本和候选。
SEAL = HERE / "formal-seal.json"  # 仅公布协议、代码、工单目录指纹。
PLAN = HOME / "formal.json"  # 固定三组次序，不从已观察到的效果选择题目。
STOP = HOME / "safety.pause"  # 未决请求、缺失计量和评分异常均暂停。
SEED = "kazami-issue-abc-20261215-1"  # 独立于模型的确定性题序。
SMOKE = ["python", "-m", "unittest", "discover"]  # 原题仓库的公开回归入口。
sys.path[:0] = [str(HERE), str(HERE.parent / "rsi-v1"), str(HERE.parent / "study-v5")]
import roster as r
import freeze as frozen
import prepare as p
import ticket_prepare as tp

# 以下是根据公开文字独立编写的示例。只在 A/C 绑定，命令在模型循环外执行。
PROBES = {
    "T01": ("正席取消立即按候补顺序递补", "import roster\nassert roster.allocate([['+','C','a'],['+','C','b'],['-','C','a']],{'C':1})['C']=={'seated':['b'],'waiting':[]}"),
    "T02": ("键中斜线解码后可继续按列表下标取值", "import paths\nassert paths.lookup({'a/b':[7]},'/a~1b/0')==7"),
    "T03": ("取最早可开会的连续时间段", "import board\nassert board.suggest([[[5,50]],[[20,80]]],0,90,25)=='00:20-00:45'"),
    "T04": ("乱序数据按采样时间、有效期与窗口裁剪", "import readings\nassert readings.integrate([[8,3],[1,2]],3,10,5)==[12,5]"),
    "T05": ("含字面句点的层级键可无损往返", "import keys\nassert keys.split(keys.join(['rack.1','x']))==['rack.1','x']"),
    "T06": ("同权余数按输入顺序发放，不丢分", "import shares\nassert shares.divide(5,[1,1,1])==[2,2,1]"),
    "T07": ("接待入口对原始输入只调用一次可替换的解析器", "import card,desk\nfrom unittest.mock import Mock\ncard.parse=Mock(return_value='AB1234')\nassert desk.admitted(' ! ') is True\ncard.parse.assert_called_once_with(' ! ')"),
    "T08": ("中间库存独立，扣完移除零库存", "import journal\nassert journal.replay({'a':3},[['a',-1],['a',-2]])==[{'a':2},{}]"),
    "T09": ("可注册新渲染器并原样传入消息", "import routes\nassert routes.register('extra',str) is None\nm={'sku':'c'}\nassert routes.render(m,'extra')==str(m)"),
    "T10": ("换日点前的交易归入前一日", "import localday\nassert localday.trading_day('2025-02-03T01:00Z','+00:00',120)=='2025-02-02'"),
    "T11": ("连续两次更名可到达最终编号", "import aliases\nassert aliases.resolve({'a':'b','b':'c'},'a')=='c'"),
    "T12": ("跨块识别 CRLF 并保留 Unicode 行分隔符", "import frames\nassert frames.lines(['a\\r','\\nb','\\u2028c'])==['a','b\\u2028c']"),
}


def schedule():
    """按固定种子对十二题均衡轮换六种组序；返回包含唯一运行编号的 36 个槽位。"""
    orders = list(permutations("ABC"))
    keys = sorted(PROBES, key=rank)
    return [dict(case=k, arm=arm, run=str(uuid5(NAMESPACE_URL, f"{SEED}/{k}/{arm}")))
            for index, k in enumerate(keys) for arm in orders[index % 6]]


def rank(key):
    """用 SEED 和题号 key 计算排序摘要，返回二进制键。"""
    return sha256((SEED + key).encode()).digest()


def material(key):
    """核对 key 的旧目录身份，仅返回公开题面和文件。"""
    certificate = r.read(tp.PLAN)
    return tp.fetch(key, tp.validate_plan(certificate)[key])


def probe(key):
    """返回公开示例 key 的执行参数；独立于模型输出和隐藏评分。"""
    return ["python", "-c", PROBES[key][1]]


def files(tree):
    """返回 tree 下全部运行源码和 ECNU 模型目录的摘要。"""
    return {f.relative_to(tree).as_posix():r.digest(f) for f in sorted((tree / "agent_harness").rglob("*"))
            if f.is_file() and (f.suffix == ".py" or f.name == "ecnu.toml")}


def snapshot():
    """首次固定新版副本，已存在时逐项校验，返回新版指纹。"""
    tree = HOME / "runtime"
    hashes = files(ROOT / "src")
    if not tree.exists():
        for name in hashes:
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / "src" / name, tree / name)
    r.require(files(tree) == hashes, "当前源码或副本发生变化")
    return hashes


def mount(arm, hashes):
    """在独立工作进程按 arm 挂载 hashes 验证过的唯一版本，返回工单执行模块。"""
    r.require("agent_harness" not in sys.modules and arm in "ABC", "运行时已载入")
    if arm == "A":
        frozen.mount(r.HOME, frozen.snapshot(r.HOME))
    else:
        tree = HOME / "runtime"
        r.require(files(tree) == hashes, "新版快照漂移")
        sys.path.insert(0, str(tree))
    import ticket_worker as tw
    import agent_harness
    root = r.HOME if arm == "A" else HOME
    r.require(Path(agent_harness.__file__).resolve().parent == root / "runtime/agent_harness", "运行代码身份不符")
    return tw


def write_files(root, baseline):
    """仅在全新 root 写入公开文件 baseline，不覆盖现有目录。"""
    root.mkdir(parents=True)
    r.require(root.resolve() == root, "工作树出现链接")
    for name, text in baseline.items():
        tp.safe_name(name)
        (root / name).write_bytes(text.encode())


async def isolated(env, root, args):
    """让 env 在断网容器执行工作树 root 上的 args；返回结束码和输出摘要，拒绝运行污染工作树。"""
    from ticket_worker import snapshot as state
    old = state(root)
    result = await env.command(root, ["-c", "", "agent", ".", *args], 30)
    r.require(result["cleanup_status"] in ("complete", "not_needed") and not result.get("timed_out")
              and not result.get("output_limit_exceeded") and result.get("error_code") in (None, "command_nonzero_exit")
              and state(root) == old, "公开检查未干净结束")
    output = result.get("stdout", "") + result.get("stderr", "")
    return dict(exit=result["exit_code"], output_sha=sha256(output.encode()).hexdigest(),
                assertion=any(s in output for s in ("AssertionError", "AttributeError", "NotImplementedError",
                                                     "TypeError", "ValueError", "KeyError")))


async def preflight():
    """使用已封存材料实测十二个基线及公开回归，写入零请求证书；从不读取模型连接。"""
    hashes = snapshot()
    tw = mount("B", hashes)
    plan = r.read(tp.PLAN)
    catalog = tp.validate_plan(plan)
    r.require(set(catalog) == set(PROBES) and p.image_id(plan["image"]) == plan["image"], "固定题目或镜像缺失")
    for key in PROBES:
        dest = HOME / "checks" / (key + ".json")
        if dest.exists():
            check(key, plan)
            continue
        root = HOME / "preflight" / uuid4().hex
        _, baseline = material(key)
        write_files(root / "work", baseline)
        env = tw.TicketEnvironment(root / "process", tw.RunConfig(), plan["image"])
        smoke = await isolated(env, root / "work", SMOKE)
        target = await isolated(env, root / "work", probe(key))
        r.require(smoke["exit"] == 0 and target["exit"] == 1 and target["assertion"], "公开基线不合格 " + key)
        r.put(dest, dict(identity=identity(key, plan), path=root.name, smoke=smoke, target=target, model_requests=0))
        print("checked", key, flush=True)


def identity(key, plan):
    """根据题号 key 及 plan 固定公开示例、基线、镜像和隐藏评分接口的身份。"""
    return dict(case=key, image=plan["image"], source=r.digest(tp.PLAN),
                commands=sha256(tp.canonical([SMOKE, probe(key)])).hexdigest())


def check(key, plan):
    """校验 key 的本批基线探针与 plan 一致，返回不可变证书摘要。"""
    path = HOME / "checks" / (key + ".json")
    cert = r.read(path)
    r.require(cert["identity"] == identity(key, plan) and cert["model_requests"] == 0
              and cert["smoke"]["exit"] == 0 and cert["target"]["exit"] == 1 and cert["target"]["assertion"],
              "公开探针证书变化")
    return r.digest(path)


if __name__ == "__main__":
    asyncio.run(preflight())

