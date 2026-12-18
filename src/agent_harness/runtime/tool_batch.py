"""保证整批预算、权限执行入口与逐项回执配对。"""

import asyncio
from dataclasses import dataclass, field
from hashlib import sha256

from agent_harness.providers.base import ToolCall
from agent_harness.runtime.pipeline import Abort, Decision, Pipeline, Proceed, Replan, Stage
from agent_harness.runtime.progress import Remaining, editable
from agent_harness.runtime.receipts import record_tool, skipped
from agent_harness.runtime.runner import AgentStopped
from agent_harness.runtime.session import Session
from agent_harness.storage.runs import StorageError
from agent_harness.tools.registry import ToolExecutor
from agent_harness.tools.catalog import ToolInvocation


@dataclass
class ToolStep:
    """保留一个正在处理的调用及后续批次位置。"""

    call: ToolCall  # 模型或已批准接续指定的唯一调用。
    next_call: ToolCall | None = None  # 同批紧邻后续调用；最后一项时为空。
    remaining: int = 0  # 当前调用之后尚未处理的项目数。
    started: bool = False  # 真实工具边界已通过参数和权限检查。
    result: dict = field(default_factory=dict)  # 工具实际返回值；执行前为空。
    index: int = 0  # 在当前完整模型响应工具列表中的位置，从 0 开始。
    cancelled_result: dict | None = None  # 仅归属本次启动的进程回收证据，未取得时保持 None。


async def invoke_tool(session: Session, step: ToolStep, *, action_id: str | None = None) -> dict:
    """执行 step 指定的调用并返回结果；action_id 非空时关联已批准接续动作。

    执行入口统一负责权限和工作区检查，只有实际通过门禁后才记录 tool_started。
    调用方负责消费额度或核验既有动作，并为失败与取消提交配对回执。
    """
    context, executor, call = session.context, session.executor, step.call
    if asyncio.get_running_loop().time() >= context.deadline:
        raise TimeoutError
    journal = context.manifest.crash_recovery and action_id is None and session.turn.response_seq is not None
    identity = {"response_seq": session.turn.response_seq, "index": step.index, "call_id": call.call_id,
                "arguments_sha256": sha256(call.arguments_json.encode("utf-8", errors="surrogatepass")).hexdigest()} if journal else {}

    def write_fact(kind: str, facts: dict) -> None:
        """把受控文件写入 facts 绑定到本次真实调用，提交成功才允许继续。"""
        context.emit(kind, {**facts, **identity})

    def tool_started() -> None:
        """在执行器通知实际启动时记录调用事实；无返回值，影响取消回执语义。"""
        if asyncio.get_running_loop().time() >= context.deadline:
            raise TimeoutError
        fields = {"action_id": action_id} if action_id is not None else {}
        if isinstance(executor, ToolExecutor):
            spec = executor.catalog.get(call.name)
            fields["plugin"] = executor.tool_sources().get(call.name)
            fields["evidence_roles"] = sorted(spec.access.roles) if spec else []
        context.emit("tool_started", {"call_id": call.call_id, "name": call.name,
                                      "arguments_json": call.arguments_json, **fields, **identity,
                                     "title": executor.external_title(call.name) if isinstance(executor, ToolExecutor) else None})
        step.started = True

    invocation = ToolInvocation(call.call_id, context.deadline, tool_started, write_fact if journal else None)
    invoke = getattr(executor, "invoke", None)
    try:
        if invoke is not None:
            return await invoke(call.name, call.arguments_json, invocation)
        invocation.started()  # 简单注入执行器的入口即执行边界。
        return await executor.execute(call.name, call.arguments_json)
    except (asyncio.CancelledError, TimeoutError) as error:
        step.cancelled_result = getattr(error, "harness_tool_receipt", None)
        raise


def interrupted_result(session: Session, step: ToolStep | None, *, deadline_reached: bool = False) -> dict:
    """为 step 保存真实取消回执；None 为未开始，deadline_reached 用于显式截止拒绝。"""
    context = session.context
    timeout = deadline_reached or (context.timeout_scope.expired() if context.timeout_scope is not None
                                  else asyncio.get_running_loop().time() >= context.deadline)
    if step is not None and step.started:
        actual = step.cancelled_result
        if actual is not None:
            if timeout and step.call.name == "search_files":
                return {**actual, "data": {**actual["data"], "timed_out": True},
                        "error": {"code": "tool_timed_out", "message": "目录搜索超过运行截止时间。"}}
            return actual
        return skipped("tool_timed_out" if timeout else "tool_cancelled")
    return skipped("skipped_timeout" if timeout else "skipped_cancelled")


async def execute_batch(session: Session, pipeline: Pipeline, batch: list[ToolCall]) -> Decision:
    """执行完整 batch；返回阶段决定，重决策、异常与取消前先为其余调用配齐回执。"""
    context = session.context
    next_index = 0  # 指向第一条尚未保存回执的调用。
    step: ToolStep | None = None

    def commit(result: dict) -> dict:
        """保存当前调用的 result，推进索引并返回实际进入历史的回执，避免进度判断使用裁页前的文本。"""
        nonlocal next_index
        recorded = record_tool(context, batch[next_index], result, session.messages)
        next_index += 1
        return recorded

    def fill(decision: Decision) -> None:
        """按 decision 为未执行项批量保存原因；未声明原因时使用统一跳过说明。"""
        code = getattr(decision, "skip_code", None) or "skipped_stage"
        message = decision.skip_message if isinstance(decision, Replan) else None
        while next_index < len(batch):
            commit(skipped(code, message))

    if session.turn.handoff:
        blocked = Abort("limit_exceeded", "handoff_tools_disabled", "handoff_tools_disabled")
        fill(blocked)
        if session.turn.root_handoff_facts is not None:
            from agent_harness.runtime.handoff import record_root_handoff_finished

            record_root_handoff_finished(session, "invalid", reason="handoff_tools_disabled")
        return blocked
    # 模型可能返回未展示的写入调用。在首次副作用前整批退回，下一轮重新按宿主权限投影。
    limited = session.turn.strategy_tools
    if limited is not None and any(call.name not in limited for call in batch):
        blocked = Replan("上一轮为只读复查，工具批次未执行。请根据本轮实际工具继续。",
                         "strategy_read_only", "本次复查只允许已展示的只读工具。")
        fill(blocked)
        return blocked
    if len(batch) > context.available("tool_calls"):
        # 不截取带副作用的前缀。仅在仍可执行缩小后的请求并有一轮答复时退回一次。
        budget = Remaining.capture(session)
        if ((getattr(session.executor, "delivery", None) is not None or editable(session))
                and not session.progress.resized
                and budget.tools and budget.turns >= 2 and budget.seconds > 0):
            feedback = f"整批 {len(batch)} 个工具均未执行。剩余 {budget.tools} 次工具，请缩小到预算内的必要操作或直接说明结果。"
            smaller = Replan(feedback, "skipped_limit", "本批整体超出剩余工具次数，未执行。")
            fill(smaller)
            session.progress.resized = True
            session.progress.publish(session, budget, "batch_too_large")
            return smaller
        blocked = Abort("limit_exceeded", "max_tool_calls", "skipped_limit")
        fill(blocked)
        return blocked
    try:
        while next_index < len(batch):
            if asyncio.get_running_loop().time() >= context.deadline:
                raise TimeoutError
            remaining = len(batch) - next_index - 1
            step = ToolStep(batch[next_index], batch[next_index + 1] if remaining else None, remaining, index=next_index)
            session.tool = step
            decision = await pipeline.run(Stage.BEFORE_TOOL, session)
            if not isinstance(decision, Proceed):
                fill(decision)
                return decision
            await asyncio.sleep(0)  # 即使都是同步完成的本地调用，也在下次副作用前响应取消。
            if asyncio.get_running_loop().time() >= context.deadline:
                raise TimeoutError
            if context.available("tool_calls") <= 0:
                blocked = Abort("limit_exceeded", "max_tool_calls", "skipped_limit")
                fill(blocked)
                return blocked
            context.consume("tool")
            context.emit("tool_requested", {"call_id": step.call.call_id, "name": step.call.name})
            step.result = await invoke_tool(session, step)
            recorded = commit(step.result)
            session.progress.observe(step.call, recorded)
            if (context.result.cleanup_status not in {"unknown", "incomplete"}
                    and asyncio.get_running_loop().time() >= context.deadline):
                raise TimeoutError
            decision = await pipeline.run(Stage.AFTER_TOOL, session)
            if not isinstance(decision, Proceed):
                fill(decision)
                return decision
        return Proceed()
    except (asyncio.CancelledError, TimeoutError) as error:
        deadline_reached = isinstance(error, TimeoutError)
        if next_index < len(batch):
            current = step if step is not None and step.call is batch[next_index] else None
            commit(interrupted_result(session, current, deadline_reached=deadline_reached))
        while next_index < len(batch):
            commit(interrupted_result(session, None, deadline_reached=deadline_reached))
        raise
    except StorageError:
        raise  # 存储故障后没有可信写入者，不补造配对事件。
    except Exception as error:
        if next_index < len(batch) and step is not None and step.call is batch[next_index] and step.started:
            commit(skipped("tool_internal_error"))
        fill(Abort("failed", "tool_internal_error", "skipped_error"))
        if isinstance(error, AgentStopped):
            raise
        raise AgentStopped("failed", "tool_internal_error") from None
    finally:
        session.tool = None
