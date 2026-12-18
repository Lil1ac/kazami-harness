"""仅供桌面节点连接使用。附件由节点检查归属，本机只接收字节并交给原生下载服务。"""

from pathlib import Path
import re
import tempfile
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx

from agent_harness.config import ConfigurationError
from agent_harness.desktop.api import UrlRequest
from agent_harness.web.service import WebServiceError

MAX_FILE = 256 * 1024 * 1024  # 单个附件最多 256 MiB，读取途中也要复核，不仅依赖响应头。


def attachment(url: str) -> str:
    """将已登记相对附件 url 映射为客户端生成的安全文件名。地址、重复参数、预览或其他操作抛 ValueError。"""
    parts = urlsplit(url)
    if (parts.scheme or parts.netloc or parts.fragment or not url.startswith("/api/") or "\\" in parts.path
            or not url.isascii() or not url.isprintable() or "#" in url):
        raise ValueError
    args = parse_qs(parts.query, keep_blank_values=True, strict_parsing=True)
    if any(len(values) != 1 or not values[0] for values in args.values()):
        raise ValueError
    if re.fullmatch(r"/api/projects/[a-zA-Z0-9_-]{1,64}/memories/export", parts.path) and not args:
        return "project-memory.md"
    check = re.fullmatch(r"/api/integrations/([0-9a-f-]{36})/checks/([0-9a-f-]{36})/artifacts", parts.path)
    if check and set(args) == {"path"}:
        UUID(check[1])
        return f"check-{UUID(check[2])}.log"
    run = re.fullmatch(r"/api/runs/([0-9a-f-]{36})/(patch|artifacts)", parts.path)
    if run:
        identifier = UUID(run[1])
        if "parent_run_id" in args:
            UUID(args.pop("parent_run_id")[0])
        if run[2] == "patch" and not args:
            return f"{identifier}.patch"
        if run[2] == "artifacts" and set(args) == {"path", "location"} and args["location"][0] in {"run", "workspace"}:
            # 远程文件名不可信。保留常用数据格式，程序和未知格式一律作为二进制附件保存。
            ext = Path(args["path"][0]).suffix.lower()
            if ext not in {".txt", ".log", ".md", ".csv", ".json", ".png", ".jpg", ".jpeg", ".webp", ".pdf", ".diff"}:
                ext = ".bin"
            return f"artifact-{identifier}{ext}"
    raise ValueError


async def transfer(host, client: httpx.AsyncClient, target, url: str) -> dict:
    """将固定 target 的 url 通过 client 流式写到独占临时副本，完整后由 host 保存并返回真实下载路径。"""
    filename = attachment(url)
    headers = target.headers()
    request = client.build_request("GET", target.url + url, headers=headers)
    request.headers.pop("cookie", None)
    response = await client.send(request, stream=True)
    try:
        response.raise_for_status()
        length = response.headers.get("content-length")
        if (response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity"
                or not response.headers.get("content-disposition", "").lower().startswith("attachment;")
                or length is None or not 0 <= int(length) <= MAX_FILE):
            raise ValueError
        with tempfile.TemporaryDirectory(dir=host.store.directory) as folder:
            path = Path(folder) / filename
            total = 0
            with path.open("xb") as output:
                async for chunk in response.aiter_bytes(128 * 1024):
                    total += len(chunk)
                    if total > int(length):
                        raise ValueError
                    output.write(chunk)
            if total != int(length):
                raise ValueError
            return await host.download(path)
    finally:
        await response.aclose()


def install_transfers(app, host, target, failure) -> None:
    """在 app 代理前注册本机 host 的受限原生动作，目标固定为 target，failure 输出不含私有信息的错误。"""
    @app.post("/api/desktop/download")
    async def download(body: UrlRequest):
        """处理点击产生的 body，先验证附件路径，再请桌面主进程保存，失败不提供部分文件。"""
        try:
            return await transfer(host, app.state.remote, target, body.url)
        except (ConfigurationError, OSError, ValueError, httpx.HTTPError, httpx.InvalidURL):
            return failure(422, "download_failed", "附件无法完整保存，请检查连接、文件大小和本机下载目录。")

    @app.post("/api/desktop/external")
    async def external(body: UrlRequest):
        """由本机桌面校验并打开 body 中的网页或邮件，不携带节点身份。"""
        try:
            await host.open_external(body.url)
            return {"opened": True}
        except (ConfigurationError, WebServiceError, ValueError):
            return failure(400, "invalid_external_url", "请选择可以打开的网页或邮件链接。")
