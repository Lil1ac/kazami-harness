"""贡献工作区文件、目录和受监督搜索工具。"""

from agent_harness.kernel import CompositionError, Plugin, Registration
from agent_harness.tools.catalog import SHARED_READ, WRITE, ToolDefinition, tool_result
from agent_harness.tools.files import (ReadFileArguments, WriteFileArguments, EditFileArguments,
                                     read_file, write_file, edit_file)
from agent_harness.tools.listing import ListFilesArguments, list_files
from agent_harness.tools.search_plugin import WorkspaceSearch


def list_available(host, name) -> bool:
    """判断能否派生目录工具；父级显式授予的子段和有规划控制器的根段均须有读权限。"""
    return "read_file" in host.config.tools and (host.planning is not None or host.readonly is not None or host.delegation_tools is not None)


async def read(host, name, arguments, call):
    """在 host 的授权目录读取 arguments 指定字节或行范围，返回带分页状态的回执。"""
    data = read_file(host.workspace, host.runs_root, arguments, host.config.limits.tool_output_preview_chars, host.config.limits.max_file_write_bytes)
    return tool_result(data, truncated=not data["eof"])


async def listing(host, name, arguments, call):
    """在 host 的授权目录列出一页子项；arguments 指定目录和分页参数。"""
    data = list_files(host.workspace, host.runs_root, arguments)
    return tool_result(data, truncated=data["truncated"])


async def write(host, name, arguments, call):
    """按 name 选择写入或局部编辑，给实际写入绑定 call 的日志并登记产物。"""
    operation = edit_file if name == "edit_file" else write_file
    data = operation(host.workspace, host.runs_root, arguments, host.config.limits.max_file_write_bytes, journal=call.journal)
    return host._observe({**tool_result(data), "artifact_refs": [{"location": "workspace", "path": data["path"], "kind": "file"}]})


# 固定的读写工具与检索服务共同组成文件工具组，目录权限统一由宿主核验。
READ_FILE = ToolDefinition("read_file", ReadFileArguments, "只读UTF-8文件。用start_line、max_lines定位目标行，或传字节offset。页长受max_bytes和回执预算约束；需要更多内容时按next_line或next_offset续读。sha256和newline来自完整文件；超出编辑预算时两者为空。",
                           read, SHARED_READ, label="读取文件")
FILE_OPERATIONS = (
    ToolDefinition("write_file", WriteFileArguments, "写入工作区 UTF-8 文件，默认禁止覆盖；修改已有文件优先使用 edit_file；整文件覆盖必须显式 overwrite=true，不具备版本冲突检查。写入有大小上限。",
                   write, WRITE, label="写入文件"),
    ToolDefinition("edit_file", EditFileArguments, "局部修改已有UTF-8文件：先read_file取得sha256，用expected_sha256校验完整版本。old_text须唯一匹配；统一LF/CRLF等价并保持原格式，mixed/cr须提供原换行。new_text可为空。file_changed或edit_not_found时重读核对，edit_ambiguous时增加上下文；禁止原样盲重试或覆盖绕过冲突。",
                   write, WRITE, label="局部编辑文件"),
    ToolDefinition("list_files", ListFilesArguments, "只读列举工作区目录的直接子项，无需执行命令。不递归；对子目录继续传directory。offset/limit分页，next_offset为空表示无下一页；truncated或skipped表示并非完整目录。",
                   listing, SHARED_READ, enabled=list_available),
)


def setup(ctx: Registration, config: dict) -> None:
    """在 ctx 中装配文件操作和检索服务，config 无专有选项；无效实现须在模型请求前拒绝。"""
    provider = ctx.get("workspace.search")
    if not isinstance(provider, WorkspaceSearch):
        raise CompositionError("tools.files 需要实现 WorkspaceSearch 契约的 workspace.search 服务")
    search = ToolDefinition("search_files", provider.arguments, provider.description, provider.execute,
                            SHARED_READ, label="搜索内容", starts_in_handler=True)
    for definition in (READ_FILE, search, *FILE_OPERATIONS):
        ctx.contribute("tools", definition.name, definition)


PLUGIN = Plugin("tools.files", "2", setup, requires=("workspace.search",))
