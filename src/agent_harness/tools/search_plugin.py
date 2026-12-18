"""提供可按组合替换的工作区检索服务，内建实现复用同一套进程监督和路径核验。"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from agent_harness.execution.processes import ProcessRunner
from agent_harness.execution.search_worker import search_failure, supervise_search
from agent_harness.runtime.contributions import runtime_plugin
from agent_harness.tools.catalog import ToolInvocation
from agent_harness.tools.files import PythonSearchArguments, SearchFilesArguments

if TYPE_CHECKING:
    from agent_harness.tools.registry import ToolExecutor


@dataclass(frozen=True)
class WorkspaceSearch:
    """一次装配确定的检索契约，工具名、读权限与子角色范围由文件工具插件固定。"""

    arguments: type[SearchFilesArguments]  # 当前实现支持的参数，同时决定模型可见的 Schema。
    description: str  # 展示给模型的能力与使用限制。
    execute: Callable[["ToolExecutor", str, SearchFilesArguments, ToolInvocation], Awaitable[dict]]  # 实际接纳时提交开始事件。


async def supervised_search(host: "ToolExecutor", name: str, arguments: SearchFilesArguments, call: ToolInvocation) -> dict:
    """为 host 上的 name 检索已校验的 arguments，返回统一回执并累计清理状态。

    call 提供单调时钟截止时间和开始事件。独立调用临时保存进程输出，取消时将回执
    附到原异常，避免宿主将搜索进程的输出记为命令产物。
    """
    params = (host.workspace, host.runs_root, arguments, call.deadline, partial(host._started, call))
    try:
        if host.process_runner is not None:
            return host._observe(await supervise_search(host.process_runner, *params))
        with TemporaryDirectory(prefix="harness-search-") as directory:
            runner = ProcessRunner(host.config.limits, Path(directory) / "artifacts")
            return host._observe(await supervise_search(runner, *params))
    except asyncio.CancelledError as error:
        process = getattr(error, "harness_process_result", None)
        if isinstance(process, dict):
            error.harness_tool_receipt = host._observe(search_failure(process))
        raise


# 两个提供者互斥。默认组合只公开原字面量协议，选择 Python 提供者后才允许符号查询。
TEXT = runtime_plugin("search.text", services={"workspace.search": WorkspaceSearch(
    SearchFilesArguments,
    "区分大小写搜索字面量，返回相对路径和行号。优先指定子目录或精确 glob 文件名；用 read_file 的 start_line 读取命中附近。有限时及截断回执。",
    supervised_search,
)})
PYTHON = runtime_plugin("search.python", version="2", services={"workspace.search": WorkspaceSearch(
    PythonSearchArguments,
    "默认按区分大小写的字面量搜索。mode=python_symbol 按完整标识符查找 Python 类、函数和方法的定义，"
    "find_references 查引用，find_callers/find_callees 查调用方和被调用方，find_related_tests 查测试，"
    "get_impact_scope 查直接影响。均为静态候选，同名和动态派发须用 read_file 核对。解析失败见 skipped。",
    supervised_search,
)})
