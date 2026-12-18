"""Web 与桌面共用的工单中心入口。所有路径只接受宿主登记的标识。"""

import asyncio
from uuid import UUID

from fastapi import Response as HTTPResponse

from agent_harness.review.routes import install_review
from agent_harness.review.study import install_study
from agent_harness.issues.routing import install_routing
from agent_harness.issues.intake import IntakeRequest, understand
from agent_harness.intelligence.routes import install_investigations
from agent_harness.work.tasks import now
from agent_harness.issues.models import Change, Material, NewIssue, Relation, StateChange
from agent_harness.issues.service import attempt_status, read_book, write_book
from agent_harness.schemas import IssueDraft, IssueSnapshot
from agent_harness.work.tasks import TaskError, encode


class Revision(Change):
    """尚未启动修复时修改当前工单。"""

    draft: IssueDraft  # 新版条件与描述，保留原文。


def install(app, manager):
    """把工单中心路由安装到 app，所有读写经 manager 的身份和版本核对。"""
    book = manager.issue_book
    from agent_harness.issues.coordination import install as install_coordination
    install_routing(app, manager)
    install_coordination(app, manager)
    install_review(app, manager)
    install_study(app, manager)
    install_investigations(app, manager)

    @app.get("/api/issues")
    async def listing(project: str = "", stage: str = "", q: str = "", since: str = "", offset: int = 0, size: int = 30) -> dict:
        """按登记项目、分组、关键字和起始时间筛选可见工单，offset 为记录偏移，size 限制为 1 到 100。"""
        from agent_harness.forge.routes import page
        return await asyncio.to_thread(page, manager.forge, project, stage, q.strip()[:256], since, max(0, offset), min(100, max(1, size)))

    @app.post("/api/issues")
    async def create(body: NewIssue) -> dict:
        """用 body 创建待修复工单或返回相同来源的已有记录。"""
        return await asyncio.to_thread(book.create, body)

    @app.post("/api/issues/understand")
    async def interpret(body: IntakeRequest) -> dict:
        """提取 body 中已提供的工单事实或返回需补充的问题，不持久化也不自动创建作业。"""
        return await understand(manager, body)

    @app.get("/api/issues/{identifier}")
    async def detail(identifier: UUID) -> dict:
        """按 identifier 展示关联运行、材料和历史决定，避免跨轮套用检查结果。"""
        value = book.get(identifier)
        with book.store.transaction() as db:
            from agent_harness.forge.routes import overview
            value["summary"] = overview(manager.forge, db, value)
            for item in value["runs"]:
                item.update(attempt_status(manager, db, item))
        for item in value["runs"]:
            item["review"] = manager.issues.read(UUID(item["run_id"]))
        value["related"] = book.listing(value)
        return value

    @app.put("/api/issues/{identifier}/revision")
    async def revise(identifier: UUID, body: Revision) -> dict:
        """按 body 修订 identifier 的未运行工单。已运行工单通过普通续轮确认变动。"""
        from agent_harness.web.issues import freeze_issue
        preset = book.preset(book.get(identifier)["project_id"])

        def apply_revision(db, value):
            """在 db 事务内只更新 value 尚未形成工作树的描述。"""
            if any(book._started(db, run) for run in value["runs"]):
                raise TaskError("issue_started", "请从当前会话修订工单。")
            old = IssueSnapshot.model_validate_json(encode(value["revisions"][-1]))
            snapshot = freeze_issue(body.draft, preset, old.description, old)
            if snapshot != old:
                value["revisions"].append(snapshot.model_dump(mode="json"))
        return book.change(identifier, body.version, "修订工单", apply_revision)

    @app.post("/api/issues/{identifier}/state")
    async def state(identifier: UUID, body: StateChange) -> dict:
        """变更 identifier 的处置状态并保存 body 中的原因，不取消活动任务。"""
        def transition(db, value):
            """核对 db 中关联作业，禁止运行中关闭 value。"""
            if body.state == "closed" and not body.reason.strip():
                raise TaskError("reason_required", "请填写关闭原因。")
            for item in value["runs"]:
                if db.execute("SELECT 1 FROM jobs WHERE (id=? OR json_extract(body,'$.session_id')=?) "
                              "AND json_extract(body,'$.status') IN ('preparing','running','queued','needs_review')",
                              (item["job"], item["session"])).fetchone():
                    raise TaskError("issue_busy", "请先处理运行中的作业。")
            value["state"] = body.state
        return book.change(identifier, body.version, body.state, transition, body.reason.strip())

    @app.post("/api/issues/{identifier}/materials")
    async def material(identifier: UUID, body: Material) -> dict:
        """保存 identifier 对应的 body 原件和预览，人工材料永远不替代检查回执。"""
        meta, raw = manager.plan.get("issue.materials")(body)
        meta["at"] = now()
        if body.run_id:
            value = book.get(identifier)
            if not any(item["run_id"] == str(body.run_id) for item in value["runs"]):
                raise TaskError("foreign_evidence", "材料无法关联到其他工单的运行。")
            view = manager.get_run(body.run_id)
            if not view.project or not view.issue or view.issue.id != identifier:
                raise TaskError("foreign_evidence", "候选版本不可用。")
            owned = manager.projects._ownership(body.run_id)
            meta.update(base=view.project.base_commit, patch=owned.get("patch_sha256"), revision=view.issue.revision)
            if body.side != "report" and (not body.criterion_id or not meta["patch"] or view.project.snapshot_status != "ready"):
                raise TaskError("missing_candidate", "前后对照需要固定候选和对应条件。")
            if body.criterion_id and not any(c.id == body.criterion_id for c in view.issue.criteria):
                raise TaskError("unknown_criterion", "该版本没有所选条件。")
        elif body.side != "report" or body.criterion_id:
            raise TaskError("missing_candidate", "请先指定证据对应的候选。")

        def attach(db, value):
            """在 db 中原子登记 value 的材料元数据和受保护内容，限制本地存储量。"""
            if len(value["materials"]) >= 100 or sum(m["bytes"] for m in value["materials"]) + len(raw) > 32 * 1024**2:
                raise TaskError("material_limit", "每张工单最多 100 项材料，共 32 MiB。")
            db.execute("INSERT INTO issue_materials VALUES (?,?,?)", (meta["id"], value["id"], raw))
            value["materials"].append(meta)
        return book.change(identifier, body.version, "补充材料", attach, meta["id"])

    @app.get("/api/issues/{identifier}/materials/{item}")
    async def original(identifier: UUID, item: UUID) -> HTTPResponse:
        """读取 identifier 的 item 原件，仅输出已登记的图片或纯文本，禁止浏览器猜测类型。"""
        meta = next((m for m in book.get(identifier)["materials"] if m["id"] == str(item)), None)
        with book.store.transaction() as db:
            row = db.execute("SELECT content FROM issue_materials WHERE issue=? AND id=?", (str(identifier), str(item))).fetchone()
        if not meta or not row:
            raise TaskError("material_missing", "原件不可用。")
        return HTTPResponse(row[0], media_type=meta["mime"], headers={"X-Content-Type-Options": "nosniff",
                            "Cache-Control": "no-store", "Content-Security-Policy": "default-src 'none'; sandbox"})

    @app.post("/api/issues/{identifier}/materials/{item}/analysis")
    async def image_analysis(identifier: UUID, item: UUID, body: Change) -> dict:
        """仅在显式确认后发送 identifier 中 item 的原图，按 body 版本保存可追溯的模型观察。"""
        import base64
        from agent_harness.issues.service import check_version
        from agent_harness.issues.materials import redact
        from agent_harness.review.analysis import ask
        value = book.get(identifier)
        check_version(value, body.version)
        if not any(m["id"] == str(item) and m["kind"] == "image" for m in value["materials"]):
            raise TaskError("image_missing", "请指定有效图片材料。")
        image = await original(identifier, item)
        url = "data:" + image.media_type + ";base64," + base64.b64encode(image.body).decode()
        result = await ask(manager, manager.run_config, '仅描述可见现象与不确定处，返回 {"observation":"说明"}。', {}, url)
        text = result.pop("data").get("observation")
        if not isinstance(text, str) or not text.strip():
            raise TaskError("invalid_image_result", "未取得可核对的图片说明。")

        def save(db, current):
            """在 db 版本检查通过后为 current 附加观察，不改变原件或测试结论。"""
            target = next(m for m in current["materials"] if m["id"] == str(item))
            target["observation"] = {**result, "at": now(), "text": redact(text)[:4000]}
        return book.change(identifier, body.version, "分析图片", save, str(item))

    @app.post("/api/issues/{identifier}/relations")
    async def relate(identifier: UUID, body: Relation) -> dict:
        """按 body 人工确认 identifier 的双向关系；两边的验证状态各自保留。"""
        def connect(db, value):
            """核对 db 中两端可见性并同时写入 value 与目标，不允许自引用。"""
            if identifier == body.target:
                raise TaskError("invalid_relation", "不能关联自身。")
            other = read_book(db, body.target)
            book.visible(db, other)
            if body.kind == "ignore":
                if other["id"] not in value["ignored"]:
                    value["ignored"].append(other["id"])
                return
            for left, right in [(value, other), (other, value)]:
                if body.kind == "remove":
                    left["relations"].pop(right["id"], None)
                else:
                    left["relations"][right["id"]] = body.kind
            write_book(db, other, "更新关联", value["id"])
        return book.change(identifier, body.version, "更新关联", connect, str(body.target))
