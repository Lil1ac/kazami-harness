"""工单路由只负责找到正确的执行会话，实际写入沿用作业队列与运行收件箱。"""

import asyncio
import json
import re
from typing import Literal
from uuid import UUID

from pydantic import Field

from agent_harness.forge.tapd import parse_link, source_link
from agent_harness.issues.service import check_version, read_book
from agent_harness.runtime.control import ControlStore, RuntimeInput
from agent_harness.schemas import DataModel, IssueDraft
from agent_harness.storage.sessions import payload_digest
from agent_harness.work.tasks import TaskError, encode, now


class RouteQuery(DataModel):
    """用户消息和可选上下文。预览只读工单目录，不把项目源码传给模型。"""

    message: str = Field(min_length=1, max_length=16000)  # 新要求或进度问题，不能用空白作为启动指令。
    intent: Literal["auto", "new", "status", "work"] = "auto"  # 可显式纠正意图；work 仍须用户确认投递。
    project_id: str = Field(default="", max_length=64)  # 空串表示所有登记项目；同号不同项目必须澄清。
    issue_id: UUID | None = Field(default=None, strict=False)  # 从候选列表选中的目标，不能覆盖冲突的显式编号。
    session_id: UUID | None = Field(default=None, strict=False)  # 续问所在的原会话，仅在没有新目标时使用。


class RouteTarget(DataModel):
    """确认页固定目标工单和投递方向，防止队列状态变化后静默改投。"""

    issue_id: UUID = Field(strict=False)  # 被选中的工单。
    version: int = Field(ge=1)  # 每次工单修订或绑定运行后递增。
    run_id: UUID | None = Field(strict=False)  # 首次启动为空，否则必须仍为最新执行段。
    channel: Literal["start", "followup", "steer"]  # 分别进入新工作树、原会话续轮、运行中收件箱。


def intent(query: RouteQuery) -> str:
    """按 query 的显式意图和保守规则区分新建、只读查询与待确认的工作请求。"""
    message = query.message.strip()
    if not message:
        raise TaskError("route_empty", "请填写工单问题或要求。")
    if query.intent != "auto":
        return query.intent
    if re.match(r"^(?:新建工单|新任务|新建任务|/new\b)", message, re.I):
        return "new"
    if re.search(r"进度|当前状态|工单状态|什么状态|到哪|怎么样了|修好了吗|完成了吗|是否完成|查一下|查询"
                 r"|(?:^|\s)状态(?:$|[\s?？])|\bstatus\b", message, re.I):
        return "status"
    return "work"


def matches(book, db, query: RouteQuery) -> tuple[list[dict], bool]:
    """在 db 中按 query 的来源号、讨论线程或显式选择查 book，返回公开摘要与是否精确匹配。

    先对完整编号做精确匹配，未命中时不回落到最近一条。没有编号时标题只用于排序。
    """
    message = query.message.casefold()
    numbers = set(re.findall(r"(?:[#＃]|/issues/|工单号\s*)\s*([0-9]+)(?!\d)", message))
    urls = set(re.findall(r"https?://github\.com/[\w.-]+/[\w.-]+/issues/\d+", message))
    for link in re.findall(r"https?://(?:www\.)?tapd\.cn/[a-z0-9_/.-]+", message):
        item = parse_link(link.rstrip("."))
        if not item:
            return [], False  # 显式外部目标解析失败时，不能回落到用户之前选中的另一张工单。
        urls.add(source_link(*item))
    # 完整 UUID 必须在识别 bug-17 等短编号前拿掉，避免后缀被误认为另一张工单。
    uuid_pattern = r"(?<![a-f0-9-])[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}(?![a-f0-9-])"
    identifiers = set(re.findall(uuid_pattern, message))
    plain = re.sub(uuid_pattern, " ", re.sub(r"https?://[^\s]+", "", message))
    named = set(re.findall(r"(?<![a-z0-9_-])([a-z][a-z0-9_-]*-\d+)(?![a-z0-9_-])", plain))
    if any(len(group) > 1 for group in (numbers, named, urls, identifiers)):
        return [], False
    explicit = bool(numbers or named or urls or identifiers or query.issue_id)
    exact, suggestions = [], []
    records = db.execute(
        "SELECT body FROM issues WHERE (?='' OR project=?) ORDER BY json_extract(body,'$.updated_at') DESC",
        (query.project_id, query.project_id),
    )
    for row in records:
        value = json.loads(row[0])
        try:
            book.visible(db, value)
        except TaskError:
            continue
        source = value["source"].casefold()
        url = value["source_url"].casefold()
        number = re.search(r"(?:^|[/#-])(\d+)$", url or source)
        if numbers and (not number or number[1] not in numbers):
            continue
        if named and source not in named:
            continue
        if urls and url not in urls:
            continue
        if query.issue_id and value["id"] != str(query.issue_id):
            continue
        if identifiers and value["id"] not in identifiers:
            continue
        if not explicit and query.session_id and not any(
            r["session"] == str(query.session_id) for r in value["runs"]
        ):
            continue
        chosen = explicit or query.session_id
        if source and not source.startswith("github:"):
            chosen = chosen or re.search(rf"(?<![a-z0-9_-]){re.escape(source)}(?![a-z0-9_-])", message)
        if not chosen and value["state"] != "active":
            continue
        summary = book.summary(db, value)
        summary.update(version=value["version"], state=value["state"], source=url or value["source"])
        if chosen:
            exact.append(summary)
        else:
            suggestions.append(summary)
    if exact:
        return exact, True
    # 不根据时间猜测“上一个”，由用户确认目标后再取一次最新版本。
    return sorted(suggestions, key=lambda item: item["title"].casefold() not in message), False


def preview(manager, query: RouteQuery) -> dict:
    """通过 manager 读取 query 的目标及当前进度；只有可写且明确的单个目标才生成投递参数。"""
    action = intent(query)
    if action == "new":
        return {"action": "new", "matches": [], "target": None, "reason": "请核对目标项目并补充问题描述。"}
    book = manager.issue_book
    with book.store.transaction() as db:
        items, exact = matches(book, db, query)
        latest = items[0]["latest"] if exact and len(items) == 1 else None
        session = manager.management.stored(latest["session"], db) if latest else None
    result = {"action": "clarify", "matches": items[:30], "target": None, "reason": "请选择一张工单，或补充来源编号。"}
    if not exact or len(items) != 1:
        if not items:
            result["reason"] = "没有唯一匹配的工单，请核对项目与来源编号，或选择新建工单。"
        return result
    selected = items[0]
    if action == "status" or selected["state"] != "active":
        return dict(result, action="status", reason=selected["stage"])
    if session and session["state"] != "active":
        return dict(result, action="status", reason="会话已归档，请先恢复再继续。")
    if latest and selected["stage"] in {"排队中", "准备中", "待核对", "待审批", "待补充", "验证中"}:
        return dict(result, action="status", reason="请先在原任务处理当前状态。")
    run_id = latest["run_id"] if latest else None
    active = run_id and UUID(run_id) in manager.active_run_ids
    if latest and selected["stage"] == "修复中" and not active:
        return dict(result, action="status", reason="当前运行正在切换阶段，请刷新后再投递。")
    channel = "start" if not latest else "steer" if active else "followup"
    target = RouteTarget(issue_id=selected["id"], version=selected["version"], run_id=run_id, channel=channel)
    return dict(result, action="work", target=target.model_dump(mode="json"), reason=selected["stage"])


class Dispatch(RouteQuery):
    """一次显式确认的路由，仅携带消息和用户看过的目标，不接受外部命令、密钥或授权。"""

    target: RouteTarget  # 从预览原样带回，不能把查询改成执行。
    request_id: UUID = Field(strict=False)  # 同一确认重试始终沿用，服务端不因执行状态变化改投。

    def signature(self) -> str:
        """返回消息与目标的统一指纹，排除请求号本身，供重试比对。"""
        return payload_digest(self.model_dump(mode="json", exclude={"request_id"}))

    def existing(self, manager, db) -> dict | None:
        """在 db 事务中读取历史回执，manager 重新核对工单可见性；缺失返回 None，异文拒绝。"""
        row = db.execute("SELECT issue,digest,receipt FROM issue_dispatches WHERE id=?", (str(self.request_id),)).fetchone()
        if not row:
            return None
        if row[1] != self.signature():
            raise TaskError("request_conflict", "投递编号已用于其他消息，请重新预览。")
        manager.issue_book.visible(db, read_book(db, row[0]))
        return json.loads(row[2])

    def record(self, manager, db, run_id: str, session: str) -> dict:
        """在 manager 的接纳事务 db 内复核版本，保存 run_id 与 session 所属的精确回执并返回。"""
        value = read_book(db, self.target.issue_id)
        manager.issue_book.visible(db, value)
        check_version(value, self.target.version)
        latest = manager.issue_book.summary(db, value)["latest"]
        if value["state"] != "active" or (latest and latest["run_id"]) != (
            str(self.target.run_id) if self.target.run_id else None
        ):
            raise TaskError("route_stale", "工单或执行会话已变化，请重新预览。")
        receipt = dict(
            issue_id=value["id"], request_id=str(self.request_id), channel=self.target.channel,
            session_id=session, run_id=run_id, job_id=None if self.target.channel == "steer" else str(self.request_id),
            at=now(),
        )
        db.execute("INSERT INTO issue_dispatches VALUES (?,?,?,?)",
                   (str(self.request_id), value["id"], self.signature(), encode(receipt)))
        return receipt

    async def deliver(self, manager) -> dict:
        """调用 manager 的既有收件箱或作业队列，返回持久回执。仅在用户确认的投递方向仍有效时写入。"""
        from agent_harness.web.jobs import JobRequest
        from agent_harness.web.schemas import CreateRunRequest, FollowupRequest

        book = manager.issue_book
        with book.store.transaction() as db:
            previous = self.existing(manager, db)
            if previous:
                return previous
        plan = await asyncio.to_thread(manager.plan.get("issue.routing"), manager, self)
        if plan["target"] != self.target.model_dump(mode="json"):
            # 并发双击时，另一份相同请求可能在读取预览之前已提交。
            with book.store.transaction() as db:
                previous = self.existing(manager, db)
                if previous:
                    return previous
            raise TaskError("route_stale", "目标、阶段或要求已变化，请重新预览。")
        key, parent = self.request_id, self.target.run_id
        if self.target.channel == "steer":
            worker = manager._active.get(parent)
            if not worker or worker.cancelling or worker.finalizing or not worker.context or worker.context.phase == "artifact_collection":
                raise TaskError("runtime_not_running", "任务正在收尾，请重新预览。")
            session = plan["matches"][0]["latest"]["session"]
            with book.store.transaction() as db:
                previous = self.existing(manager, db)
                if previous:
                    return previous
                manager.management.require_active(session, db)
                ControlStore(manager.runs_root).input(str(parent), RuntimeInput(request_id=key, prompt=self.message), transaction=db)
                return self.record(manager, db, str(parent), session)
        if parent:
            request = JobRequest(request_id=key, parent_run_id=parent,
                                 followup=FollowupRequest(request_id=key, prompt=self.message))
        else:
            value = book.get(self.target.issue_id)
            revision = value["revisions"][-1]
            draft = IssueDraft.model_validate({k: revision[k] for k in IssueDraft.model_fields})
            request = JobRequest(request_id=key, create=CreateRunRequest(
                issue_id=self.target.issue_id, project_id=value["project_id"], execution_mode="isolated",
                prompt=self.message, issue=draft, base_ref=value["base_commit"],
            ))
        await manager.jobs.enqueue(request, route=self, wait_started=False)
        with book.store.transaction() as db:
            receipt = self.existing(manager, db)
            if receipt is None:
                raise TaskError("request_conflict", "编号已由其他作业使用，请核对运行队列。")
            return receipt


def install_routing(app, manager) -> None:
    """为 app 登记管理器 manager 的工单路由入口，使用宿主现有的访问校验。"""

    @app.post("/api/issue-routing/preview")
    async def resolve(query: RouteQuery) -> dict:
        """返回 query 的只读预览；查询进度或遇到歧义均不会触发模型。"""
        return await asyncio.to_thread(manager.plan.get("issue.routing"), manager, query)

    @app.post("/api/issue-routing/dispatch", status_code=202)
    async def dispatch(body: Dispatch) -> dict:
        """仅投递 body 指定的一条消息，返回可直接跳转的会话与作业标识。"""
        return await body.deliver(manager)
