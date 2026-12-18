"""提交工具配对、证据来源和进程清理的统一回执。"""

import json
from typing import TYPE_CHECKING

from agent_harness.providers.base import ToolCall
from agent_harness.schemas import ArtifactRef
from agent_harness.tools.files import fit_read_page

if TYPE_CHECKING:
    from agent_harness.runtime.runner import RunContext


def skipped(code: str, message: str | None = None) -> dict:
    """用 code 标识未完成或未执行的工具；message 为可选的具体补救提示。"""
    defaults = {
        "tool_timed_out": "工具超过运行截止时间。",
        "tool_cancelled": "工具执行已取消。",
        "skipped_timeout": "运行已到截止时间，未启动此工具。",
        "skipped_cancelled": "运行已取消，未启动此工具。",
    }
    return {"ok": False, "data": None, "error": {"code": code, "message": message or defaults.get(code, "该工具未能完成，运行已停止。")}, "truncated": False}


def record_tool(context: "RunContext", call: ToolCall, result: dict, messages: list[dict]) -> dict:
    """在 context 中为 call 提交结果 result、追加配对消息到 messages，返回已附证据并按预算分页的回执。"""
    accepted_command = call.name == "run_command" and (result.get("data") or {}).get("accepted")
    if result.get("ok") and not accepted_command and call.name not in {"task_create", "task_get", "task_list", "task_update", "memory_propose"}:
        # 回执明确返回可复制的证据引用，模型不必猜测供应商工具编号或当前运行编号。
        result = {**result, "evidence_ref": {"run_id": str(context.manifest.run_id), "tool_call_id": call.call_id}}
        policy = context.manifest.config.context
        if call.name == "read_file" and policy.compression in {"hybrid", "scoped"} and policy.budget_projection:
            # 先附证据再裁页，保证持久记录、续聊重建与模型看见的文件区间一致。
            result = fit_read_page(result, policy.inline_tool_bytes)
    # 命令原始输出引用相对其所属运行，跨轮回读时不能误用新运行目录。
    if context.manifest.config.context.compression != "off" and call.name == "run_command":
        result = {**result, "context_source_run_id": str(context.manifest.run_id)}
    rank = {"not_needed": 0, "complete": 1, "unknown": 2, "incomplete": 3}
    data = result.get("data") or {}
    status = data.get("cleanup_status", "not_needed")
    if status not in rank:
        raise ValueError("工具清理状态无效")
    references = [ArtifactRef.model_validate(raw) for raw in result.get("artifact_refs", [])]
    # 在事件提交前完成所有可能失败的本地转换，避免校验失败后为同一调用写第二条结果。
    content = json.dumps(result, ensure_ascii=False, allow_nan=False)
    context.emit("tool_result", {"call_id": call.call_id, "name": call.name, "result": result})
    if context.manifest.task.guidance:
        context.observations.observe(call.name, result.get("ok"), data.get("path") if isinstance(data, dict) else None)
    if rank[status] > rank[context.result.cleanup_status]:
        context.result.cleanup_status = status
    for reference in references:
        if reference.location == "run" and reference not in context.result.artifacts:
            context.result.artifacts.append(reference)
    messages.append({"role": "tool", "tool_call_id": call.call_id, "content": content})
    return result
