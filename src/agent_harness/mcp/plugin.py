"""登记按本段固定工具选择与凭据读取器创建的 MCP 适配器。"""

from agent_harness.mcp.controller import McpController
from agent_harness.runtime.contributions import runtime_plugin

def bind(plan, context, executor, stack):
    """将本段固定 MCP 定义绑定到 executor 和权限控制器；此步只准备目录，不打开连接。"""
    controller = plan.get("mcp.factory")(context)
    executor.mcp = executor.permissions.external = controller
    if controller.entries:
        context.emit("mcp_prepared", {"tools": [{"name": name, "config": item["record"]["config"],
            "fingerprint": item["record"]["fingerprint"], "definition": item["tool"],
            "research": controller.research(name), "local_identity": item["local_identity"]}
            for name, item in controller.entries.items()]})


PLUGIN = runtime_plugin("runtime.mcp", bind=bind, services={"mcp.factory": McpController})
