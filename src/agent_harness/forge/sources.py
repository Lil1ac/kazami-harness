"""外部工单统一预览、去重和原子建单。来源适配器只能提交资料，不能触发模型、运行或发布。"""

import asyncio
from dataclasses import dataclass, field
import re
from typing import Protocol

from agent_harness.issues.models import Material
from agent_harness.issues.service import empty_book, read_book, write_book
from agent_harness.projects import ProjectError
from agent_harness.work.tasks import TaskError, now
from .models import ImportRequest
from .store import digest


@dataclass(frozen=True)
class Preview:
    """一次远端读取的可展示快照，凭据、临时下载地址不进入任何字段。"""

    key: str  # 本地项目下唯一来源，含平台前缀和远端稳定编号。
    version: str  # 绑定版本、正文、评论、附件和基线组成的内容指纹。
    base: str  # 可展示的目标 Git 引用。
    commit: str  # 本次已经解析的基线提交，用于确认时冻结。
    info: dict  # 标题、脱敏原文、评论等公开材料，不含认证头。
    link: str  # 核实后的稳定来源链接，路由直接读取，不解析可变的历史文案。
    attachments: list[dict] = field(default_factory=list)  # 受控附件元数据；用户明确选择才下载。


class IssueSource(Protocol):
    """由 Web 和桌面宿主插件提供的外部工单来源协议。"""

    async def read(self, request: ImportRequest) -> Preview:
        """解析已绑定来源的 request，返回当前远端预览，不写入工单。"""
        ...

    def check(self, db) -> None:
        """在 db 事务中重查绑定和授权代次，无效则拒绝写入。"""
        ...

    def record(self, db, identifier: str, preview: Preview) -> None:
        """在 db 事务内保存 identifier 的来源修订；没有增量同步时只保留建单材料。"""
        ...

    async def materials(self, preview: Preview, selected: list[str]) -> list[Material]:
        """从 preview 生成本地材料，仅下载 selected 中显式选取的附件。"""
        ...


class GitHubSource:
    """复用已有的 GitHub 身份与评论同步能力，发布动作沿用独立的 GitHub PR 服务。"""

    def __init__(self, forge, project: str):
        """用 forge 解析项目 project 的有效仓库绑定，缺少授权时拒绝。"""
        self.forge = forge  # 仅在此请求中访问宿主服务。
        self.binding = forge.binding(project)  # 本次核验的同仓库绑定版本。

    async def read(self, request: ImportRequest) -> Preview:
        """读取 request 指向的同仓库 Issue、评论及目标分支，不跟随任意外部链接。"""
        binding = self.binding
        match = re.fullmatch(r"https://github\.com/([^/]+/[^/]+)/issues/([1-9]\d{0,11})/?", request.url.strip(), re.I)
        if not match or match[1].lower() != binding["repo"].lower():
            raise TaskError("forge_url", "请输入已绑定仓库的 GitHub Issue 链接。")
        client, _ = await self.forge.open(binding)
        info = await self.forge.manager.plan.get("forge.issues")(client, binding["repo"], int(match[2]))
        sha = await client.head(binding["repo"], binding["base"])
        if not sha:
            raise TaskError("forge_base", "目标分支不可用。")
        key = digest(binding["project"], binding["repo_id"], info["remote"])
        version = digest(binding["version"], sha, {k: v for k, v in info.items() if k != "etag"})
        if info["number"] != int(match[2]):
            raise TaskError("forge_url", "返回的 GitHub 工单编号与请求不一致。")
        link = f"https://github.com/{binding['repo']}/issues/{info['number']}"
        return Preview("github:" + key, version, binding["base"], sha, info, link)

    def check(self, db) -> None:
        """在 db 核对 GitHub 绑定和凭据版本。"""
        self.forge.check(self.binding, db)

    def record(self, db, identifier: str, preview: Preview) -> None:
        """保存 preview 到 identifier 对应的 GitHub 修订，按来源键清除待分拣项。"""
        from .sync import save_report
        save_report(db, self.binding, identifier, preview.info)
        db.execute("DELETE FROM forge_actions WHERE id=?", (preview.key.removeprefix("github:"),))

    async def materials(self, preview: Preview, selected: list[str]) -> list[Material]:
        """GitHub 评论随 preview 保存到独立修订；拒绝额外指定的 selected 附件。"""
        if selected:
            raise TaskError("forge_attachment", "GitHub 仅导入工单正文和评论。")
        return []


async def import_report(forge, project: str, body: ImportRequest, *, claim: dict | None = None) -> dict:
    """从 forge 中已启用的来源读取 body，返回预览或同一 project 下的工单编号，所有网络动作均在事务外。

    claim 只由宿主自动分拣传入，建单时在同一事务复核版本并保存待派发动作，人工导入不产生该动作。"""
    service = "issue.source." + body.source
    if not forge.manager.plan.has_service(service):
        raise TaskError("forge_disabled", "当前组合未启用所选工单来源。")
    book = forge.manager.issue_book
    preset = book.preset(project)
    source: IssueSource = forge.manager.plan.get(service)(forge, project)
    preview = await source.read(body)

    def existing(db):
        """在 db 写事务内检查授权和去重，重复导入只刷新原工单允许的公开修订。"""
        source.check(db)
        row = db.execute("SELECT id FROM issues WHERE project=? AND source=?", (project, preview.key)).fetchone()
        if row:
            book.visible(db, read_book(db, row[0]))
            source.record(db, row[0], preview)
            return {"issue": row[0]}
        return None

    with forge.store.transaction() as db:
        if old := existing(db):
            return old
    if body.draft is None:
        return {**preview.info, "source": body.source, "base": preview.base, "commit": preview.commit,
                "attachments": preview.attachments, "version": preview.version}
    if body.version != preview.version:
        raise TaskError("forge_stale", "原文、评论、附件、项目基线或连接已更新，请重新预览。")
    try:
        await asyncio.to_thread(forge.manager.projects._inspect_base, preset, preview.commit)
    except ProjectError:
        raise TaskError("forge_base", "本地缺少已预览的提交，请先同步 Git 仓库。") from None
    from agent_harness.web.issues import freeze_issue
    description = preview.info["title"] + "\n" + preview.info["body"]
    if body.supplement.strip():
        description += "\n\n【用户补充】\n" + body.supplement.strip()
    snapshot = freeze_issue(body.draft, preset, description, None)
    value = empty_book(snapshot.model_dump(mode="json"), project, preview.commit, preview.key, preview.link)
    materials = await source.materials(preview, body.attachments)
    prepared = [forge.manager.plan.get("issue.materials")(m) for m in materials]
    if len(prepared) > 100 or sum(len(raw) for _, raw in prepared) > 32 * 1024**2:
        raise TaskError("material_limit", "评论与附件过多，未导入任何内容。")
    with forge.store.transaction() as db:
        if old := existing(db):
            return old
        for meta, raw in prepared:
            db.execute("INSERT INTO issue_materials VALUES (?,?,?)", (meta["id"], value["id"], raw))
            value["materials"].append({**meta, "at": now()})
        if claim:
            from .intake import accept
            accept(forge, db, claim, preview, value)
        write_book(db, value, "导入外部工单", preview.link)
        source.record(db, value["id"], preview)
    return {"issue": value["id"]}
