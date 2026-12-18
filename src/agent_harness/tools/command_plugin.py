"""贡献本地命令及其句柄工具；各调用只操作当前执行段的后台进程。"""

from agent_harness.execution.commands import COMMAND_TOOLS, output_page
from agent_harness.tools.catalog import COMMAND, HANDLE, ToolDefinition, group_tools, tool_error, tool_plugin, tool_result
from agent_harness.tools.command import RunCommandArguments, run_command


def handles_available(host, name) -> bool:
    """仅在当前段选用命令且已绑定命令控制器时开放句柄。"""
    return "run_command" in host.config.tools and host.commands is not None


async def run(host, name, arguments, call):
    """按 arguments 启动命令，call 的编号用于接纳幂等；返回完成结果或后台句柄。"""
    if host.process_runner is None:
        return tool_error("command_not_ready", "命令工具尚未绑定运行目录。")
    if host.commands is not None:
        data = await host.commands.start(arguments, call_id=call.call_id)
        if data.get("accepted"):
            return tool_result(data)
    else:
        data = await run_command(host.workspace, host.runs_root, arguments, host.process_runner, host.python_execution)
    return host._command_result(data)


async def handle(host, name, arguments, call):
    """按 name 观察、等待或停止 arguments 标识的本段进程，返回分页输出或真实终态。"""
    if name == "read_command":
        record = host.commands.get(arguments.command_id)
        page = output_page(host.run_dir, record, arguments.stream, arguments.offset, arguments.max_bytes)
        return tool_result({"command": record, "output": page})
    operation = host.commands.wait if name == "wait_command" else host.commands.stop
    return host._command_result(await operation(arguments.command_id))


PLUGIN = tool_plugin("tools.commands", (
    ToolDefinition("run_command", RunCommandArguments, "用argv数组在工作区运行程序，不自动解析Shell；python/python3使用本轮项目解释器和源码目录。background=true返回命令句柄，用read_command/wait_command/stop_command管理；目录有活动命令时不能写文件或再启动命令。接纳不代表成功，实际结束回执才可作证据。", run, COMMAND, label="执行命令"),
    *group_tools(COMMAND_TOOLS, handle, handles_available, dict.fromkeys(COMMAND_TOOLS, HANDLE)),
), requires=("commands.factory",))
