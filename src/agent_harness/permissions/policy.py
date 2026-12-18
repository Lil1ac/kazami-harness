"""无副作用的权限判定及任务局部的文件访问范围，不解析命令的自然语言含义。"""

from contextvars import ContextVar
from pathlib import Path

from agent_harness.permissions.models import PermissionPolicy


# 上下文按 asyncio 任务隔离；子 Agent 继承父级目录范围，普通宿主文件收集不受此上下文影响。
FILE_SCOPE: ContextVar[tuple[Path, tuple[Path, ...]] | None] = ContextVar("permission_file_scope", default=None)


def roots(workspace: Path, values: list[str]) -> tuple[Path, ...]:
    """将已校验的相对 values 解析为 workspace 内目录；返回元组，链接越界时抛 ValueError。"""
    result = tuple((workspace / value).resolve() for value in values)
    if any(not path.is_relative_to(workspace.resolve()) for path in result):
        raise ValueError("权限目录解析到工作区外")
    return result


def path_allowed(path: Path, allowed: tuple[Path, ...], *, directory: bool = False) -> bool:
    """判断 path 是否属于 allowed；directory=True 允许遍历授权目录的祖先，仍不允许读取旁支文件。"""
    return any(path.is_relative_to(root) or (directory and root.is_relative_to(path)) for root in allowed)


def evaluate(policy: PermissionPolicy, mode: str, operation: str | None, *, planning: bool = False,
             planning_allowed: bool = False, research_allowed: bool = False) -> str:
    """将宿主 policy、会话 mode 与工具声明的操作/限制取交集，返回 allow/ask/deny。

    operation=None 或未知操作一律拒绝。只读和控制操作不会因 strict 模式而获得额外文件或命令权限。
    """
    if operation in {"write", "command", "verification"} and (planning or mode == "research"):
        return "deny"  # 写操作的硬上限归宿主；插件标记只允许进一步收窄权限。
    if planning and not planning_allowed or mode == "research" and not research_allowed:
        return "deny"
    if operation == "read":
        return "allow" if policy.read == "allow" else "deny"
    if operation in {"handle", "control"}:
        return "allow"
    if operation not in {"write", "command", "verification"}:
        return "deny"
    host = getattr(policy, operation)
    if host == "deny":
        return "deny"
    return "ask" if host == "ask" or mode == "strict" else "allow"
