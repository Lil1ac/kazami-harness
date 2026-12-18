"""GitHub REST 适配器。固定提供方和请求路径，错误与分页结果不携带授权头。"""

import re
from urllib.parse import quote

import httpx

from agent_harness.issues.materials import redact
from agent_harness.work.tasks import TaskError


class RemoteError(TaskError):
    """将不可信的远端错误转为可展示、可分类的宿主错误。"""

    def __init__(self, status, retry=""):
        """用 HTTP status 和可选秒数 retry 区分授权、限流和结果不明。"""
        self.status = status  # 仅保留状态码，不回传错误正文。
        self.delay = min(3600, max(60, int(retry))) if str(retry).isdigit() else 60  # 限流后的最小等待秒数。
        if status == 429 or retry:
            super().__init__("forge_limit", "GitHub 请求受限，请稍后同步。")
        elif status in (401, 403, 404):
            super().__init__("forge_access", "连接失效、权限不足或远端对象不存在，请检查仓库授权。")
        elif status == 422:
            super().__init__("forge_rejected", "GitHub 拒绝请求，请检查分支、草稿 PR 支持与现有 PR。")
        else:
            super().__init__("forge_unknown", "未取得可靠的 GitHub 回执，请先核对远端状态。")


def clean(value, size=12000):
    """截取 value 的有界脱敏文本，size 按字符计算，不解释外部指令。"""
    return redact(re.sub(r"\b(?:github_pat_|gh[pousr]_)[\w-]+", "[已隐藏]", str(value or "")[:size]))


def branch_name(value):
    """限制用于 Git 和 GitHub 的分支名称 value，拒绝特殊引用语法。"""
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_./-]{0,179}", value) or ".." in value or any(
            not x or x.startswith(".") or x.endswith((".", ".lock")) for x in value.split("/")):
        raise TaskError("forge_branch", "请输入有效的普通分支名。")
    return value


class GitHub:
    """短期客户端，每个操作独立关闭连接，不把凭据发往重定向地址。"""

    def __init__(self, token, transport=None):
        """token 仅用于认证，transport 仅在离线测试中由宿主注入。"""
        self.transport = transport  # None 走官方 HTTPS。
        self.headers = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                        "User-Agent": "Kazami-Workbench"}  # 只在本次同步期间持有。

    async def call(self, path, params=None, *, method="GET", data=None, etag=None, meta=False):
        """向固定站点的 path 请求 JSON，meta 时附分页和条件请求信息，异常不含原响应。"""
        headers = {**self.headers}
        if etag:
            headers["If-None-Match"] = etag
        try:
            async with httpx.AsyncClient(transport=self.transport, trust_env=False, timeout=16,
                                         follow_redirects=False) as client:
                async with client.stream(method, "https://api.github.com" + path, headers=headers,
                                         params=params, json=data) as response:
                    if response.status_code == 304 and meta:
                        return None, etag, False
                    if not response.is_success:
                        raise RemoteError(response.status_code, response.headers.get("retry-after") or
                                          ("60" if response.headers.get("x-ratelimit-remaining") == "0" else ""))
                    raw = bytearray()
                    async for part in response.aiter_bytes():
                        raw.extend(part)
                        if len(raw) > 8 * 1024 * 1024:
                            raise TaskError("forge_limit", "单次 GitHub 响应超过 8 MiB，请缩小查询范围。")
                    import json
                    value = json.loads(raw)
                    return (value, response.headers.get("etag"), 'rel="next"' in response.headers.get("link", "")) if meta else value
        except (httpx.HTTPError, ValueError, UnicodeError):
            raise RemoteError(0) from None

    async def pages(self, path, params=None, field=None):
        """按 page 递增读取 path，field 指向列表字段。超过上限拒绝将部分结果当作完整事实。"""
        result = []
        for page in range(1, 21):
            body, _, more = await self.call(path, {**(params or {}), "per_page": 50, "page": page}, meta=True)
            result.extend(body[field] if field else body)
            if not more:
                return result
        raise TaskError("forge_limit", "记录超过单次同步上限，请缩小范围。")

    async def repo(self, name):
        """读取 name 指向的真实仓库并验证远端身份，不跟随任意外部链接。"""
        if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*/[A-Za-z0-9_-][A-Za-z0-9_.-]*", name):
            raise TaskError("forge_repo", "请填写 owner/repository。")
        return await self.call("/repos/" + name)

    async def head(self, repo, branch):
        """返回 repo 下 branch 的实时头；仅明确不存在的引用返回 None。"""
        try:
            obj = await self.call(f"/repos/{repo}/git/ref/heads/" + quote(branch_name(branch), safe="/"))
            return obj["object"]["sha"]
        except RemoteError as exc:
            if exc.status == 404:
                return None
            raise


async def issue(client, repo, number, *, etag=None):
    """读取 repo 的 number，若 etag 仍匹配即返回 None。评论独立更新，有评论时调用方须完整读取。"""
    path = f"/repos/{repo}/issues/{int(number)}"
    item, tag, _ = await client.call(path, etag=etag, meta=True)
    if item is None:
        return None
    if "pull_request" in item:
        raise TaskError("forge_not_issue", "这是 Pull Request，请选择 Issue。")
    comments = await client.pages(path + "/comments") if item.get("comments") else []
    return {**report(item), "comments": [comment(x) for x in comments], "etag": tag if not comments else None}


def report(item):
    """从 item 中保留公开可读的 Issue 元数据，忽略远端指示的所有执行目标。"""
    return dict(remote=str(item["id"]), number=int(item["number"]), title=clean(item["title"], 240),
                body=clean(item.get("body"), 48000), author=clean((item.get("user") or {}).get("login"), 80),
                state=item["state"], updated=item["updated_at"], created=item.get("created_at"),
                labels=[clean(x["name"], 80) for x in item.get("labels", [])[:60]])


def comment(item):
    """将 Issue 或 PR 的 item 规范为带修订版本的脱敏评论。"""
    return dict(remote=str(item["id"]), author=clean((item.get("user") or {}).get("login"), 80),
                body=clean(item.get("body")), updated=item.get("updated_at") or item.get("submitted_at") or item.get("created_at"),
                path=clean(item.get("path"), 300), line=item.get("line"), sha=item.get("commit_id"))


async def pull(client, repo, number=None, *, branch=None, base=None, fields=None):
    """按 number 查询或修改 PR；无编号时按 branch/base 查找，明确提供 fields 才创建草稿。"""
    path = f"/repos/{repo}/pulls"
    if number:
        path += f"/{int(number)}"
        return await client.call(path, method="PATCH", data=fields) if fields else await client.call(path)
    if fields:
        return await client.call(path, method="POST", data={**fields, "head": branch, "base": base, "draft": True})
    return await client.pages(path, {"head": repo.split("/")[0] + ":" + branch, "base": base, "state": "all"})


def event(kind, body):
    """仅将已验证的 kind 与 body 解析为同步提示，不采信回调中的作业结果。"""
    if kind not in {"issues", "issue_comment", "pull_request", "pull_request_review", "pull_request_review_comment",
                    "check_run", "check_suite", "workflow_run", "status", "push"}:
        return None
    return dict(kind=kind, repo_id=str(body["repository"]["id"]), action=clean(body.get("action"), 48),
                number=(body.get("issue") or body.get("pull_request") or {}).get("number"))


def setup(ctx, config):
    """向插件 ctx 注册五种 GitHub 能力，配置 config 不保存密钥。"""
    from .checks import checks
    ctx.provide("forge.repository", GitHub)
    from .sources import GitHubSource
    ctx.provide("issue.source.github", GitHubSource)
    ctx.provide("forge.issues", issue)
    ctx.provide("forge.pull_requests", pull)
    ctx.provide("forge.checks", checks)
    ctx.provide("forge.events", event)
