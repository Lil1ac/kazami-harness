"""贡献当前会话的工作项读取与变更；变更成功后发布持久快照。"""

from agent_harness.work.tasks import TASK_TOOLS
from agent_harness.tools.catalog import CONTROL, READ, group_tools, tool_plugin, tool_result


def enabled(host, name) -> bool:
    """仅已绑定当前会话工作项控制器时开放工具。"""
    return host.tasks is not None and (name != "read_issue_evidence" or bool(host.tasks.evidence_job))


async def execute(host, name, arguments, call):
    """提交当前会话工作项操作；写入时合并计划快照供页面和恢复使用。"""
    data = host.tasks.execute(name, arguments)
    if name in {"task_create", "task_update"}:
        host.planning.emit("tasks_snapshot", {"state": host.tasks.snapshot(), "planning": host.planning.state.model_dump(mode="json")})
    return tool_result(data)


PLUGIN = tool_plugin("tools.tasks", group_tools(TASK_TOOLS, execute, enabled, {
    "read_issue_evidence": READ, "task_list": READ, "task_get": READ, "task_create": CONTROL, "task_update": CONTROL,
}), version="2")
