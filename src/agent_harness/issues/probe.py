"""只在一次性代码副本里生成自测文件，输出沿用受控进程回执。自测不计作独立验收。"""

from pathlib import Path

from agent_harness.execution.python import prepare_python_execution
from agent_harness.projects.integration_files import IntegrationFiles, checked_path, git
from agent_harness.projects.issue_checks import _disk, _scratch
from agent_harness.projects.manager import ProjectError, ProjectManager
from agent_harness.work.tasks import TaskError


def _prepare(root: Path, workspace: Path, execution, probe):
    """把 workspace 的有效 Git 文件复制到新 root，按 execution 重建源码搜索路径，返回临时解释器快照。

    probe 只可在副本新增一份 UTF-8 文件。缺失基线、路径碰撞、链接或复制不完整时阻止命令。
    """
    if not (workspace / ".git").exists():
        raise TaskError("probe_git_required", "临时自测需要 Git 项目。")
    files = IntegrationFiles(root)
    names = git(workspace, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
    paths = [name.decode("utf-8") for name in names.split(b"\0") if name]
    repo = root / "repo"
    files.materialize(repo, files.scan(workspace, paths))
    test = checked_path(repo, probe.path)
    test.parent.mkdir(parents=True, exist_ok=True)
    if test.exists():
        raise TaskError("probe_collision", "临时自测不能覆盖现有文件，请指定新的测试文件名。")
    with test.open("xb") as stream:
        stream.write(probe.content.encode("utf-8"))
    sources = [path.relative_to(workspace).as_posix() for path in execution.python_paths[1:]]
    return prepare_python_execution(repo, sources, python_executable=str(execution.executable) if execution.executable else None)


async def run_probe(workspace: Path, runs_root: Path, arguments, runner, execution, command_id, on_spawn) -> dict:
    """按 arguments 在 runs_root 一次性副本自测，返回 runner 的原始回执，不回写 workspace。

    execution 固定原解释器；command_id、on_spawn 沿用普通进程生命周期，缺省时不追踪句柄。
    取消时先回收进程再清理副本。这里仅隔离工作目录，命令权限和系统资源仍受宿主策略约束。
    """
    from agent_harness.tools.command import run_command

    parent = runs_root.resolve() / ".issue-probes"
    try:
        ProjectManager._safe_mkdir(parent)
        async with _scratch(parent) as root:
            snapshot = await _disk(_prepare, root, workspace, execution, arguments.probe)
            # 临时仓库在运行记录根内。将该副本自身的 .git 作为受保护区域，cwd 仍只可位于副本内部。
            plain = arguments.model_copy(update={"probe": None})
            return await run_command(snapshot.workspace, snapshot.workspace / ".git", plain, runner, snapshot,
                                     command_id=command_id, on_spawn=on_spawn)
    except (OSError, ProjectError, UnicodeError):
        raise TaskError("probe_unavailable", "无法创建完整自测副本，请检查路径、文件类型及可用空间。") from None
