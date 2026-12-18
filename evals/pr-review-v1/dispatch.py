"""只向已批准的 ECNU 端点发起单次盲审和相交关系复核。所有尝试均可按槽位盘点。"""

import asyncio
import json
from pathlib import Path
import sys
from time import monotonic, time
from types import SimpleNamespace

from filelock import FileLock

sys.path.insert(0,str(Path(__file__).resolve().parent))
import plan as a
from plan import HOME, prep, r
from meter import Meter
from agent_harness.evaluation import review_routes as routes
from agent_harness.evaluation.review_scoring import score, overlaps
from agent_harness.execution.scheduling import HostLimits
from agent_harness.review.analysis import ask
from agent_harness.work.tasks import TaskError

STOP = HOME/"safety.pause"  # 网络状态或用量不完整时停发，已发的请求不重放。


class Reader:
    """单次调用的独立模型访问器，无工具、无共享消息、无跨样本缓存。"""

    def __init__(self, folder, secret, limits, arm):
        """为 folder 的唯一请求使用内存 secret 和宿主 limits；arm 决定是否附加 B 的审阅指令。"""
        self.coordinator = SimpleNamespace(limits=limits)  # 仅并发信号量共享。
        self.run_config = prep.config().freeze_models()  # 每次新建配置，使用实际项目模型适配器。
        self._model_client = None  # 强制走真实 HTTPS 传输。
        self._transport = Meter(folder,1,STOP)  # 同一个 Reader 不可生成第二次。
        self._secret = secret  # 不进入终端、进度文件或命令行。
        self.arm = arm  # A/B 为审阅，J 只判交集。
        self.receipt = {}  # 解析内容无效也保留可核实的消耗。

    def api_key(self, config):
        """只为签发的 config 返回本机提供的会话凭据。"""
        r.require(config.requested_model==prep.MODEL and config.custom_providers[config.provider].endpoint==prep.ENDPOINT,
                  "请求配置漂移")
        return self._secret


async def isolated(manager,config,instruction,facts):
    """透传 manager 与 config，按组只改 instruction，验证审阅及复核各自的 facts 白名单。"""
    r.require(set(facts)==({"pairs"} if manager.arm=="J" else {"problem","diff"}),"请求材料越界")
    if manager.arm=="B":
        instruction += a.B
    elif manager.arm=="J":
        instruction = instruction.replace("人工标注","证据标注")
    out = await ask(manager,config,instruction,facts)
    manager.receipt = {k:out[k] for k in ("model","usage","attempts")}
    return out


routes.ask = isolated  # 仅在隔离进程替换实验入口，底层仍走项目自己的无工具审阅与复核。


def account(reader,folder,elapsed):
    """在 reader 已返回后核实 folder 所有传输记录及 elapsed 秒；缺失计量单列，禁止盲重试。"""
    path = folder/"requests.jsonl"
    r.require(path.is_file(),"尚未发出请求，请核实申请")
    events = [json.loads(line) for line in path.read_bytes().splitlines()]
    starts = [x for x in events if x.get("started")]
    wire = sum(bool(x.get("wire")) for x in events)
    status = [x["status"] for x in events if x.get("peer")]
    r.require(len(starts)==1 and wire<=1 and len(status)<=1,"实际网络请求数异常")
    bill = reader.receipt or reader._transport.account
    usage = bill.get("usage") or {}
    ok = (wire==1 and status==[200] and usage.get("total_tokens",0)>0 and
          usage.get("total_tokens")==usage.get("prompt_tokens",0)+usage.get("completion_tokens",0))
    if not ok:
        STOP.touch()
    return dict(ledger=r.digest(path),sha=starts[0]["request_sha"],status=status,wire=wire,model=bill.get("model"),
                usage=usage,complete=ok,seconds=elapsed)


async def run_phase(folder,arm,secret,limits,item,findings=None):
    """按 arm 执行单次推理，将 folder 中的计量与结论一并封存；J 只复核传入 findings 的位置交集。"""
    target = folder/"result.json"
    if target.exists():
        saved = r.read(target)
        r.require(saved["arm"]==arm and saved["account"]["ledger"]==r.digest(folder/"requests.jsonl"),"计量记录不一致")
        return saved
    folder.mkdir(parents=True,exist_ok=True)
    r.require(not STOP.exists() and not (folder/"requests.jsonl").exists(),"发单待核验")
    reader = Reader(folder,secret,limits,arm)
    start = monotonic()
    data,problem = None,None
    try:
        if arm=="J":
            data,_,problem = await routes.adjudicate(reader,item["defects"],findings,item["bundle"])
        else:
            public = item["public"]
            case = {"draft":{"prompt":public["problem"]}}
            data,_ = await routes.review(reader,case,public["diff"])
            files = {x["path"]:x for x in item["files"]}
            data = [dict(row,valid_position=routes.valid_position(row,files)) for row in data]
    except TaskError as error:
        problem = getattr(error,"code","protocol_error")
        cause = error.__context__
        if reader._transport.count and cause:
            # 只记本地异常类型和公开分类，禁止打印供应商消息或原始请求。
            reader._transport.record(n=1,diagnostic=type(cause).__name__,category=getattr(cause,"code",None))
    result = dict(arm=arm,account=account(reader,folder,monotonic()-start),data=data,error=problem)
    r.put(target,result)
    return result


async def one(plan,slot,secret,limits):
    """运行 plan 的单槽 slot；secret 只在本进程使用，limits 为批内信号量。无交集不产生复核费用。"""
    folder = HOME/"trials"/slot["run"]
    item = a.get(plan["refs"][slot["key"]])
    path = folder/"result.json"
    if path.exists():
        r.require(r.read(path)["slot"]==slot,"试次身份异常")
        return
    r.put(folder/"started.json",dict(slot=slot,at=time()),update=True)
    calibration = slot["arm"]=="J"
    if calibration:
        first = None
        findings = [pair["finding"] for pair in item["calibration"]]
    else:
        first = await run_phase(folder/"review",slot["arm"],secret,limits,item)
        findings = first["data"]
    judge = metrics = None
    if findings is not None:
        labels = item["defects"]
        if overlaps(labels,findings):
            judge = await run_phase(folder/"judge","J",secret,limits,item,findings)
        verdicts = {(row["finding"],row["defect"]):row["verdict"] for row in (judge or {}).get("data") or []}
        if not calibration:
            metrics = score(labels,findings,verdicts)["metrics"]
            same = [(i,j) for (i,j),v in verdicts.items() if v=="same"]
            metrics["duplicate"] = len({i for i,j in same})-metrics["root_hits"]
    r.put(path,dict(slot=slot,review=first,judge=judge,metrics=metrics,at=time()))


async def dispatch(stage,secret):
    """执行签发的 stage。开发先串行确认首个响应，再按原次序入队，每个独立槽位只发一次。"""
    r.require(stage in ("formal","calibrate"),"开发阶段已结束")
    plan = a.load(stage)
    from agent_harness.review import analysis
    from format_protocol import ProtocolClient
    analysis.create_model_client = ProtocolClient
    r.require(secret and secret.isascii() and not STOP.exists(),"模型连接或安全状态需核对")
    slots = plan["slots"]
    size = 3
    limits = HostLimits(asyncio.Semaphore(size),asyncio.Semaphore(1))
    i = 0
    while i<len(slots):
        if (HOME/"pause").exists():
            print("paused",stage,i,flush=True)
            return
        r.require(not STOP.exists(),"模型回执须核对")
        n = size
        # 所有已启动请求都有机会落盘，避免第一条异常取消同批其他回执。
        results = await asyncio.gather(*(one(plan,x,secret,limits) for x in slots[i:i+n]),return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                STOP.touch()
                raise result
        i += len(results)
        print("processed",stage,i,len(slots),flush=True)
    r.require(all((HOME/"trials"/s["run"]/"result.json").exists() for s in slots),"阶段结果不完整")
    r.put(HOME/(stage+"-finished.json"),dict(count=len(slots),sha=r.digest(HOME/(stage+".json"))))


if __name__=="__main__":
    import traceback
    try:
        with FileLock(str(HOME/"dispatch.lock"),timeout=0):
            asyncio.run(dispatch(sys.argv[1],sys.stdin.buffer.read().decode().strip()))
    except Exception as error:
        print("实验停止",type(error).__name__,[(Path(x.filename).name,x.lineno)
              for x in traceback.extract_tb(error.__traceback__)[-7:]],flush=True)
        raise SystemExit(2) from None
