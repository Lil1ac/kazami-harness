"""候选与人工意见的版本约束。审阅只读代码，修改记录必须通过工单事务。"""

import asyncio
import json
from uuid import UUID, uuid4

from pydantic import Field

from agent_harness.issues.models import Change, Finding, Response
from agent_harness.issues.service import check_version
from agent_harness.review.patches import candidate, compare, locate
from agent_harness.work.tasks import TaskError, now


class Selection(Change):
    """指向同一工单内的不可变候选。"""

    run_id: UUID = Field(strict=False)  # 永远按运行编号取补丁。


class Analysis(Selection):
    """用户明确选择是否将工单和补丁发送给已配置的模型。"""

    use_model: bool = False  # 默认只有离线检查。


class Group(Selection):
    """人工改组一块实际存在的代码。"""

    anchor: str = Field(min_length=1, max_length=64)  # 完整补丁中的稳定锚点。
    label: str = Field(min_length=1, max_length=100)  # 用户指定的变更意图。


def append_thread(manager, db, value, run_id, data: dict, block: dict | None) -> None:
    """在 db 内为 value 保存 run_id 对应 data 及可选 block；新增阻塞项同时撤销过期批准。"""
    value["threads"].append({**data, "id": str(uuid4()), "at": now(), "run_id": str(run_id), "state": "open",
                             "context": block["context"] if block else "",
                             "path": block["old_path" if data.get("side") == "old" else "path"] if block else "",
                             "replies": []})
    if data["blocking"]:
        invalidate(manager, db, value)


def invalidate(manager, db, value):
    """在同一 db 事务内撤销 value 可采纳运行的原批准，解决后仍需重新确认。"""
    for run in reversed(value["runs"]):
        row = db.execute("SELECT body FROM issue_reviews WHERE run_id=? ORDER BY version DESC LIMIT 1",
                         (run["run_id"],)).fetchone()
        if row and (state := json.loads(row[0]))["decision"] == "approve":
            manager.issues._save(UUID(run["run_id"]), {**state, "decision": None, "note": ""}, db=db)


def install_review(app, manager):
    """为 app 安装固定版本审阅接口，manager 提供独立模型与宿主存储。"""
    book = manager.issue_book
    base = "/api/issues/{identifier}"

    @app.get(base + "/candidates/{run_id}")
    def patch(identifier: UUID, run_id: UUID, previous: UUID | None = None) -> dict:
        """返回 identifier 的 run_id 相对基线或 previous 的完整分块。"""
        from .strategy import project_stamp
        value = book.get(identifier)
        return dict(compare(manager, value, run_id, previous), strategy=project_stamp(manager, value["project_id"]))

    @app.post(base + "/groups")
    def group(identifier: UUID, body: Group) -> dict:
        """只允许给 identifier 中 body 指定的原始代码块改组。"""
        diff = compare(manager, book.get(identifier), body.run_id)
        locate(diff["blocks"], body.anchor, None, "new")

        def assign(db, value):
            """在 db 事务中更新 value 的人工分组，后续模型不得覆盖。"""
            if not body.label.strip():
                raise TaskError("group_required", "请填写分组名称。")
            value["groups"][body.anchor] = body.label.strip()
        return book.change(identifier, body.version, "调整分组", assign, body.label)

    @app.post(base + "/threads")
    def comment(identifier: UUID, body: Finding) -> dict:
        """对 identifier 的固定候选创建 body 指定的行、代码块或条件意见。"""
        value = book.get(identifier)
        diff = compare(manager, value, body.run_id)
        view, _ = candidate(manager, value, body.run_id)
        if (not body.text.strip() or not body.anchor and (not body.criterion_id or body.line is not None)
                or body.criterion_id and body.criterion_id not in {c.id for c in view.issue.criteria}):
            raise TaskError("finding_invalid", "请指定有效的条件或代码位置，并填写意见。")
        block = locate(diff["blocks"], body.anchor, body.line, body.side) if body.anchor else None

        def add(db, current):
            """用 db 将人工来源和经校验的原位置写入 current。"""
            data = body.model_dump(mode="json", exclude={"version", "run_id"})
            append_thread(manager, db, current, body.run_id, {**data, "source": "人工", "patch": diff["patch"]}, block)
        return book.change(identifier, body.version, "提出意见", add, str(body.run_id))

    @app.post(base + "/threads/{thread}")
    def respond(identifier: UUID, thread: UUID, body: Response) -> dict:
        """保存 identifier 上 thread 的人工处置 body，注明核对的候选，保留原意见。"""
        candidate(manager, book.get(identifier), body.run_id)

        def update(db, value):
            """在 db 中对 value 指定意见追加一次回应，禁止无说明消除阻塞。"""
            item = next((i for i in value["threads"] if i["id"] == str(thread)), None)
            if not item or not body.note.strip():
                raise TaskError("response_invalid", "请核对意见编号并填写处理依据。")
            closed = body.state in {"resolved", "dismissed"}
            item.update(state=body.state, blocking=not closed and (body.blocking or item["blocking"] or item.get("severity") == "high"))
            item["replies"].append({**body.model_dump(mode="json", exclude={"version"}), "at": now(), "blocking": item["blocking"]})
            if item["blocking"]:
                invalidate(manager, db, value)
        return book.change(identifier, body.version, "处理意见", update, str(thread))

    @app.post(base + "/analysis")
    async def analysis(identifier: UUID, body: Analysis) -> dict:
        """核对 identifier、候选及验收版本后启动独立审阅；body 明确决定是否使用模型。"""
        value = book.get(identifier)
        check_version(value, body.version)
        view, _ = await asyncio.to_thread(candidate, manager, value, body.run_id)
        diff = await asyncio.to_thread(compare, manager, value, body.run_id)
        state = manager.issues.read(body.run_id)
        if state["checking"]:
            raise TaskError("issue_busy", "请等待本次验收结束。")
        import time
        started = time.monotonic()
        result = await manager.plan.get("review.analysis")(manager, view, diff, state, value, body.use_model)

        result.update(review_id=str(uuid4()), elapsed_ms=round((time.monotonic() - started) * 1000))

        def save(db, current):
            """在 db 事务内核对审阅期间证据未变，将高风险项写入 current 等待人工处理。"""
            version = db.execute("SELECT coalesce(max(version),0) FROM issue_reviews WHERE run_id=?", (str(body.run_id),)).fetchone()[0]
            if version != state["version"]:
                raise TaskError("issue_stale", "验收记录已更新，本次分析已失效。")
            current["reviews"].append({**result, "run_id": str(body.run_id), "at": now(), "patch": diff["patch"], "version": version})
            for finding in result["findings"]:
                if finding["source"] == "规则" or any(t["run_id"] == str(body.run_id) and t["text"] == finding["text"]
                        and all(t.get(field) == finding.get(field) for field in ("anchor", "severity", "side", "line", "end"))
                        for t in current["threads"]):
                    continue
                block = locate(diff["blocks"], finding["anchor"], finding.get("line"),
                               finding.get("side", "new")) if finding["anchor"] else None
                append_thread(manager, db, current, body.run_id, {**finding, "patch": diff["patch"],
                              "review_id": result["review_id"],
                              "blocking": finding["severity"] == "high"}, block)
        return book.change(identifier, body.version, "独立审阅", save, str(body.run_id))
