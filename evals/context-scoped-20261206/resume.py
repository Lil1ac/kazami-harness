"""在确认官方链路恢复后跳过已登记的连接失败试次，将未知费用全额预留至批次结束。"""

import asyncio
from pathlib import Path
import runpy
import ssl
import sys
import httpx

from filelock import FileLock
from agent_harness.evaluation.budget import BatchBudget
from agent_harness.evaluation.campaign_budget import atomic_json
from agent_harness.runtime.runner import AgentStopped
from agent_harness.storage.runs import RunStore

from connectivity import check, windows_route
from grading import defer, grade_if_ready

study = runpy.run_path(str(Path(__file__).with_name("run.py")))
OUT, old = study["OUT"], study["old"]


class ObservedTransport(httpx.AsyncHTTPTransport):
    """维持 TLS 验签，只在建立连接期间恢复 TCP/TLS 失败；已发送的 HTTP 请求不重发。"""

    def __init__(self, *args, **kwargs):
        """将建连阶段的重试下沉给 httpcore；仍只有一次产品发单，流和读写中断不重复提交。"""
        kwargs["retries"] = 3
        super().__init__(*args, **kwargs)

    async def handle_async_request(self, request):
        """原样转发当前评测请求；不记录 URL 参数、认证头、请求和响应正文。"""
        sent = False  # 开始写入应用请求头后，任何中断都退出，绝不重发。
        tls_failed = False  # 需要 httpcore 明确报告握手失败，不能仅凭错误名判断。
        async def observe(event, info):
            """接收底层事件名及元数据，只标记应用头开始与 TLS 失败；不记录请求体或凭据。"""
            nonlocal sent, tls_failed
            if event.endswith(".send_request_headers.started") and getattr(info.get("request"), "method", None) != b"CONNECT":
                sent = True
            if event.endswith(".start_tls.failed"):
                tls_failed = True
        request.extensions["trace"] = observe
        for attempt in range(3):
            tls_failed = False
            try:
                return await super().handle_async_request(request)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if sent or not tls_failed or attempt == 2:
                    raise
                print("TLS handshake failed before application headers; reconnecting", flush=True)
                await asyncio.sleep(0.3 * (attempt + 1))


class PoolView(httpx.AsyncBaseTransport):
    """为本批次短生命周期 SDK 客户端共享同一个官方网关 TLS 连接池，每个请求仍通过原预算门禁。"""

    pool = None  # 只在当前运行进程及事件循环创建，结束后统一关闭。

    def __init__(self, **kwargs):
        """保留正常证书校验、禁用环境代理，所有调用均限于官方 HTTPS 连接。"""
        if PoolView.pool is None:
            options = windows_route() if "--windows-route" in sys.argv else {"verify": ssl.create_default_context()}
            PoolView.pool = ObservedTransport(**options, trust_env=False,
                limits=httpx.Limits(max_connections=2, max_keepalive_connections=2, keepalive_expiry=90))

    async def handle_async_request(self, request):
        """只向 ECNU 已批准的目录与推理路由发送原请求，禁止重定向、更换主机或协议。"""
        if (request.url.scheme, request.url.host, request.url.port) != ("https", "chat.ecnu.edu.cn", None):
            raise ValueError("禁止更换 ECNU 连接")
        if request.url.path not in {"/open/api/v1/models", "/open/api/v1/chat/completions"}:
            raise ValueError("禁止更换 ECNU API")
        return await PoolView.pool.handle_async_request(request)

    async def aclose(self):
        """单试次结束后保留已鉴权的 TLS 连接；工作进程退出时再关闭真实连接池。"""
        return None

    @classmethod
    async def discard(cls):
        """丢弃断流后可能仍占用连接名额的旧池；仅在没有在途推理时调用，不重发任何 HTTP 请求。"""
        pool, cls.pool = cls.pool, None
        if pool is not None:
            await pool.aclose()


class CarryBudget(BatchBudget):
    """沿用原峰时费率、阈值和结算；已关闭试次的未知预留保留在总额中，不视为仍在途的新请求。"""

    def authorize(self, run_id: str, turn: int, purpose: str) -> None:
        """为当前运行及轮次写入预留；历史未确认金额始终计入 blocking_reason，绝不释放或重发。"""
        state = self.state
        if reason := self.blocking_reason():
            state["stop_reason"] = reason
            self.save()
            raise AgentStopped("limit_exceeded", reason)
        previous = state["requests"]
        if previous and previous[-1]["status"] == "reserved":
            raise ValueError("仍有在途请求")
        reserved = "reserved_" + self.tariff.unit
        expected = sum(r[reserved] for r in previous if r["status"] == "unknown")
        if state[reserved] != expected:
            raise ValueError("历史预留与逐请求账本不符")
        state["calls_admitted"] += 1
        state[reserved] += self.tariff.reserve
        previous.append({"run_id": run_id, "turn": turn, "purpose": purpose, "status": "reserved",
                         reserved: self.tariff.reserve})
        self.save()


class KeyInput:
    """仅将同项目匿名管道中已读取的一行交给原评测入口；不持久化和回显。"""

    def __init__(self, key: str):
        """保存已交给同一 ECNU 目录检查的合法凭据。"""
        self.value = key

    def isatty(self) -> bool:
        """向原入口标记为匿名管道。"""
        return False

    def readline(self) -> str:
        """一次性取出同项目输入，随后释放本对象持有的引用。"""
        key, self.value = self.value, ""
        return key


def verify_interruption(state: dict) -> dict:
    """核验上一试次已终止且费用未知，返回其记录；认证、配额、费率异常及在途试次不能自动继续。"""
    budget = state["budget"]
    assert state["active"] is None and state["state"] == budget["stop_reason"] == "unknown_usage"
    request = budget["requests"][-1]
    row = state["trials"][-1]
    assert request["run_id"] == row["run_id"] and request["status"] == "unknown" and request["usage"] is None
    assert request["error_code"] == row["stop"] and row["stop"] in {"model_transport", "model_timeout", "model_stream_interrupted", "model_interrupted"}
    history = RunStore.read(OUT / "live/runs", row["run_id"])
    assert history.result and history.result.stop_reason == row["stop"]
    assert len(state["trials"]) <= 108 and len({(r["case"],r["arm"]) for r in state["trials"]}) == len(state["trials"])
    pending = [r for r in budget["requests"] if r["status"] in {"unknown","reserved"}]
    assert all(r["status"] == "unknown" for r in pending)
    assert sum(r["reserved_microcredits"] for r in pending) == budget["reserved_microcredits"]
    return row


def grader_interrupted(state: dict) -> bool:
    """检查最近一个已封账试次是否只待离线评分；不接受在途试次或其他预算停机原因。"""
    return bool(state["trials"] and not state["active"] and not state["budget"]["stop_reason"]
                and state["trials"][-1]["grade"] == "error"
                and state["state"] == (state["trials"][-1]["stop"] or "grader_error"))


async def regrade(state: dict) -> bool:
    """使用冻结的评分器复核同一候选目录，成功时补记分数及交付情况；不重新启动模型。"""
    row = state["trials"][-1]
    folder = OUT / "live" / row["case"] / study["LABEL"][row["arm"]]
    case = old.read_json(study["BASE"] / "checkpoints" / (row["case"] + ".json"))
    result = RunStore.read(OUT / "live/runs", row["run_id"]).result
    assert result and result.stop_reason == row["stop"]
    original = old.read_json(folder / "score.json")
    backup = folder / "score-before-recovery.json"
    if not backup.exists():
        atomic_json(backup, original)
    if "--defer-grading" in sys.argv:
        row["grade"] = defer(case, folder / "work", folder, study["BASE"])["status"]
        return True
    for delay in (0, 15, 45):
        if delay:
            await asyncio.sleep(delay)
        score = await asyncio.to_thread(old.grade, case, folder / "work", folder, study["BASE"])
        if score["status"] in {"passed", "failed"}:
            passed = score["status"] == "passed"
            row.update(grade=score["status"], patch_passed=passed,
                       delivered=bool(passed and row["changed"] and result.execution_status == "completed"
                                      and result.cleanup_status in {"complete","not_needed"} and result.final_answer))
            return True
    return False


async def resume() -> None:
    """连接中断或单轮超时仅消耗原名额。未知用量全额占用原预算；校验已终止后继续其他题，不重跑。"""
    path = OUT / "live.json"
    key = sys.stdin.readline().strip()
    entry = study["execute"]
    entry.__globals__["BatchBudget"] = CarryBudget
    if "--defer-grading" in sys.argv:
        old.grade = grade_if_ready
    httpx.AsyncHTTPTransport = PoolView
    if not path.is_file():
        for delay in (0, 10, 20, 40, 60):
            await asyncio.sleep(delay)
            await PoolView.discard()
            if await check(key, directory_only=True):
                break
        else:
            return
        sys.stdin = KeyInput(key)
        await entry("live")
    while True:
        state = old.read_json(path)
        if not (state["state"] == "unknown_usage" or grader_interrupted(state)):
            break
        cause = state["state"]
        row = verify_interruption(state) if cause == "unknown_usage" else state["trials"][-1]
        budget = state["budget"]
        snapshot = OUT / f"stop-before-recovery-{len(state['trials']):03}.json"
        if not snapshot.exists():
            atomic_json(snapshot, state)
        if row["grade"] == "error" and not await regrade(state):
            return
        # 网络故障时仅检查目录及无凭据空请求，等待期间不登记新试次和用量。
        for delay in (0, 10, 20, 40, 60, 60, 60, 60, 60, 60):
            if delay:
                await asyncio.sleep(delay)
            await PoolView.discard()
            if await check(key, directory_only=True):
                break
        else:
            return
        state.setdefault("recovery_history", []).append({"skipped_run": row["run_id"], "cause": row["stop"] if cause == "unknown_usage" else "grader_error",
            "preserved_microcredits": budget["reserved_microcredits"],
            "start_after_slots":len(state["trials"]), "network":"windows_loopback_verified_tls" if "--windows-route" in sys.argv else "direct",
            "change": "不重发已用试次，保留完整预留并使用相同的逐请求时间和费用边界"})
        budget["stop_reason"], state["state"] = None, "running"
        atomic_json(path, state)
        sys.stdin = KeyInput(key)
        await entry("live")
    await PoolView.discard()


if __name__ == "__main__":
    with FileLock(str(OUT / "batch.lock"), timeout=0):
        asyncio.run(resume(), loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else None)
