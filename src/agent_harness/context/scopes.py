"""在同一 Agent 的已提交工具回执上重建子任务边界，供执行、历史投影和页面共用。"""

from dataclasses import dataclass, field
import json
from typing import Annotated
from uuid import uuid4

from pydantic import Field, StringConstraints

from agent_harness.context.archive import ContextArchive, encode
from agent_harness.execution.workspace import WorkspaceError
from agent_harness.schemas import DataModel, WorkScope


# 子任务的业务描述去除首尾空白，避免用空结论关闭仍需处理的工作。
class OpenScope(DataModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]  # 一项能独立给出结论的工作。
    task_id: str | None = Field(default=None, min_length=1, max_length=100)  # 可关联已有清单项，临时排查可省略。


# 关闭请求必须明确指向当前栈顶；错序调用不改变任何子任务。
class CloseScope(DataModel):
    scope_id: str = Field(pattern=r"^[a-f0-9]{32}$")  # open_scope 回执中的稳定编号。
    result: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]  # 返回给父任务的事实、局限或未解决事项。


SCOPE_TOOLS = {
    "open_scope": (OpenScope, "为多步子任务开启工作范围，返回 scope_id。可嵌套；简单操作可直接执行。"),
    "close_scope": (CloseScope, "用结论关闭最内层 scope_id，返回原始过程的 read_context 引用；继续父任务。"),
}  # 声明和执行共用同一组工具名及参数类型。


@dataclass
class ScopeSpan:
    """记录一个子任务在当前原始消息列表中的完整工具批次范围。"""

    scope: WorkScope  # 已确认的最新回执。
    start: int  # 开启工具所在整批之后的第一个消息索引。
    end: int | None = None  # 关闭工具所在整批的起点；未关闭时为空。


@dataclass
class ScopeHistory:
    """从同一条原始会话重建的工作树及关闭顺序；每次解析产生独立视图。"""

    spans: dict[str, ScopeSpan] = field(default_factory=dict)  # 按开启顺序索引全部范围。
    stack: list[str] = field(default_factory=list)  # 尚未关闭的父子路径，末项为当前目标。
    closed: list[ScopeSpan] = field(default_factory=list)  # 子范围先于父范围关闭。
    batch_start: int = 0  # 最近一个 assistant 调用批的原始起点，关闭时用于截取历史。

    def record(self, name: str, scope: WorkScope, boundary: int = 0) -> None:
        """提交 name 对应的成功开闭回执 scope。boundary 为开批之后或关批之前的索引；只展示树时可省略。"""
        top = self.stack[-1] if self.stack else None
        if name == "open_scope":
            if scope.scope_id in self.spans or scope.parent_id != top or scope.result is not None or scope.reference:
                raise ValueError("子任务开启回执与当前层级不一致")
            self.spans[scope.scope_id] = ScopeSpan(scope, boundary)
            self.stack.append(scope.scope_id)
            return
        if name != "close_scope" or top != scope.scope_id or scope.result is None:
            raise ValueError("子任务关闭回执与当前层级不一致")
        span = self.spans[top]
        if span.scope != scope.model_copy(update={"result": None, "reference": None}):
            raise ValueError("子任务关闭回执改变了任务身份")
        self.stack.pop()
        span.scope, span.end = scope, boundary
        self.closed.append(span)


def scope_history(messages: list[dict]) -> ScopeHistory:
    """从 messages 中核对已配对的成功范围回执，返回工作树；尾部可为正在执行的工具批。

    调用编号只在其所在的 assistant 批次内解析。中断、拒绝或跳过的调用没有成功回执，
    因此不会开启或关闭范围。成功回执与上次记录矛盾时抛 ValueError。
    """
    history = ScopeHistory()
    boundaries = {}
    batch_end = 0
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            raise ValueError("子任务历史消息格式无效")
        if message.get("role") != "tool":
            calls = (message.get("tool_calls") or []) if message.get("role") == "assistant" else []
            boundaries = {call["id"]: call["function"]["name"] for call in calls
                          if call["function"]["name"] in SCOPE_TOOLS}
            history.batch_start, batch_end = index, index + 1 + len(calls)
            continue
        name = boundaries.pop(message.get("tool_call_id"), None)
        if name is None:
            continue
        receipt = json.loads(message["content"])
        if not isinstance(receipt, dict) or type(receipt.get("ok")) is not bool:
            raise ValueError("子任务工具回执格式无效")
        if receipt.get("ok") is not True:
            continue
        scope = WorkScope.model_validate(receipt["data"])
        history.record(name, scope, batch_end if name == "open_scope" else history.batch_start)
    return history


def scope_receipt(arguments: OpenScope | CloseScope, messages: list[dict], archive: ContextArchive) -> dict:
    """根据已提交的 messages 生成本次开闭回执；archive 保存关闭批次之前的原文。

    返回值由正常工具链落盘后生效。关闭非栈顶抛可回传的业务错误；归档容量不足仍能提交结论，
    reference 为空时压缩器保留工作过程。一个批次内的其他调用与范围边界始终一起保留。
    """
    history = scope_history(messages)
    top = history.stack[-1] if history.stack else None
    if isinstance(arguments, OpenScope):
        return WorkScope(scope_id=uuid4().hex, parent_id=top, title=arguments.title,
                         task_id=arguments.task_id).model_dump()
    if arguments.scope_id != top:
        raise WorkspaceError("scope_not_active", f"只能关闭最内层子任务，当前编号为 {top or '无'}。")
    span = history.spans[top]
    source = messages[span.start:history.batch_start]
    reference = archive.save(encode(source)) if source else None
    return span.scope.model_copy(update={"result": arguments.result, "reference": reference}).model_dump()
