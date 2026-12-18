"""TAPD 只读客户端。固定 API 域名，签名附件由无凭据客户端单独下载。"""

import base64
from html.parser import HTMLParser
import json
import re
from urllib.parse import urlsplit

import httpx

from agent_harness.issues.materials import redact
from agent_harness.issues.models import Material
from agent_harness.work.tasks import TaskError


# 业务对象分别使用不同接口和评论类型；不接受浏览器拼接端点。
KINDS = {"bug": ("bugs", "Bug", "bug|bug_remark"), "story": ("stories", "Story", "stories"),
         "task": ("tasks", "Task", "tasks")}
ID = re.compile(r"[1-9][0-9]{0,23}")  # 完整数字编号，保留原始字符串。
MAX_BYTES = 2 * 1024**2  # 单个响应或附件上限，按解压后字节数限制。
PATHS = {"bug": "bugtrace/bugs/view", "story": "prong/stories/view", "task": "prong/tasks/view"}  # 统一生成无查询参数的来源链接。


class PlainText(HTMLParser):
    """将远端富文本变成纯文本，不解释脚本、外链和嵌入图片。"""

    def __init__(self):
        """初始化一次性的分段累积器，解析失败不复用。"""
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []  # 仅包含文字与段落边界。
        self.hidden = 0  # 脚本、样式内容的忽略深度。

    def handle_starttag(self, tag, attrs):
        """按 tag 处理换行与隐藏区域，忽略所有 attrs 属性和远端地址。"""
        if tag in ("script", "style"):
            self.hidden += 1
        elif tag in ("br", "p", "div", "li", "tr", "pre"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        """遇到 tag 对应的隐藏区结束时恢复文本收集。"""
        if tag in ("script", "style"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        """仅收集可见文本 data，结果由调用方截断和脱敏。"""
        if not self.hidden:
            self.parts.append(data)


def plain(value, limit: int = 12000) -> str:
    """返回 value 的纯文本脱敏预览，limit 以字符计，空值按空文本处理。"""
    parser = PlainText()
    try:
        parser.feed(str(value or "")[:limit * 3])
        parser.close()
    except (AssertionError, ValueError):
        raise TaskError("tapd_format", "TAPD 富文本无法解析，请核对原文。") from None
    return redact("".join(parser.parts).strip())[:limit]


def source_link(workspace: str, kind: str, entry: str) -> str:
    """将已核对的空间 workspace、类型 kind 和编号 entry 格式化为无动态参数的稳定链接。"""
    return f"https://www.tapd.cn/{workspace}/{PATHS[kind]}/{entry}"


def parse_link(value: str) -> tuple[str, str, str] | None:
    """离线解析 value 中的 TAPD 工单链接，返回空间、类型、完整编号，不支持的格式返回 None。"""
    try:
        link = urlsplit(value)
    except ValueError:
        return None
    if link.scheme == "https" and link.netloc.lower() in ("www.tapd.cn", "tapd.cn"):
        for target, path in PATHS.items():
            match = re.fullmatch(rf"/(?:tapd_fe/)?({ID.pattern})/(?:{path}|{target}/detail)/({ID.pattern})/?", link.path)
            if match:
                return match[1], target, match[2]
    return None


def parse_item(workspace: str, value: str, kind: str) -> tuple[str, str]:
    """从 value 的完整编号或固定链接提取类型和编号，kind 仅用于数字输入，禁止跨 workspace。"""
    value = value.strip()
    if ID.fullmatch(value):
        return kind, value
    match = parse_link(value)
    if match and match[0] == workspace:
        return match[1], match[2]
    raise TaskError("tapd_url", "链接不属于当前 TAPD 空间或格式不支持，请使用完整工单编号。")


def _invalid() -> TaskError:
    """构造不含原始 URL、凭据和远端正文的身份或格式错误。"""
    return TaskError("tapd_response", "TAPD 响应不完整或工单归属不匹配，未保存资料。")


async def _read(client: httpx.AsyncClient, url: str, **kwargs) -> bytes:
    """用 client 向固定目标 url 发 GET，kwargs 只来自宿主；拒绝重定向和超限内容，返回原始字节。"""
    try:
        async with client.stream("GET", url, **kwargs) as response:
            if response.status_code == 429:
                raise TaskError("tapd_limit", "TAPD 请求受限，请稍后再试。")
            if not response.is_success:
                raise TaskError("tapd_access", "TAPD 拒绝读取，请检查凭据、空间权限或附件有效期。")
            raw = bytearray()
            async for part in response.aiter_bytes():
                raw.extend(part)
                if len(raw) > MAX_BYTES:
                    raise TaskError("tapd_limit", "TAPD 单次响应或附件超过 2 MiB。")
            return bytes(raw)
    except (httpx.HTTPError, ValueError, UnicodeError):
        raise TaskError("tapd_network", "TAPD 读取未完成，请检查网络或稍后重试。") from None


class TapdClient:
    """只持有单次请求期间的 TAPD 凭据，不提供任何远端写操作。"""

    def __init__(self, workspace: str, credentials: list[str], transport=None):
        """将 workspace 与单个令牌或用户名密码 credentials 绑定，transport 仅供离线测试注入。"""
        if (not ID.fullmatch(workspace) or len(credentials) not in (1, 2)
                or not all(isinstance(s, str) and s.strip() and s.isprintable() and len(s) <= 1024 for s in credentials)
                or len(credentials) == 2 and ":" in credentials[0]):
            raise TaskError("tapd_credential", "请配置 TAPD API 账号和密码，或单独提供访问令牌。")
        self.workspace = workspace  # 固定数字空间编号，不能由查询参数替换。
        self.transport = transport  # 默认只使用 HTTPS 网络，不继承代理或跳转。
        self.auth = ("Bearer " + credentials[0] if len(credentials) == 1 else
                     "Basic " + base64.b64encode(":".join(credentials).encode()).decode())  # 绝不传给附件域名。

    async def _call(self, endpoint: str, **params):
        """请求固定 API 路径 endpoint 和业务 params，返回成功的 data；错误正文不返回浏览器。"""
        async with httpx.AsyncClient(transport=self.transport, trust_env=False, timeout=15, follow_redirects=False) as client:
            raw = await _read(client, "https://api.tapd.cn/" + endpoint,
                              params={**params, "workspace_id": self.workspace}, headers={"Authorization": self.auth})
        try:
            result = json.loads(raw)
        except (ValueError, RecursionError):
            raise _invalid() from None
        if not isinstance(result, dict) or result.get("status") != 1 or "data" not in result:
            raise TaskError("tapd_access", "TAPD 未确认读取成功，请核对 API 权限、空间和工单编号。")
        return result["data"]

    async def verify(self) -> str:
        """查询空间稳定编号，返回已核对的显示名称。"""
        data = await self._call("workspaces/get_workspace_info")
        item = data.get("Workspace") if isinstance(data, dict) else None
        if not isinstance(item, dict) or str(item.get("id")) != self.workspace:
            raise _invalid()
        return plain(item.get("name"), 100) or self.workspace

    async def _rows(self, endpoint: str, key: str, limit: int, **params) -> list[dict]:
        """读取 endpoint 的分页对象 key，校验空间及编号；超过 limit 条则拒绝不完整的预览。"""
        items, seen = [], set()
        size = min(30, limit + 1)
        for page in range(1, limit // size + 2):
            data = await self._call(endpoint, **params, page=page, limit=size)
            if not isinstance(data, list):
                raise _invalid()
            for row in data:
                item = row.get(key) if isinstance(row, dict) else None
                if not isinstance(item, dict) or str(item.get("workspace_id")) != self.workspace:
                    raise _invalid()
                identifier = str(item.get("id"))
                if not ID.fullmatch(identifier) or identifier in seen:
                    raise _invalid()
                seen.add(identifier)
                items.append(item)
                if len(items) > limit:
                    raise TaskError("tapd_limit", "TAPD 返回的工单、评论或附件数量超过单次导入上限。")
            if len(data) < size:
                return items
        raise _invalid()

    async def assigned(self, owner: str, statuses: list[str]) -> list[dict]:
        """按 owner 与明确的 statuses 分页读取缺陷，返回本地再次精确过滤后的编号、标题与版本。"""
        found = await self._rows("bugs", "Bug", 300, current_owner=owner, status="|".join(statuses),
                                 fields="id,workspace_id,title,current_owner,status,modified")
        return [dict(number=str(item["id"]), title=plain(item.get("title"), 240), updated=plain(item.get("modified"), 50))
                for item in found if self.assigned_to(item, owner, statuses) and plain(item.get("title"), 240)]

    @staticmethod
    def assigned_to(item: dict, owner: str, statuses: list[str]) -> bool:
        """精确匹配 item 中多个处理人之一及状态，避免 TAPD 模糊命中他人的同名片段。"""
        names = {part.strip() for part in re.split(r"[;,；，]", str(item.get("current_owner") or ""))}
        status = str(item.get("status") or "").strip()
        return owner in names and status in statuses and status.casefold() not in {"closed", "deleted", "已关闭"}

    async def fetch(self, kind: str, identifier: str) -> tuple[dict, list[dict]]:
        """按 kind 和完整编号 identifier 读取工单、最多 80 条评论及 100 个附件的元数据，拒绝混入其他对象。"""
        endpoint, key, types = KINDS[kind]
        rows = await self._rows(endpoint, key, 1, id=identifier)
        if not rows or str(rows[0]["id"]) != identifier:
            raise _invalid()
        item = rows[0]
        comments = []
        for row in await self._rows("comments", "Comment", 80, entry_id=identifier, entry_type=types):
            if str(row.get("entry_id")) != identifier or row.get("entry_type") not in types.split("|"):
                raise _invalid()
            comments.append(dict(remote=str(row["id"]), body=plain(row.get("description")),
                                 author=plain(row.get("author"), 80), updated=plain(row.get("modified"), 50)))
        attachments = []
        for row in await self._rows("attachments", "Attachment", 100, entry_id=identifier):
            if str(row.get("entry_id")) != identifier:
                raise _invalid()
            name = plain(row.get("filename"), 160)
            attachments.append(dict(id=str(row["id"]), filename=name, mime=plain(row.get("content_type"), 128),
                                    created=plain(row.get("created"), 50),
                                    supported=name.lower().endswith((".txt", ".log", ".md", ".json", ".png", ".jpg", ".jpeg"))))
        title = plain(item.get("title" if kind == "bug" else "name"), 240)
        if not title:
            raise _invalid()
        return dict(remote=identifier, title=title, body=plain(item.get("description"), 48000),
                    updated=plain(item.get("modified"), 50), comments=comments, item_type=kind,
                    current_owner=plain(item.get("current_owner"), 500), status=plain(item.get("status"), 80)), attachments

    async def download(self, entry: str, meta: dict) -> Material:
        """核对 entry 下选中附件 meta 的临时地址、身份与格式，返回本地材料；不接受可执行文件或跨域跳转。"""
        data = await self._call("attachments/down", id=meta["id"])
        item = data.get("Attachment") if isinstance(data, dict) else None
        if (not isinstance(item, dict) or str(item.get("workspace_id")) != self.workspace
                or str(item.get("entry_id")) != entry or str(item.get("id")) != meta["id"]
                or plain(item.get("filename"), 160) != meta["filename"] or not meta["supported"]):
            raise _invalid()
        url = item.get("download_url")
        if not isinstance(url, str) or len(url) > 4096:
            raise _invalid()
        try:
            link = urlsplit(url)
        except ValueError:
            raise _invalid() from None
        if link.scheme != "https" or not re.fullmatch(
            r"(?:[a-z0-9-]+\.)+tapd\.cn|[a-z0-9-]+\.cos\.[a-z0-9-]+\.myqcloud\.com", link.netloc.lower(),
        ):
            raise TaskError("tapd_attachment", "附件下载地址不在已支持的 HTTPS 文件服务内。")
        async with httpx.AsyncClient(transport=self.transport, trust_env=False, timeout=15, follow_redirects=False) as client:
            raw = await _read(client, url)
        name = meta["filename"]
        if name.lower().endswith((".png", ".jpg", ".jpeg")):
            return Material(version=1, kind="image", name=name, image=base64.b64encode(raw).decode())
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeError:
            raise TaskError("tapd_attachment", "文本附件须为 UTF-8 格式。") from None
        if not text.strip() or "\0" in text or len(text) > 65536:
            raise TaskError("tapd_attachment", "文本附件须为非空纯文本，最多 65536 字。")
        return Material(version=1, kind="log", name=name, text=text)
