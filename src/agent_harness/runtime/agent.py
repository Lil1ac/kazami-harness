"""可替换 Agent Loop 的公共协议，以及保证预算、工具门禁和回执配对的宿主驱动器。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Protocol

from agent_harness.providers.base import ModelResponse
from agent_harness.runtime.handoff import finish_root_handoff
from agent_harness.runtime.model_gateway import commit_response, execute_model
from agent_harness.runtime.pipeline import Pipeline, Stage, apply_decision
from agent_harness.runtime.progress import Remaining, after_batch, check_closeout, prepare_closeout
from agent_harness.runtime.receipts import record_tool, skipped
from agent_harness.runtime.runner import AgentStopped
from agent_harness.runtime.session import Session, Turn
from agent_harness.runtime.tool_batch import execute_batch


@dataclass(frozen=True)
class LoopReply:
    """提供给调度插件的只读响应视图，执行工具使用宿主保留的原始调用。"""

    has_tools: bool  # 为真时该批调用必须通过 execute_tools 收尾。
    content: str | None  # 已记录的模型回复正文；仅请求工具时可能为空。


class AgentLoopDriver(Protocol):
    """一次执行段允许 Loop 插件使用的受管操作。"""

    @property
    def remaining_model_turns(self) -> int:
        """返回当前段仍可消耗的模型轮次，已扣除父级为其他子段预留的额度。"""
        ...

    async def request(self) -> LoopReply:
        """按当前阶段构建消息和工具视图，核验预算并发单；未结算上一轮时拒绝新请求。"""
        ...

    async def execute_tools(self) -> None:
        """校验并执行最近响应的完整工具批，逐项写入回执；预算或权限中断按宿主语义结束。"""
        ...

    async def candidate(self) -> str | None:
        """核对最近的无工具答复；返回可交付正文，None 表示已有反馈要求继续请求。"""
        ...


class AgentLoop(Protocol):
    """agent.loop 服务的类型，返回候选后由宿主完成验收或发起修复。"""

    async def __call__(self, driver: AgentLoopDriver) -> str:
        """使用 driver 取得候选答复；交回文本不会结束宿主的独立验收。"""
        ...


class LoopDriver:
    """将一个活动 Session 绑定为可调度的模型与工具入口，禁止重发未结算步骤。"""

    def __init__(self, session: Session, pipeline: Pipeline):
        """绑定 session 的角色流水线 pipeline；当前尚无未结算的模型响应。"""
        self._session = session  # 段内状态，只由宿主执行和记录操作。
        self._pipeline = pipeline  # 与本段 Profile 和角色一致的已编译门禁。
        self._owner = asyncio.current_task()  # 一次策略调用的唯一写者；归还宿主后撤销，禁止后台任务串写该段。
        self._pending: ModelResponse | None = None  # 仅保留已落盘但未处理的当前批次。
        self._checked: str | None = None  # 已通过候选阶段的正文；宿主接收时避免重复触发业务检查。

    @property
    def remaining_model_turns(self) -> int:
        """返回本段当前可用模型轮次；每次调用重新计算父子共享账本。"""
        return self._session.context.available("model_turns")

    def _require_owner(self) -> None:
        """执行前确认仍在本次调度协程内；跨协程并发调用或持有上次句柄均拒绝。"""
        if self._owner is None or asyncio.current_task() is not self._owner:
            raise RuntimeError("Agent Loop 驱动器只能在所属调度协程内使用")

    async def request(self) -> LoopReply:
        """发起一次经过输入与预算门禁的模型请求，返回只读摘要；先前响应必须已经结算。"""
        self._require_owner()
        if self._pending is not None:
            raise RuntimeError("请先结算上一条模型响应")
        if self.remaining_model_turns <= 0:
            raise AgentStopped("limit_exceeded", "max_model_turns")
        await asyncio.sleep(0)
        session = self._session
        self._checked = None
        session.turn = Turn()
        apply_decision(session, await self._pipeline.run(Stage.INPUT, session))
        prepare_closeout(session)
        response = await execute_model(session)
        session.turn.response = response
        apply_decision(session, await self._pipeline.run(Stage.RESPONSE, session))
        commit_response(session, response)
        self._pending = response
        return LoopReply(bool(response.tool_calls), response.message.get("content"))

    async def execute_tools(self) -> None:
        """通过权限及预算入口处理等待的工具批次；重复调用或无工具的响应抛 RuntimeError。"""
        self._require_owner()
        response = self._pending
        if response is None or not response.tool_calls:
            raise RuntimeError("没有尚未结算的工具批次")
        self._pending = None  # execute_batch 接管整批回执，包括异常与取消的未执行项。
        session = self._session
        revised = apply_decision(session, await execute_batch(session, self._pipeline, response.tool_calls))
        settled = apply_decision(session, await self._pipeline.run(Stage.BATCH_END, session))
        if not revised and not settled and self.remaining_model_turns > 0:
            await after_batch(session)

    async def candidate(self) -> str | None:
        """消费无工具的模型答复，返回经候选检查的正文；待处理消息或报告会要求继续。"""
        self._require_owner()
        response = self._pending
        if response is None or response.tool_calls:
            raise RuntimeError("没有可交付的模型答复")
        self._pending = None
        return await self.check_candidate(response.message["content"])

    async def check_candidate(self, answer: str) -> str | None:
        """核对插件交回或模型生成的 answer；只接受文本，需继续规划时返回 None。"""
        if not isinstance(answer, str):
            raise TypeError("Agent Loop 必须返回候选答复正文")
        if self._checked == answer:
            return answer
        session = self._session
        if apply_decision(session, await self._pipeline.run(Stage.CANDIDATE, session)):
            return None
        if session.turn.handoff and session.progress.close:
            await check_closeout(session, answer)
        check = getattr(session.executor, "delivery_feedback", None)
        if check and not session.turn.handoff:
            feedback = await check()
            if feedback and self.remaining_model_turns > 0 and feedback != session.previous_delivery_feedback:
                session.previous_delivery_feedback = feedback
                session.append({"role": "user", "content": feedback}, "pipeline_feedback")
                return None
            if feedback and getattr(session.executor, "delivery", None) is not None:
                # 模型自称完成不能覆盖入口证明；没有纠正余量时保留原答复及宿主判断。
                session.context.result.final_answer = "未完成交付。" + feedback + "\n" + answer
                session.progress.phase = "blocked"
                session.progress.publish(session, Remaining.capture(session), "no_progress")
                raise AgentStopped("failed", "entry_unverified")
        if session.turn.handoff and session.turn.root_handoff_facts is not None:
            answer = finish_root_handoff(session, answer)
        self._checked = answer
        return answer

    def settle_abandoned(self, *, writable: bool = True) -> bool:
        """撤销驱动器并返回是否有未结算工具；writable=False 仅用于日志已损坏而无法补回执的情形。"""
        self._owner = None
        response, self._pending = self._pending, None
        if response is None or not response.tool_calls:
            return False
        if writable:
            for call in response.tool_calls:
                record_tool(self._session.context, call, skipped("loop_unsettled_tools"), self._session.messages)
        return True


async def next_candidate(driver: AgentLoopDriver) -> str:
    """默认策略按 driver 逐轮处理工具批次，直到获得候选；模型预算耗尽时报告稳定停止原因。"""
    while driver.remaining_model_turns > 0:
        reply = await driver.request()
        if reply.has_tools:
            await driver.execute_tools()
        else:
            answer = await driver.candidate()
            if answer is not None:
                return answer
    raise AgentStopped("limit_exceeded", "max_model_turns")
