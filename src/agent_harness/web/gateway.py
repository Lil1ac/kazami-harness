"""本地单目标网关。静态页面来自客户端安装包，API 和事件转交给已配置的独立执行端。"""

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import re
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
import anyio
import httpx

from agent_harness.config import ConfigurationError
from agent_harness.web.api import install_frontend
from agent_harness.web.node import NAME, credential


@dataclass(frozen=True)
class Target:
    """宿主维护的唯一受信地址，网页不能设置转发位置或获知密钥。"""

    url: str  # 仅接受 TLS 源或已受保护的本机转发端口。
    name: str  # 操作前明确核对的节点标识。
    token: str = field(repr=False)  # 每台客户端只使用一份连接身份，绝不注入网页。
    role: str  # 本机明确申请的角色，必须和执行端识别出的凭据一致。

    def headers(self) -> dict[str, str]:
        """生成指向固定节点的请求头，页面、下载与重连沿用同一身份，不接受调用方覆盖。"""
        return {"authorization": "Bearer " + self.token, "x-kazami-worker": self.name,
                "x-kazami-role": self.role, "accept-encoding": "identity"}

    @classmethod
    def load(cls, url: str, name: str, *, viewer: bool = False) -> "Target":
        """校验 url 和 name，按 viewer 读取操作或只读令牌，失败不回显原地址。"""
        try:
            parts = urlsplit(url)
            if (not re.fullmatch(NAME, name) or not parts.hostname or parts.username is not None or parts.password is not None
                    or parts.path not in {"", "/"} or parts.query or parts.fragment or parts.port == 0
                    or not re.fullmatch(r"[a-zA-Z0-9.-]+(?::[0-9]{1,5})?", parts.netloc)
                    or not url.isascii() or not url.isprintable() or url != url.strip()
                    or (parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname == "127.0.0.1" and parts.port))):
                raise ValueError
        except ValueError:
            raise ConfigurationError("连接地址必须是 HTTPS 源或带端口的 http://127.0.0.1，且必须指定合法节点名。") from None
        key = "KAZAMI_WORKER_VIEWER_TOKEN" if viewer else "KAZAMI_WORKER_TOKEN"
        return cls(url.rstrip("/"), name, credential(key), "viewer" if viewer else "operator")


def failure(status: int, code: str, message: str) -> JSONResponse:
    """返回 status 和受控 code、message，不向浏览器暴露连接异常、内网地址或认证头。"""
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status, headers={"Cache-Control": "no-store"})


def create_gateway(config, target: Target, *, desktop=None, transport=None) -> FastAPI:
    """从 config 加载本地前端，将同源 API 交给 target，desktop 可额外校验原生会话。

    transport 只供离线测试替换，默认使用系统 TLS 校验。关闭客户端仅关连接，不终止远程作业或发送取消信号。
    """
    @asynccontextmanager
    async def lifespan(app):
        """为 app 维护连接池；每条长连接独立持有上游响应，退出后统一关闭。"""
        async with httpx.AsyncClient(base_url=target.url, transport=transport, follow_redirects=False, trust_env=False,
                                     timeout=httpx.Timeout(180, connect=8, pool=10)) as client:
            app.state.remote = client
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    install_frontend(app, config)
    if desktop:
        from agent_harness.desktop.worker_files import install_transfers
        install_transfers(app, desktop, target, failure)

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        """在转发 request 前核对回环入口、浏览器来源和桌面会话，call_next 仅在通过后执行。"""
        if request.url.hostname not in {"127.0.0.1", "localhost", "testserver"}:
            return failure(400, "invalid_host", "执行网关只接受本机地址。")
        if desktop and not desktop.authorized(request):
            return failure(403, "desktop_session_required", "请从桌面窗口操作。")
        origin = request.headers.get("origin")
        if (request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}
                or origin is not None and origin != f"{request.url.scheme}://{request.url.netloc}"):
            return failure(403, "cross_origin_forbidden", "请从本机同源工作台访问。")
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        return response

    @app.api_route("/api/{resource:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"])
    async def forward(request: Request, resource: str):
        """转发 resource 的原查询和请求体，固定源与凭据。只转交受信响应头，SSE 和补丁使用流式传输。"""
        if resource.startswith("desktop/"):
            return failure(403, "worker_forbidden", "节点连接不允许其他本机操作。")
        if (not resource or any(ch in resource for ch in "\\?#%") or any(part in {"", ".", ".."} for part in resource.split("/"))
                or any(ord(ch) < 32 for ch in resource)):
            return failure(400, "worker_path", "节点请求路径无效。")
        headers = {k: v for k, v in request.headers.items() if k in {"content-type", "accept", "last-event-id"}}
        headers.update(target.headers())
        # 路径和查询分别设置，不使用可接受绝对 URI 的 join，也不沿用浏览器 Cookie、Host 和转发头。
        address = httpx.URL(target.url).copy_with(path="/api/" + resource, query=request.scope["query_string"])
        client = app.state.remote
        outgoing = client.build_request(request.method, address, headers=headers,
            content=None if request.method in {"GET", "HEAD"} else request.stream())
        outgoing.headers.pop("cookie", None)
        try:
            response = await client.send(outgoing, stream=True)
        except httpx.HTTPError:
            return failure(503, "worker_offline", "无法连接执行节点。已接纳的任务仍由节点托管，请恢复连接后核对原请求。")
        if 300 <= response.status_code < 400:
            await response.aclose()
            return failure(502, "worker_redirect", "节点返回了未授权的重定向，已终止连接。")
        allowed = {k: v for k, v in response.headers.items()
                   if k in {"content-type", "content-disposition", "content-length", "content-encoding", "retry-after"}}
        async def stream():
            """转发字节流，浏览器关闭或取消订阅时也回收节点端连接，不影响后台作业。"""
            try:
                if response.is_stream_consumed:
                    yield response.content
                else:
                    async for chunk in response.aiter_raw():
                        yield chunk
            finally:
                with anyio.CancelScope(shield=True):
                    await response.aclose()

        return StreamingResponse(stream(), status_code=response.status_code, headers=allowed)
    return app
