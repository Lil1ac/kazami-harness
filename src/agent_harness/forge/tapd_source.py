"""TAPD 空间绑定与资料导入，独立于 GitHub 仓库绑定和发布许可。"""

import asyncio
import json
import os
from uuid import uuid4

from agent_harness.issues.models import Material
from agent_harness.projects import ProjectError
from agent_harness.work.tasks import TaskError
from .models import ImportRequest, TapdBinding
from .sources import Preview
from .store import digest, get, put
from .tapd import TapdClient, parse_item, source_link


def public(binding: dict) -> dict:
    """只投影 binding 的本地目标、空间、显示名和版本，排除凭据槽位及磁盘路径。"""
    return {key: binding[key] for key in ("project", "workspace_id", "alias", "name", "version")}


def _environment(alias: str) -> list[str]:
    """按已验证的 alias 读取 Web 宿主专用变量，互斥配置或缺失凭据交由客户端拒绝。"""
    prefix = "KAZAMI_TAPD_" + alias.upper()
    token, user, password = (os.environ.get(prefix + suffix, "") for suffix in ("_TOKEN", "_USER", "_PASSWORD"))
    if token and (user or password):
        raise TaskError("tapd_credential", "同一 TAPD 别名只允许使用一种认证方式。")
    return [token] if token else [user, password]


async def bind(forge, project: str, body: TapdBinding) -> dict:
    """校验 project 和 body 的空间权限，再向 forge 写入绑定；新凭据失败不覆盖已生效的配置。"""
    if not forge.manager.plan.has_service("issue.source.tapd"):
        raise TaskError("forge_disabled", "当前组合未启用 TAPD 来源。")
    preset = forge.manager.issue_book.preset(project)
    if forge.native:
        if body.token and not (body.username or body.password):
            credentials = [body.token.get_secret_value()]
        elif body.username and body.password and not body.token:
            credentials = [body.username.get_secret_value(), body.password.get_secret_value()]
        else:
            raise TaskError("tapd_credential", "请填写一组完整的 TAPD API 凭据。")
    else:
        if any((body.username, body.password, body.token)):
            raise TaskError("tapd_credential", "Web 版通过宿主环境变量提供 TAPD 凭据。")
        credentials = _environment(body.alias)
    client = TapdClient(body.workspace_id, credentials, forge.transport)
    name = await client.verify()
    slot = "t" + uuid4().hex[:30]
    if forge.native:
        encoded = json.dumps(credentials, ensure_ascii=False)
        if len(encoded) > 2500:
            raise TaskError("tapd_credential", "TAPD 凭据超过桌面密文存储上限。")
        await forge.native.request("forge.credential.write", {"key": slot, "secret": encoded})
    try:
        with forge.store.transaction() as db:
            previous = get(db, "tapd_bindings", project)
            db.execute("DELETE FROM tapd_rules WHERE project=?", (project,))
            value = put(db, "tapd_bindings", project, dict(
                project=project, path=str(preset.path.resolve()), workspace_id=body.workspace_id, name=name,
                alias=body.alias, slot=slot, version=uuid4().hex,
            ))
    except Exception:
        if forge.native:
            await forge.native.request("forge.credential.write", {"key": slot, "secret": ""})
        raise
    if previous and forge.native:
        await forge.native.request("forge.credential.write", {"key": previous["slot"], "secret": ""})
    return public(value)


async def remove(forge, project: str) -> dict:
    """移除 forge 中 project 对应绑定并清除桌面密文，导入过的本地材料仍可审阅。"""
    with forge.store.transaction() as db:
        previous = get(db, "tapd_bindings", project, True)
        db.execute("DELETE FROM tapd_bindings WHERE id=?", (project,))
        db.execute("DELETE FROM tapd_rules WHERE project=?", (project,))
    if forge.native:
        await forge.native.request("forge.credential.write", {"key": previous["slot"], "secret": ""})
    return {"removed": True}


class TapdSource:
    """按项目冻结一份 TAPD 空间授权，评论与选定附件写入工单中心的本地材料。"""

    def __init__(self, forge, project: str):
        """核对 forge 中 project 的目录和绑定，仅本次导入可使用读取的版本。"""
        self.forge = forge  # 当前宿主，负责受保护的存储与桌面密钥桥。
        self.preset = forge.manager.issue_book.preset(project)  # Git 项目，TAPD 字段无权修改基线。
        with forge.store.transaction() as db:
            self.binding = get(db, "tapd_bindings", project, True)  # 读取期间解除或替换即失效。
        if self.binding["path"] != str(self.preset.path.resolve()):
            raise TaskError("tapd_binding", "本地项目路径已变化，请重新绑定 TAPD。")
        self.client: TapdClient | None = None  # 首次读取前才解析凭据，不跨请求缓存。

    def check(self, db) -> None:
        """在 db 事务内重查绑定版本，防止远端读取期间被撤权。"""
        if get(db, "tapd_bindings", self.preset.id, True)["version"] != self.binding["version"]:
            raise TaskError("tapd_binding", "TAPD 绑定已变更，请重新预览。")

    async def open(self) -> TapdClient:
        """解析当前绑定的只读凭据，返回仅供本次同步或预览使用的客户端。"""
        if self.forge.native:
            data = await self.forge.native.request("forge.credential.read", {"key": self.binding["slot"]})
            try:
                credentials = json.loads(data)
                if not isinstance(credentials, list):
                    raise ValueError
            except (ValueError, TypeError):
                raise TaskError("tapd_credential", "本机 TAPD 凭据不可用，请重新绑定。") from None
        else:
            credentials = _environment(self.binding["alias"])
        return TapdClient(self.binding["workspace_id"], credentials, self.forge.transport)

    async def read(self, request: ImportRequest) -> Preview:
        """从 request 解析已绑定空间的编号，返回本地 HEAD、正文、评论与附件清单的统一预览。"""
        workspace = self.binding["workspace_id"]
        kind, entry = parse_item(workspace, request.url, request.item_type)
        self.client = await self.open()
        info, attachments = await self.client.fetch(kind, entry)
        try:
            _, commit, _ = await asyncio.to_thread(self.forge.manager.projects._inspect_base, self.preset, "HEAD")
        except ProjectError:
            raise TaskError("forge_base", "无法读取本地项目的 HEAD。") from None
        version = digest(self.binding["version"], commit, info, attachments)
        return Preview(f"tapd:{workspace}:{kind}:{entry}", version, "HEAD", commit, info,
                       source_link(workspace, kind, entry), attachments)

    def record(self, db, identifier: str, preview: Preview) -> None:
        """TAPD 在 identifier 建单时保存 preview 材料，重复导入时只在 db 复核授权，不追加重复评论。"""
        self.check(db)
        db.execute("DELETE FROM forge_actions WHERE id=?", (digest(self.preset.id, preview.key),))

    async def materials(self, preview: Preview, selected: list[str]) -> list[Material]:
        """把 preview 中的非空评论和 selected 指定的附件转为本机材料，默认不向模型发送。"""
        files = {item["id"]: item for item in preview.attachments if item["supported"]}
        if not self.client or len(set(selected)) != len(selected) or not set(selected) <= files.keys():
            raise TaskError("tapd_attachment", "请只选择本次预览中支持的附件。")
        result = [Material(version=1, kind="comment", name="TAPD · " + (item["author"] or item["remote"]),
                           text=item["body"]) for item in preview.info["comments"] if item["body"].strip()]
        for key in selected:
            result.append(await self.client.download(preview.info["remote"], files[key]))
        return result


def setup(ctx, config) -> None:
    """向 ctx 登记只读工单来源，config 不接受自定义 API 地址或模型可执行工具。"""
    ctx.provide("issue.source.tapd", TapdSource)
