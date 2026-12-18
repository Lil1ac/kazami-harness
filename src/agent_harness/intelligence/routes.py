"""只读仓库调查、项目级索引维护以及人工确认经验。"""

import asyncio
from uuid import UUID

from fastapi import Request
from pydantic import Field

from agent_harness.composition import resolve
from agent_harness.intelligence.index import PARSER, read_source
from agent_harness.issues.models import Question
from agent_harness.issues.service import check_version
from agent_harness.projects import ProjectError
from agent_harness.review.analysis import answer
from agent_harness.review.routes import Selection
from agent_harness.storage.sessions import payload_digest
from agent_harness.web.file_references import FileReferenceSource
from agent_harness.web.project_catalog import project_config
from agent_harness.work.tasks import TaskError


class Experience(Selection):
    """人工确认的经验内容。结果、版本和证据由宿主补齐。"""

    action: str = Field(min_length=1, max_length=2000)  # 人工总结的根因、行动与建议。
    limits: str = Field(min_length=1, max_length=2000)  # 经验适用限制及例外。
    request_id: UUID = Field(strict=False)  # 同一记忆写入的幂等编号。


def install_investigations(app, manager):
    """为 app 安装依托 manager 已登记项目和可读范围的调查接口。"""
    book = manager.issue_book

    @app.post("/api/issues/{identifier}/investigations")
    async def investigate(identifier: UUID, body: Question) -> dict:
        """对 identifier 发起 body 所选仓库的固定版本调查；不创建运行或工作树。"""
        value = book.get(identifier)
        check_version(value, body.version)
        if value["state"] != "active":
            raise TaskError("issue_inactive", "请先恢复工单。")
        try:
            result = await asyncio.to_thread(manager.plan.get("workspace.index"), manager, body)
        except ProjectError as error:
            raise TaskError(error.code, "无法读取指定的项目版本。") from None
        if body.answer:
            await answer(manager, result)

        def save(db, current):
            """用 db 事务向 current 追加调查快照，不更改工单写入目标。"""
            current["investigations"].append(result)
        return book.change(identifier, body.version, "源码调查", save, result["id"])

    @app.get("/api/issues/{identifier}/source/{investigation}/{index}")
    def source(identifier: UUID, investigation: UUID, index: int) -> dict:
        """回读 identifier 中 investigation 的第 index 处代码，拒绝任意路径输入。"""
        item = next((i for i in book.get(identifier)["investigations"] if i["id"] == str(investigation)), None)
        if not item:
            raise TaskError("reference_missing", "没有此调查。")
        return read_source(manager, item, index)

    @app.get("/api/projects/{project}/issue-index")
    @app.delete("/api/projects/{project}/issue-index")
    def cache(project: str, request: Request) -> dict:
        """返回 project 的有效解析器、缓存量和服务来源；删除仅回收当前登记仓库派生缓存。"""
        preset = book.preset(project)
        source = FileReferenceSource(manager, preset.path, project, "HEAD")
        repo = payload_digest(source.identity[:-1])
        with book.store.transaction() as db:
            if request.method == "DELETE":
                db.execute("DELETE FROM issue_index WHERE repo=?", (repo,))
            count = db.execute("SELECT count(*) FROM issue_index WHERE repo=? AND parser=?", (repo, PARSER)).fetchone()[0]
        plan = resolve(project_config(manager.run_config, preset)).snapshot()
        return {"parser": PARSER, "cached": count, "provider": plan["services"]["workspace.search"],
                "services": [k for k, owner in manager.plan.snapshot()["services"].items() if owner == "host.issues"]}

    @app.post("/api/issues/{identifier}/experiences")
    def experience(identifier: UUID, body: Experience) -> dict:
        """为 identifier 保存 body 人工确认的经验，记忆系统独立幂等，工单仅保留关联。"""
        if not manager.plan.has_service("memory.factory"):
            raise TaskError("memory_disabled", "项目记忆插件未启用。")
        value = book.get(identifier)
        check_version(value, body.version)
        saved = manager.plan.get("knowledge.experience")(manager, value, body)

        def attach(db, current):
            """在 db 事务内为 current 关联已确认记忆，不复制正文和记忆状态。"""
            if saved not in current["experiences"]:
                current["experiences"].append(saved)
        return book.change(identifier, body.version, "确认项目经验", attach, saved["memory_id"])
