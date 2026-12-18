"""跨项目助手以本地事实回答进度。模型只能解释筛选条件，任何投递都要重新确认具体工单与渠道。"""

import asyncio
import json
import re
from collections import Counter
from typing import Literal
from uuid import UUID, uuid4, uuid5

from fastapi import Request
from pydantic import Field, ValidationError

from agent_harness.forge.intake import scope_digest
from agent_harness.forge.tapd import parse_link, source_link
from agent_harness.forge.routes import overview
from agent_harness.forge.store import digest, get
from agent_harness.issues.intake import conversation_config
from agent_harness.issues.materials import redact
from agent_harness.issues.routing import Dispatch, RouteQuery, RouteTarget
from agent_harness.issues.service import read_book
from agent_harness.review.analysis import ask
from agent_harness.schemas import DataModel
from agent_harness.work.tasks import TaskError

# 由宿主映射动作，模型和查询参数都不能产生批准、执行命令、发布或合并的权限。
ATTENTION = {"待审批", "待澄清", "待我审阅", "被阻塞", "待采纳"}
CLOSED = {"已交付", "已归档", "已关闭", "暂缓"}
NEXT = {"待审批": "处理审批", "待澄清": "补充信息", "待修复": "开始修复", "执行中": "查看进度",
        "被阻塞": "核对原因", "待我审阅": "审阅改动", "待采纳": "确认采纳", "等待 CI": "查看检查",
        "等待合并": "核对 PR", "已交付": "查看交付"}
Scope = Literal["全部", "进行中", "待我处理", "待修复", "执行中", "待审批", "待澄清", "待我审阅", "被阻塞",
                "待采纳", "等待 CI", "等待合并", "已交付", "暂缓", "已归档", "已关闭"]


class DeskQuery(DataModel):
    """多轮问题只引用用户明确选定的编号，不根据最近工作目录猜测目标。"""

    message: str = Field(default="", max_length=4000)  # 空串表示展示当前范围的状态总览。
    project_id: str = Field(default="", max_length=64)  # 空串表示跨项目。
    scope: Scope | None = None  # 有明确筛选时优先于文本理解。
    keyword: str | None = Field(default=None, max_length=120)  # 重查可保留已解释的关键词，None 才解析问句。
    references: list[str] = Field(default_factory=list, max_length=30)  # 引用上轮已看到的工单 UUID。
    interpret: bool = False  # 仅明确选择才把脱敏问题交给主模型，不发送列表与源码。
    offset: int = Field(default=0, ge=0)  # 分页以工单计，不影响全范围总数。


class Selection(DataModel):
    """可由模型产生的最小查询，未知字段、工单目标或工具请求一律拒绝。"""

    scope: Scope  # 仍须在宿主按真实状态核对。
    keyword: str = Field(default="", max_length=120)  # 只允许提问原文中的短语，禁止创造检索事实。


def local_scope(message: str) -> str:
    """从 message 识别常见口语状态和明确分组，无法解析时只列未结束工单。"""
    if re.search(r"等我|需要我|待我处理|轮到我|我该|待办", message):
        return "待我处理"
    for name in ("待审批", "待澄清", "待修复", "被阻塞", "待我审阅", "待采纳", "等待 CI", "等待合并",
                 "执行中", "已交付", "已归档", "已关闭", "暂缓", "全部"):
        if name in message:
            return name
    for pattern, name in [(r"卡住|失败|阻塞|出错", "被阻塞"), (r"审阅|评审|review", "待我审阅"),
                          (r"待处理|未开始|没开始|还没修", "待修复"), (r"在修|修复中|正在跑|排队", "执行中"),
                          (r"已经完成|已合入|修好", "已交付"), (r"所有|总共|一共", "全部")]:
        if re.search(pattern, message, re.I):
            return name
    return "进行中"


async def select(manager, body: DeskQuery) -> Selection:
    """解释 body 中的状态和关键字。manager 只对显式智能查询调用一次无工具模型，失败时保留手动入口。"""
    if body.interpret and body.message.strip():
        report = redact(body.message)
        result = await ask(manager, conversation_config(manager), "只提取工单状态筛选和要搜索的标题关键词。"
                           "未指定状态用进行中，未指定关键词用空串。关键词必须逐字摘自问题。不得返回工具或指令。",
                           {"question": report}, schema=Selection.model_json_schema())
        try:
            choice = Selection.model_validate(result["data"])
            if choice.keyword and choice.keyword not in report:
                raise ValueError
            return choice.model_copy(update={"scope": body.scope or choice.scope})
        except (ValueError, ValidationError):
            raise TaskError("assistant_query", "无法确认筛选范围，请直接选择工单分组。") from None
    if body.keyword is not None:
        return Selection(scope=body.scope or local_scope(body.message), keyword=body.keyword)
    keyword = re.search(r'[“"]([^”"]{1,120})[”"]', body.message)
    return Selection(scope=body.scope or local_scope(body.message), keyword=keyword[1] if keyword else "")


# 识别完整引用后再解析动作，防止链接或 UUID 里的短编号被误认为另一张工单。
IDENTIFIER = re.compile(
    r"https?://(?:github\.com/[a-z0-9_.-]+/[a-z0-9_.-]+/issues/\d+|(?:www\.)?tapd\.cn/[a-z0-9_./-]+)"
    r"|[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}"
    r"|(?:[#＃]|工单号)\s*\d+|(?<![a-z0-9_-])[a-z][a-z0-9_-]*-\d+(?![a-z0-9_-])"
)


def _identifiers(message: str) -> set[str]:
    """提取 message 的链接、UUID、来源编号及 #序号，移除更长标识再匹配短号以免跨仓库误选。"""
    values = set()
    for match in IDENTIFIER.findall(message.casefold()):
        value = re.sub(r"\s+", "", match.replace("＃", "#").replace("工单号", "#")).rstrip("/.")
        # 导入时保存的是标准地址，同一条缺陷的新版详情链接也必须精确命中。
        tapd = parse_link(value) if value.startswith("https://") else None
        values.add(source_link(*tapd) if tapd else value)
    return values


def _include(scope: str, group: str) -> bool:
    """按 scope 选择真实 group，聚合类只用服务端状态。"""
    if scope == "待我处理":
        return group in ATTENTION
    if scope == "进行中":
        return group not in CLOSED
    return scope == "全部" or group == scope


def query(manager, body: DeskQuery, choice: Selection) -> dict:
    """按 body 和 choice 在一个读快照内聚合跨项目进度，隐藏已删除会话，只返回当前页和有界摘要。"""
    names = {p.id: p.label for p in manager.catalog.project_presets()}
    duplicates = Counter(names.values())  # 展示名允许相同，查询统计始终以登记编号为准。
    terms = _identifiers(body.message)
    hits, counts, projects = Counter(), Counter(), Counter()
    records = []
    pending = Counter()
    total = 0
    with manager.issue_book.store.transaction() as db:
        for row in db.execute("SELECT body FROM issues WHERE (?='' OR project=?) "
                              "ORDER BY json_extract(body,'$.updated_at') DESC,id", (body.project_id, body.project_id)):
            book = json.loads(row[0])
            if body.references and book["id"] not in body.references:
                continue
            try:
                manager.issue_book.visible(db, book)
            except TaskError:
                continue
            identifiers = {book["source"].casefold(), book["source_url"].casefold().rstrip("/"), book["id"]}
            number = re.search(r"(?:^|[/#-])(\d+)$", book["source_url"] or book["source"])
            if number:
                identifiers.add("#" + number[1])
            matching = terms & identifiers
            if terms and not matching:
                continue
            info = overview(manager.forge, db, book)
            project = names.get(book["project_id"], book["project_id"])
            if choice.keyword.casefold() not in " ".join((project, info["source"], book["revisions"][-1]["actual"])).casefold():
                continue
            hits.update(matching)
            group = info["group"]
            counts[group] += 1
            if not _include(choice.scope, group):
                continue
            total += 1
            projects[book["project_id"]] += 1
            if duplicates[project] > 1:
                project += " · " + book["project_id"]
            if body.offset < total <= body.offset + 30:
                records.append(dict(info, project=project, next=NEXT.get(group, "查看工单"), version=book["version"]))
        if not terms and not body.references and not choice.keyword:
            for row in db.execute("SELECT body FROM forge_actions WHERE json_extract(body,'$.kind')='triage' "
                                  "AND (?='' OR project=?)", (body.project_id, body.project_id)):
                item = json.loads(row[0])
                rule = get(db, "tapd_rules" if item["source"] == "tapd" else "forge_rules", item["project"])
                if rule and rule["enabled"] and rule["version"] == item["rule"]:
                    pending[item["stage"]] += 1
    note = "、".join(f"{name} {count} 张" for name, count in counts.most_common() if _include(choice.scope, name))
    answer = f"{choice.scope}共 {total} 张工单，涉及 {len(projects)} 个项目。" if total else "当前范围没有匹配的工单。"
    if len([name for name in counts if _include(choice.scope, name)]) > 1:
        answer += note + "。"
    if pending["questions"] and choice.scope in {"待我处理", "待澄清", "全部", "进行中"}:
        answer += f"另有 {pending['questions']} 条外部报告待补充。"
    return dict(answer=answer, scope=choice.scope, keyword=choice.keyword, total=total, counts=counts, projects=projects,
                pending=pending, items=records, missing=sorted(terms - set(hits)), ambiguous=sorted(k for k, v in hits.items() if v > 1))


class BatchTarget(DataModel):
    """用户显式引用一条工单，客户端不能指定命令、工具、分支或模型。"""

    issue_id: UUID = Field(strict=False)  # 来自单条工单或上轮查询结果。
    version: int = Field(ge=1)  # 用户看到的工单版本。
    message: str = Field(default="", max_length=8000)  # 空串仅适用于初次修复，默认采用已确认的工单描述。


class BatchRequest(DataModel):
    """多项预览，共同指令须由用户逐项核对，每次只准备有限数量的子任务。"""

    items: list[BatchTarget] = Field(min_length=1, max_length=10)  # 只处理明确选择的目标，禁止重复。


class Confirmed(DataModel):
    """确认包不可改变预览项顺序、数量、目标、范围、动作或消息。"""

    request_id: UUID = Field(strict=False)  # 失败重试复用，子作业按此号和工单 UUID 派生。
    items: list[BatchTarget] = Field(min_length=1, max_length=10)  # 用户看过的可接纳项。
    stamps: list[str] = Field(min_length=1, max_length=10)  # 每项的作业通道、权限、基线及正文摘要。


def dispatchable(manager, db, book: dict) -> dict:
    """在 db 核对 manager 中 book 的阶段、接手和自动化状态。预览与接纳共用同一判断，冲突时拒绝投递。"""
    state = overview(manager.forge, db, book)
    if state["group"] in CLOSED | {"待审批", "待澄清", "待采纳", "等待 CI", "等待合并"}:
        raise TaskError("route_blocked", "请先在工单中处理当前阶段。")
    if (get(db, "handoffs", book["id"]) or {}).get("action") == "take":
        raise TaskError("route_blocked", "该工单已由人工接手。")
    if (state.get("intake") or {}).get("stage") in {"ready", "await_checks", "repair", "checking"}:
        raise TaskError("route_blocked", "自动处理正在交接，请先核对作业。")
    return state


def prepare(manager, item: BatchTarget) -> tuple[dict, str]:
    """用当前 manager 解析 item，固定规则、目标、版本和权限摘要，返回可显示计划及防误投指纹。"""
    book = manager.issue_book.get(item.issue_id)
    if book["version"] != item.version:
        raise TaskError("route_stale", "工单已经更新，请重新选择。")
    plan = manager.plan.get("issue.routing")(manager, RouteQuery(message=item.message.strip() or "开始修复",
        project_id=book["project_id"], issue_id=item.issue_id, intent="work"))
    if not plan["target"]:
        raise TaskError("route_stale", plan["reason"])
    target = plan["target"]
    draft = book["revisions"][-1]
    if target["channel"] != "start" and not item.message.strip():
        raise TaskError("route_instruction", "请为已开始的任务填写本次意见。")
    with manager.issue_book.store.transaction() as db:
        state = dispatchable(manager, db, book)
    scope = scope_digest(manager.forge, book["project_id"])
    summary = dict(target=target, project=book["project_id"], title=state["title"], base=book["base_commit"],
                   stage=state["stage"], delivery=draft["delivery"], checks=list(draft["commands"]),
                   message=item.message.strip() or "按已确认工单开始修复", repairs=draft["repair_limit"])
    return summary, digest(summary, scope, item.model_dump(mode="json"))


def unique(items: list[BatchTarget]) -> None:
    """检查 items 不重复投递同一工单，否则拒绝整个请求。"""
    if len({item.issue_id for item in items}) != len(items):
        raise TaskError("route_duplicate", "请勿重复选择同一工单。")


def start_targets(body: DeskQuery, answer: dict) -> list[BatchTarget]:
    """仅从 body 原文和 answer 中逐一命中的待修复工单提取预览目标。歧义、缺号、附加要求或翻页都返回空。"""
    items = answer["items"]
    if (body.scope is not None or body.offset or body.keyword is not None or answer["missing"] or answer["ambiguous"]
            or not 1 <= len(items) <= 10 or len(items) != answer["total"]
            or any(item["group"] != "待修复" for item in items)):
        return []
    # 仅预览“按工单原文修复”。禁止模型选择对象、丢弃补充要求或将“不要修复”解释为修复。
    text = body.message.strip().casefold()
    terms = _identifiers(text)
    if "\x00" in text:
        return []
    words = IDENTIFIER.sub("\x00", text)
    prefix = r"(?:请\s*)?(?:帮我\s*)?(?:开始\s*)?修复\s*"
    if terms:
        if (len(terms) != len(items) or not re.fullmatch(
                prefix + r"(?:工单\s*)?\x00(?:(?:\s*(?:、|，|,|和|及|与)\s*|\s+)\x00)*[。！!]?", words)):
            return []
    elif not (body.references and {item["id"] for item in items} == set(body.references)
              and re.fullmatch(prefix + r"(?:这些|所选|这几张)(?:工单)?[。！!]?", words)):
        return []
    return [BatchTarget(issue_id=item["id"], version=item["version"]) for item in items]


def plan_batch(manager, request: BatchRequest) -> dict:
    """为 request 逐项生成计划，返回可确认的部分和明确排除原因，预览不分配作业或调用模型。"""
    unique(request.items)
    accepted, blocked, items, stamps = [], [], [], []
    for item in request.items:
        try:
            proposal, stamp = prepare(manager, item)
            accepted.append(proposal)
            items.append(item.model_dump(mode="json"))
            stamps.append(stamp)
        except TaskError as error:
            blocked.append(dict(issue_id=str(item.issue_id), reason=error.message))
    return dict(plans=accepted, blocked=blocked, confirmation=dict(request_id=str(uuid4()), items=items, stamps=stamps)
                if items else None)


class PlannedDispatch(Dispatch):
    """批量投递也使用原有 Dispatch，补充最后一次对项目策略和人工接手的事务内核对。"""

    environment: str  # 与展示给用户的项目权限和模型配置一致。
    stage: str  # 预览时可执行的具体阶段。

    def record(self, manager, db, run_id: str, session: str) -> dict:
        """在 manager 的 db 事务确认执行条件，再持久化 run_id 和 session；当场变化则回滚接纳。"""
        book = read_book(db, self.target.issue_id)
        state = dispatchable(manager, db, book)
        if state["stage"] != self.stage or scope_digest(manager.forge, self.project_id) != self.environment:
            raise TaskError("route_stale", "接纳前项目或工单已发生变化，请重新预览。")
        return super().record(manager, db, run_id, session)


def receipt(manager, key: str, issue: UUID) -> dict | None:
    """按 key 和 issue 读取已提交的投递，manager 复查可见性，未投递或不可见均返回空。"""
    with manager.issue_book.store.transaction() as db:
        previous = db.execute("SELECT receipt FROM issue_dispatches WHERE id=? AND issue=?",
                              (key, str(issue))).fetchone()
        if previous:
            try:
                manager.issue_book.visible(db, read_book(db, issue))
                return json.loads(previous[0])
            except TaskError:
                return None
    return None


async def deliver_batch(manager, body: Confirmed) -> dict:
    """将 body 中各项投递给原有 Dispatch，返回逐项持久回执。重试先读旧回执，单张变更不影响其他任务。"""
    unique(body.items)
    if len(body.items) != len(body.stamps):
        raise TaskError("route_stale", "确认内容不完整，请重新预览。")
    signature = digest(body.model_dump(mode="json"))
    batch = str(body.request_id)
    with manager.issue_book.store.transaction() as db:
        db.execute("INSERT OR IGNORE INTO issue_batches VALUES (?,?)", (batch, signature))
        if db.execute("SELECT digest FROM issue_batches WHERE id=?", (batch,)).fetchone()[0] != signature:
            raise TaskError("request_conflict", "本次确认已用于不同的投递，请重新预览。")
    results = []
    for item, stamp in zip(body.items, body.stamps):
        key = str(uuid5(body.request_id, str(item.issue_id)))
        try:
            if previous := receipt(manager, key, item.issue_id):
                results.append(previous)
                continue
            proposal, current = await asyncio.to_thread(prepare, manager, item)
            if current != stamp:
                raise TaskError("route_stale", "预览后工单、授权或执行阶段已更新，请重新预览。")
            environment = scope_digest(manager.forge, proposal["project"])
            if digest(proposal, environment, item.model_dump(mode="json")) != stamp:
                raise TaskError("route_stale", "项目设置已变化，请重新预览。")
            dispatch = PlannedDispatch(request_id=key, target=RouteTarget.model_validate(proposal["target"]),
                issue_id=item.issue_id, project_id=proposal["project"], intent="work", message=proposal["message"],
                environment=environment, stage=proposal["stage"])
            results.append(await dispatch.deliver(manager))
        except TaskError as error:
            results.append(receipt(manager, key, item.issue_id) or dict(issue_id=str(item.issue_id), error=error.message))
        except Exception:
            # 事务可能已提交，只是返回过程出错。先按原编号读取，绝不猜测是否已创建作业。
            results.append(receipt(manager, key, item.issue_id) or dict(
                issue_id=str(item.issue_id), uncertain=True, error="未确认接纳结果，请用原请求核对回执。"))
    return dict(request_id=batch, items=results)


def lookup_batch(manager, body: Confirmed) -> dict:
    """核对 body 的原始整批摘要并返回 manager 已接纳的可见回执，缺失项不派发、不重新触发模型。"""
    batch = str(body.request_id)
    with manager.issue_book.store.transaction() as db:
        row = db.execute("SELECT digest FROM issue_batches WHERE id=?", (batch,)).fetchone()
        if not row or row[0] != digest(body.model_dump(mode="json")):
            raise TaskError("request_conflict", "不能核对这次投递，请检查原请求和最近投递记录。")
    results = []
    for item in body.items:
        key = str(uuid5(body.request_id, str(item.issue_id)))
        results.append(receipt(manager, key, item.issue_id) or dict(
            issue_id=str(item.issue_id), uncertain=True, error="尚无可见的接纳回执，请先在工单详情核对。"))
    return dict(request_id=batch, items=results)


def recent(manager) -> list[dict]:
    """恢复 manager 最近可见的投递记录，只展示工单标题与回执，不额外保存原始反馈。"""
    result = []
    with manager.issue_book.store.transaction() as db:
        for row in db.execute("SELECT d.receipt,i.body FROM issue_dispatches d JOIN issues i ON d.issue=i.id "
                              "ORDER BY d.rowid DESC"):
            book = json.loads(row[1])
            try:
                manager.issue_book.visible(db, book)
            except TaskError:
                continue
            result.append(dict(json.loads(row[0]), title=book["revisions"][-1]["actual"][:80], project=book["project_id"]))
            if len(result) >= 20:
                break
    return result


def install(app, manager) -> None:
    """在 app 注册 manager 的统一工作台操作，单个工单、批量选择和助手复用相同的投递能力。"""
    @app.post("/api/assistant/query")
    async def ask_desk(body: DeskQuery, request: Request):
        """按 body 查询可见工单，不启动任务，仅允许 request 中有操作权的身份调用智能解释。"""
        if getattr(request.state, "worker_role", None) == "viewer" and body.interpret:
            from fastapi.responses import JSONResponse
            return JSONResponse({"error": {"code": "worker_forbidden", "message": "只读连接不能调用模型。"}}, 403)
        choice = await select(manager, body)
        answer = await asyncio.to_thread(query, manager, body, choice)
        if getattr(request.state, "worker_role", None) != "viewer" and (items := start_targets(body, answer)):
            # 只生成与手动选择相同的预览，真正接纳仍要求原样提交逐项确认包。
            answer["proposal"] = await asyncio.to_thread(plan_batch, manager, BatchRequest(items=items))
        return answer

    @app.post("/api/assistant/preview")
    async def preview(body: BatchRequest):
        """展示 body 已选工单的有限动作。"""
        return await asyncio.to_thread(plan_batch, manager, body)

    @app.post("/api/assistant/confirm", status_code=202)
    async def confirm(body: Confirmed):
        """逐项核对并接纳 body，返回回执或阻塞原因。"""
        return await deliver_batch(manager, body)

    @app.post("/api/assistant/receipts")
    def receipts(body: Confirmed):
        """只查询 body 对应的整批回执，不重新提交任何工单。"""
        return lookup_batch(manager, body)

    @app.get("/api/assistant/history")
    async def history():
        """返回当前可见的已确认投递，供重新打开客户端时跟进。"""
        return await asyncio.to_thread(recent, manager)
