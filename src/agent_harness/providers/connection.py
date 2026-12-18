"""流式和非流式模型共用的建连策略。传输重连不重放已经交给服务器的请求。"""

import asyncio
import ssl
from collections.abc import Callable
from contextvars import ContextVar

import httpx


# 请求协程独享当前运行的观察器，摘要与子任务共用客户端时也不会串账。
connection_observer: ContextVar[Callable[[int, str], None] | None] = ContextVar(
    "connection_observer", default=None)


def certificate_error(error: BaseException) -> bool:
    """在 error 的有界因果链中识别 TLS 验签失败，返回布尔值，不向日志传递异常原文。"""
    visited = set()
    current = error
    for _ in range(16):
        if current is None or id(current) in visited:
            break
        visited.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(current):
            return True
        current = current.__cause__ or current.__context__
    return False


class ConnectionTransport(httpx.AsyncBaseTransport):
    """只恢复建连阶段的瞬断。读写超时、断流、状态码和证书错误原样交给模型适配器。"""

    def __init__(self, inner: httpx.AsyncBaseTransport, observe: Callable[[int, str], None] | None = None):
        """包装 inner 的生命周期；可选 observe 仅接收附加连接序号及异常类名，用于独立评测计数。"""
        self.inner = inner  # 请求头和正文仅由原始传输使用，禁止保存到重连事件。
        self.observe = observe  # 未配置时仍通知当前运行上下文。
        self.reconnections = 0  # 本传输已实际开始的额外连接数，不含退避期间的取消。

    async def __aenter__(self):
        """进入内层连接池并返回当前传输。"""
        await self.inner.__aenter__()
        return self

    async def __aexit__(self, *exc):
        """把退出异常三元组 exc 转给内层传输，返回其退出结果。"""
        return await self.inner.__aexit__(*exc)

    async def aclose(self) -> None:
        """未使用上下文管理器时也释放底层连接池。"""
        await self.inner.aclose()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """发送一次模型 request 并返回原始响应。仅允许 HTTPX 明确标记的建连失败再连两次。

        HTTPX 在拿到连接后才发送请求。额外检查 httpcore 的写入事件，防止自定义传输将
        已经进入发送阶段的故障误报成 ConnectError。等待与重连全程受调用方的单轮期限约束。
        """
        previous = request.extensions.get("trace")
        sent = False

        async def trace(event, info):
            """在写入头之前锁定本请求，原有追踪回调照常接收事件名 event 和参数 info。"""
            nonlocal sent
            if ".send_request_" in event:
                sent = True
            if previous is not None:
                await previous(event, info)

        request.extensions["trace"] = trace
        retries = 0
        try:
            while True:
                try:
                    return await self.inner.handle_async_request(request)
                except (httpx.ConnectError, httpx.ConnectTimeout) as error:
                    if sent or retries >= 2 or certificate_error(error):
                        raise
                    await asyncio.sleep(0.15 * 2 ** retries)
                    retries += 1
                    self.reconnections += 1
                    for callback in (self.observe, connection_observer.get()):
                        if callback is not None:
                            callback(retries, type(error).__name__)
        finally:
            if previous is None:
                request.extensions.pop("trace", None)
            else:
                request.extensions["trace"] = previous


def model_transport(inner: httpx.AsyncBaseTransport | None, verify: ssl.SSLContext) -> ConnectionTransport:
    """为模型传输 inner 统一安装一次策略，None 时用 verify 建立无代理、强验签的连接池。"""
    if isinstance(inner, ConnectionTransport):
        return inner
    if inner is None:
        inner = httpx.AsyncHTTPTransport(verify=verify, trust_env=False, retries=0)
    return ConnectionTransport(inner)
