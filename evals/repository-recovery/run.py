"""两份冻结源码、同一收费账本、逐题首次试次的三组仓库评测入口。"""

import argparse
import asyncio
from datetime import UTC, datetime
import hashlib
import json
import os
import re
import ssl
from pathlib import Path
import subprocess
import sys
import time
from threading import Timer
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_URL, uuid4, uuid5
from zipfile import ZipFile

from filelock import FileLock
import httpx

ROOT = Path(__file__).resolve().parents[2]  # 产品仓库；冻结代码在独立目录导入。
DATA = ROOT / ".runtime/hv3"  # 本次独享的材料、报告、槽位和账本。
PLAN = Path(__file__).with_name("protocol.json")  # 修改前已封存的题单和组序。
ARCHIVE = DATA / "baseline/AgentHarness.zip"  # 旧版 Git 源码归档。
PATCH = ROOT / "output/repository-recovery-20261119/harness-changes.patch"  # 已验收的新旧差异。
CONFIG = ROOT / "evals/swe-three-arm/deepseek.toml"  # 各组通用的模型配置。
RUNS = DATA / "r"  # 保留实际运行、评分与模型轨迹。
ARMS = {"baseline": "C", "candidate": "C", "mini": "A"}  # 运行版本与原生策略名分开。
PROTOCOL_HASH = "8aad2904668b9283f52c9868d4b771b67b30b703fdfa46deb0b6b4854e35ab53"
PATCH_HASH = "c5cef41d2886b952ca4776f89fb6ee031be393ef95a97d10a5dc0903d7fa6cb2"
WITHHELD = {"django__django-13551": "未运行凭证失效漏洞的自主复现"}  # 保留原样本和分母。
NETWORK_ENDPOINT = "https://api.deepseek.com/v1/chat/completions"  # 本轮三个执行组唯一获准的上游地址。


def windows_loopback_proxy() -> str:
    """返回 Windows 当前启用的回环 HTTP 代理地址；未配置或不是本机端口则停止。"""
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as settings:
        enabled = winreg.QueryValueEx(settings, "ProxyEnable")[0]
        server = winreg.QueryValueEx(settings, "ProxyServer")[0]
    match = re.fullmatch(r"(?:127\.0\.0\.1|localhost):([0-9]{1,5})", server) if isinstance(server, str) else None
    if enabled != 1 or not match or not 1 <= int(match[1]) <= 65535:
        raise ValueError("没有已启用且可验证的本机回环 HTTP 代理")
    return "http://" + server


def approved_proxy() -> str:
    """核对本轮补充协议与当前系统代理，返回冻结地址；发现漂移即停止。"""
    agreement = read(DATA / "proxy-resume/decision.json")
    address = windows_loopback_proxy()
    if (agreement["proxy"] != address or agreement["freeze_sha256"] != sha(DATA / "campaign-freeze.json")
            or agreement["endpoint"] != NETWORK_ENDPOINT):
        raise ValueError("出口或原始冻结清单与批准记录不一致")
    return address


class PaidProxyTransport(httpx.AsyncHTTPTransport):
    """三组共用的真实 HTTPS 传输，仅允许固定模型入口；连接出错时先持久化停止标记。"""

    def __init__(self, address: str, case: str, arm: str):
        """address 为已批准的回环代理 URL，case 和 arm 标注故障所属试次；禁止 HTTP 重试。"""
        super().__init__(proxy=address, trust_env=False, verify=ssl.create_default_context(), retries=0)
        self.case = case  # 冻结题号，仅用于暂停回执。
        self.arm = arm  # 发生故障的执行组。

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """向固定 HTTPS 入口发送 request；返回原始响应，传输异常落盘并继续上抛。"""
        if request.method != "POST" or str(request.url) != NETWORK_ENDPOINT:
            raise ValueError("正式传输拒绝未冻结的模型地址或方法")
        try:
            return await super().handle_async_request(request)
        except httpx.TransportError as error:
            stop_connection(self.case, self.arm, type(error).__name__)
            raise


def stop_connection(case: str, arm: str, reason: str) -> None:
    """将 case、arm 和无敏感信息的 reason 写入全局暂停标记，后续进程拒绝发单。"""
    from agent_harness.evaluation.campaign_budget import atomic_json
    atomic_json(DATA / "pause.json", {"at": datetime.now(UTC).isoformat(), "case": case, "arm": arm,
                                      "reason": reason, "resume_authorized": False})


async def worker_wake_probe() -> dict:
    """核对当前事件循环能否及时收到后台线程通知；返回就绪状态及唤醒延迟秒数，无网络或计费副作用。"""
    loop = asyncio.get_running_loop()
    reply = loop.create_future()
    timeout = 3.0  # 回环连接损坏时，仍由同一事件循环的定时器结束检查。

    def deliver(sent: float | None) -> None:
        """sent 是线程发出通知时的单调秒数；None 表示只有诊断定时器唤醒了循环。"""
        if not reply.done():
            elapsed = time.monotonic() - sent if sent is not None else None
            reply.set_result({"ready": elapsed is not None and elapsed < timeout - .25, "seconds": elapsed})

    def signal() -> None:
        """在线程内通知已进入等待的工作循环，重走仓库快照完成时的唤醒路径。"""
        loop.call_soon_threadsafe(deliver, time.monotonic())

    guard = loop.call_later(timeout, deliver, None)
    sender = Timer(.1, signal)
    sender.start()
    try:
        return await reply
    finally:
        guard.cancel()
        sender.cancel()
        sender.join()


def run_worker(job):
    """运行一次宿主工作协程 job 并返回其结果；异常传播，退出时回收线程池和事件循环。

    Windows Proactor 的本机通知连接若被重置，线程仍能将完成回调入队，但无法叫醒无限等待
    的 IOCP。保留一个单调定时器，直到 Runner 完成线程池关闭，确保已入队的回调能被取出。
    """
    with asyncio.Runner() as runner:
        if sys.platform == "win32":
            loop = runner.get_loop()

            def schedule_tick() -> None:
                """让空闲 IOCP 的单次等待最多持续四分之一秒；不重试任务、网络请求或线程工作。"""
                loop.call_later(.25, schedule_tick)

            schedule_tick()
        return runner.run(job)


async def check_connection(endpoint: str, transport: httpx.AsyncBaseTransport | None = None) -> dict:
    """对冻结 endpoint 做一次无认证空 POST，返回握手阶段和安全错误码。

    transport 默认使用直连、系统证书和主机名验证；测试时可注入模拟传输。仅接受本轮固定端点。
    """
    if endpoint != NETWORK_ENDPOINT:
        raise ValueError("模型入口与冻结对照不符")
    receipt = {"at": datetime.now(UTC).isoformat(), "ready": False, "stage": "TCP", "peer_ip": None,
               "http_status": None, "errors": [], "inference_requests": 0}

    async def trace(event: str, fields: dict) -> None:
        """从 httpcore 的 event 更新握手阶段；fields 可能含请求细节，回执只保存阶段名。"""
        if event == "connection.connect_tcp.complete":
            sock = fields["return_value"].get_extra_info("socket")
            if sock is not None:
                try:
                    receipt["peer_ip"] = sock.getpeername()[0]
                except OSError:
                    pass  # 对端刚断开时仍保留真正的传输异常。
        elif event in {"connection.start_tls.started", "connection.start_tls.failed"}:
            receipt["stage"] = "TLS"
        elif event == "connection.start_tls.complete":
            receipt["stage"] = "HTTP"

    try:
        async with asyncio.timeout(12), httpx.AsyncClient(
            trust_env=False, follow_redirects=False, verify=ssl.create_default_context(), timeout=8, transport=transport,
        ) as client:
            response = await client.post(endpoint, json={}, extensions={"trace": trace})
            receipt.update(stage="HTTP", http_status=response.status_code, ready=response.status_code == 401)
    except (httpx.RequestError, OSError, TimeoutError) as exc:
        cause = exc
        seen = set()
        while cause is not None and id(cause) not in seen:
            seen.add(id(cause))
            receipt["errors"].append({"type": type(cause).__name__, "errno": getattr(cause, "errno", None),
                                      "winerror": getattr(cause, "winerror", None), "verify_code": getattr(cause, "verify_code", None)})
            cause = cause.__cause__ or cause.__context__
    return receipt


def require_connection(receipt: dict, path: Path) -> None:
    """将本次免费 receipt 单独写入 path；意外状态抛异常，调用方不得开试次或预留费用。"""
    from agent_harness.evaluation.campaign_budget import atomic_json
    atomic_json(path, receipt)
    if not receipt["ready"]:
        raise RuntimeError(f"免费连接检查未通过（{receipt['stage']}），详见 {path}")


def read(path: Path) -> dict:
    """读取宿主 path 中的 JSON 原件并返回，不回填缺失试次。"""
    return json.loads(path.read_bytes())


def sha(path: Path) -> str:
    """返回 path 原始文件字节的 SHA-256。"""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def materialize() -> None:
    """从核对过的归档重建并封存两份可导入源码；续跑时验证源码与清单完全一致。"""
    plan = read(PLAN)
    if (sha(PLAN) != PROTOCOL_HASH or sha(PATCH) != PATCH_HASH or sha(CONFIG) != plan["config_sha256"]
            or sha(ARCHIVE) != plan["baseline_archive_sha256"]):
        raise ValueError("源码、配置或题单与已批准版本不符")
    from agent_harness.evaluation.campaign_budget import atomic_json
    for name in ("baseline", "candidate"):
        tree = DATA / "versions" / name
        manifest = tree.with_suffix(".json")
        if not manifest.exists():
            tree.mkdir(parents=True, exist_ok=False)
            with ZipFile(ARCHIVE) as source:
                source.extractall(tree)
            if name == "candidate":
                subprocess.run(["git", "apply", str(PATCH)], cwd=tree, check=True,
                               env={**os.environ, "GIT_CEILING_DIRECTORIES": str(tree.parent)})
        hashes = {p.relative_to(tree).as_posix(): sha(p) for p in sorted((tree / "src").rglob("*.py"))}
        if manifest.exists() and read(manifest) != hashes:
            raise ValueError("已封存源码被改动：" + name)
        if not manifest.exists():
            atomic_json(manifest, hashes)
    from importlib.metadata import distribution
    dist = distribution("mini-swe-agent")
    native = {str(p): sha(p.locate()) for p in dist.files if p.parts[0] == "minisweagent" and p.suffix in {".py", ".yaml"}}
    if dist.version != "2.4.6" or not native:
        raise ValueError("外部执行器版本不匹配")
    stamp = {"protocol": PROTOCOL_HASH, "archive": sha(ARCHIVE), "patch": PATCH_HASH, "config": sha(CONFIG),
             "runtime": {name: sha(DATA / "versions" / (name + ".json")) for name in ("baseline", "candidate")},
             "native": native, "max_usd": 6, "calls_per_slot": 60, "seconds_per_slot": 1200, "usd_per_slot": 1}
    dest = DATA / "campaign-freeze.json"
    if dest.exists() and read(dest) != stamp:
        raise ValueError("本轮版本或配额发生变化")
    if not dest.exists():
        atomic_json(dest, stamp)
    (DATA / "w").mkdir(exist_ok=True)


def launch(mode: str, case: str, arm: str) -> None:
    """在独立进程中载入 arm 对应源码处理 case；mode 指定预检或正式运行。"""
    subprocess.run([sys.executable, str(Path(__file__).resolve()), mode, case, arm], cwd=ROOT, check=True)


async def worker(mode: str, case: str, arm: str) -> None:
    """按冻结题号 case 和组别 arm 运行；mode 为 check 时只做仓库预检，network 系列只查网络。

    live 在本进程免费检查通过后才登记试次、进入收费路径。诊断写独立回执；传输失败向上抛错停止。
    """
    if mode == "live" and (DATA / "pause.json").exists():
        print("campaign_paused", flush=True)
        return
    version = "baseline" if arm == "baseline" else "candidate"
    tree = DATA / "versions" / version / "src"
    sys.path.insert(0, str(tree))
    import agent_harness
    from agent_harness.config import load_config
    from agent_harness.evaluation.budget import USD_PICOS
    from agent_harness.evaluation.campaign_budget import atomic_json
    from agent_harness.evaluation.engine import evaluate
    from agent_harness.evaluation.models import Experiment, preset_groups
    if not Path(agent_harness.__file__).resolve().is_relative_to(tree):
        raise RuntimeError("执行器未从指定归档载入")
    folder = DATA / "slots" / case
    cert = folder / ("check-" + version + ".json")
    cfg = load_config(CONFIG)
    probe = mode == "check"
    group = ARMS[arm]
    exp = Experiment(split="test", groups=preset_groups([group]), max_model_calls=60,
                     max_cost_cents=100, max_known_tokens=10**9, grader_timeout_seconds=600)
    suite = DATA / "cases" / case / "suite.json"
    row = next(r for r in read(PLAN)["cases"] if r["instance_id"] == case)
    if sha(suite.with_name("record.json")) != row["record_sha256"] or case in WITHHELD:
        raise ValueError("该题不满足固定执行条件")
    if (cfg.limits.max_model_turns, cfg.limits.run_timeout_seconds, cfg.limits.max_http_attempts_per_turn) != (60, 1200, 1):
        raise ValueError("单试次限额不匹配")
    options = {}
    key = ""
    slot = folder / arm
    if not probe:
        if mode == "live" and (slot / "started.json").exists():
            raise ValueError("该组已有首次登记，禁止重发")
        # 从正式 worker 发起冷连接，避免独立 Python 进程的阳性结果代替本进程的握手。
        endpoint = cfg.custom_providers[cfg.provider].endpoint
        if mode in {"network-system", "live"}:
            address = approved_proxy() if mode == "live" else windows_loopback_proxy()
            route = httpx.AsyncHTTPTransport(proxy=address, trust_env=False,
                                             verify=ssl.create_default_context(), retries=0)
            receipt = await check_connection(endpoint, route)
            receipt["route"] = "windows_loopback"
        else:
            receipt = await check_connection(endpoint)
            receipt["route"] = "direct"
        location = DATA / "connection-checks" / case / arm / (str(uuid4()) + ".json")
        if mode in {"live", "network-system"} and receipt["ready"]:
            receipt["worker_wake"] = await worker_wake_probe()
            if not receipt["worker_wake"]["ready"]:
                receipt.update(ready=False, stage="worker_wake")
        if mode == "live" and not receipt["ready"]:
            stop_connection(case, arm, "free_probe_" + receipt["stage"])
        require_connection(receipt, location)
        if mode in {"network", "network-system"}:
            print("HTTP", receipt["http_status"], location, flush=True)
            return
        slot.mkdir(parents=True, exist_ok=True)
        seal = sha(DATA / "campaign-freeze.json")
        from interrupted_budget import ResumedCampaignBudget
        budget = ResumedCampaignBudget(DATA / "ledger.json", seal, total_limit=6 * USD_PICOS, total_calls=3600,
                                phases={"formal": (6 * USD_PICOS, 3600)})
        budget.bind("formal", {}, lambda: None)
        if budget.blocking_reason():
            print("budget stop", budget.blocking_reason(), flush=True)
            return
        key = os.environ["DEEPSEEK_API_KEY"]
        run_id = str(uuid5(NAMESPACE_URL, f"{seal}/{case}/{arm}"))
        schedule = [{"case_id": case, "strategy": group, "repeat": 0, "run_id": run_id}]

        def checkpoint(report: dict) -> None:
            """保留当下 report ID，崩溃恢复时只能查询原试次。"""
            atomic_json(slot / "progress.json", {"id": report["id"], "state": report["state"]})

        options = dict(required_preflight=read(cert)["id"], campaign_budget=budget, campaign_phase="formal",
                       frozen_schedule=schedule, progress=checkpoint, transport=PaidProxyTransport(address, case, arm))
        with (slot / "started.json").open("x", encoding="utf-8") as marker:
            json.dump({"run_id": run_id, "arm": arm, "runtime": version, "route": "windows_loopback",
                       "decision_sha256": sha(DATA / "proxy-resume/decision.json"), "probe": str(location)}, marker)
    with TemporaryDirectory(dir=DATA / "w", prefix="t") as work:
        report = await evaluate(suite, cfg, exp, RUNS, Path(work), key, preflight_only=probe,
                                swe_python=ROOT / ".runtime/swe-env/Scripts/python.exe", **options)
        receipt = {"id": report["id"], "state": report["state"], "reason": report.get("stop_reason"),
                   "error": report.get("preflight_error"), "environment": report["environments"].get(case)}
        atomic_json(cert if probe else slot / "result.json", receipt)
        print(mode, case, arm, receipt["state"], receipt["reason"],
              [trial["grade"]["status"] for trial in report["trials"]], flush=True)


def campaign() -> None:
    """串行处理冻结顺序，分别核验旧新环境并共用总预算；已有首次槽位绝不重启。"""
    if (DATA / "pause.json").exists():
        print("campaign_paused", flush=True)
        return
    from agent_harness.evaluation.campaign_budget import atomic_json
    materialize()
    for row in read(PLAN)["cases"]:
        case = row["instance_id"]
        folder = DATA / "slots" / case
        folder.mkdir(parents=True, exist_ok=True)
        if case in WITHHELD:
            atomic_json(folder / "unrun.json", {"reason": WITHHELD[case]})
            continue
        if all((folder / arm / "started.json").exists() for arm in row["order"]):
            continue
        for version in ("baseline", "candidate"):
            cert = folder / ("check-" + version + ".json")
            if not cert.exists():
                print("preflight", case, version, flush=True)
                launch("check", case, version)
            if read(cert)["state"] != "preflight_passed":
                break
        else:
            if read(folder / "check-baseline.json")["environment"] != read(folder / "check-candidate.json")["environment"]:
                raise ValueError("配对镜像、源码或评分规格不一致：" + case)
            for arm in row["order"]:
                slot = folder / arm
                if (slot / "started.json").exists() or (slot / "result.json").exists():
                    continue
                print("slot", case, arm, flush=True)
                launch("live", case, arm)
                ledger = read(DATA / "ledger.json")
                if ledger["stop_reason"] or not (slot / "result.json").exists():
                    print("campaign stopped", ledger["stop_reason"], ledger["calls_admitted"], flush=True)
                    return
                if read(slot / "result.json")["reason"] in {"cleanup_unconfirmed", "budget_checkpoint_error"}:
                    raise RuntimeError("需核对宿主清理或账本原件")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["campaign", "materialize", "check", "network", "network-system", "live"])
    parser.add_argument("case", nargs="?")
    parser.add_argument("arm", nargs="?", choices=ARMS)
    args = parser.parse_args()
    if args.mode in {"campaign", "materialize"}:
        with FileLock(str(DATA / "paid-campaign.lock"), timeout=0):
            campaign() if args.mode == "campaign" else materialize()
    else:
        if args.case not in {r["instance_id"] for r in read(PLAN)["cases"]} or args.case in WITHHELD or not args.arm:
            parser.error("须指定可运行的冻结题号和执行组")
        if args.mode in {"network", "network-system"}:
            run_worker(worker(args.mode, args.case, args.arm))
        elif args.mode == "check":
            version = "baseline" if args.arm == "baseline" else "candidate"
            folder = DATA / "slots" / args.case
            folder.mkdir(parents=True, exist_ok=True)
            with FileLock(str(folder / ("check-" + version + ".lock"))):
                if not (folder / ("check-" + version + ".json")).exists():
                    run_worker(worker(args.mode, args.case, args.arm))
        else:
            with FileLock(str(DATA / "single-model-writer.lock"), timeout=0):
                run_worker(worker(args.mode, args.case, args.arm))
