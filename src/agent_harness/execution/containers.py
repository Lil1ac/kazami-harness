"""托管节点的进程边界。宿主保管模型、Git 与队列，只把一次性工作区内容暴露给断网进程。"""

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
from uuid import uuid4

from agent_harness.execution.python import validate_python_execution
from agent_harness.projects.issue_docker import IMAGE_ID, ensure_removed, local_engine
from agent_harness.work.tasks import TaskError

REPOSITORY = "/tmp/repo"  # 断网副本，验收回执映射与容器实际执行目录必须一致。

# 模型参数只作为位置参数传给 exec，永远不拼入 shell。临时改动只在本次容器中有效。
BOOT = """set -eu
[ -r /input ] && [ -x /input ] || exit 125
mkdir /tmp/repo
for f in /input/* /input/.[!.]* /input/..?*; do
  [ -e "$f" ] || [ -L "$f" ] || continue
  [ "$f" = /input/.git ] || cp -RP "$f" /tmp/repo/ || exit 125
done
cd "$1" || exit 125
shift
exec "$@"
"""


@dataclass(frozen=True)
class Sandbox:
    """固定到托管节点及其私有记录目录的 Docker 能力，不能由模型或页面传入。"""

    image: str  # 本机 Linux 镜像完整内容 ID，绝不按标签拉取。
    owner: str  # 本记录根的随机所有权标签，用于重启识别孤儿容器。

    records: Path  # 运行根下的临时自测副本和命令导出区。
    trees: Path  # 只接收节点工作树中的 Git 检出，绝不挂载来源仓库。

    def export(self, workspace: Path, dest: Path, cwd: Path) -> None:
        """把 workspace 中的普通项目文件导出到空目录 dest，保留相对 cwd，失败时整次拒绝。

        链接工作树只取跟踪和未忽略的新增文件。临时验收仓库的文件均来自冻结清单，
        需包含清单里已跟踪但被忽略的条目。两者均不向容器暴露 Git 元数据和真实目录。
        """
        from agent_harness.projects.integration_files import MAX_BYTES, MAX_FILES, checked_path, git, identity, read_file
        try:
            identity(workspace)
            metadata = workspace / ".git"
            if metadata.is_symlink() or metadata.is_junction():
                raise ValueError
            if metadata.is_file() and self.trees in workspace.parents:
                flags = ["--exclude-standard"]
            elif metadata.is_dir() and any(parent in workspace.parents for parent in (
                    self.records / ".issue-probes", self.trees / ".issue-checks", self.trees / ".integrations")):
                flags = []
            else:
                raise ValueError
            raw = git(workspace, "ls-files", "--cached", "--others", *flags, "-z")
            names = {item.decode("utf8") for item in raw.split(b"\0") if item}
            if len(names) > MAX_FILES:
                raise ValueError
            total = 0
            for name in sorted(names):
                source = checked_path(workspace, name)
                if not source.exists():
                    continue
                info, content = read_file(source)
                total += len(content)
                if total > MAX_BYTES:
                    raise ValueError
                out = checked_path(dest, name)
                out.parent.mkdir(parents=True, exist_ok=True)
                with out.open("xb") as stream:
                    stream.write(content)
                if os.name != "nt":
                    out.chmod(info["mode"])
            (dest / cwd.resolve(strict=True).relative_to(workspace)).mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                # 私有外层仍为 0700。只放开已导出的副本，避免宿主是 root 或 umask 较严时容器用户读到空目录。
                for directory, _, _ in dest.walk():
                    directory.chmod(0o755)
        except (OSError, ValueError):
            raise TaskError("worker_command", "无法完整导出本次工作树，请核对文件、目录归属和大小限制。") from None

    def engine(self) -> str:
        """返回核验后的本机引擎路径；无法证实可用时停止，绝不回退到宿主解释器。"""
        cli = local_engine(self.image)
        if not cli:
            raise TaskError("worker_unavailable", "执行节点 Docker 或固定 Linux 镜像不可用，未在宿主运行。")
        return cli

    def reconcile(self) -> None:
        """节点持有排他租约时回收属于本目录的残留容器。查询不完整时拒绝启动，避免重叠运行。"""
        from agent_harness.execution.processes import _child_environment
        cli = self.engine()
        try:
            result = subprocess.run([cli, "--context=default", "ps", "-a", "--filter", "label=io.kazami.owner=" + self.owner,
                                     "--format", "{{.Names}}"], env=_child_environment(), capture_output=True,
                                    stdin=subprocess.DEVNULL, timeout=20)
            names = result.stdout.decode("ascii").splitlines()
            if result.returncode or any(not re.fullmatch(r"kazami-worker-[a-f0-9]{32}", name) for name in names):
                raise ValueError
            for name in names:
                ensure_removed(cli, name)
        except (ValueError, OSError, subprocess.TimeoutExpired):
            raise TaskError("worker_cleanup_unknown", "上次容器归属或回收结果不明，请检查执行节点。") from None

    def command(self, cli, name, argv, cwd, execution, extra_env, stdin, imports, exported: Path) -> list[str]:
        """把 argv、cwd 和 execution 变为 cli 启动参数，name 为一次性容器名，exported 是导出副本。

        extra_env 只取业务运行号，stdin 决定是否开放结构化输入，imports 限于仓库内依赖；越界参数拒绝。
        """
        if not execution or not re.fullmatch(IMAGE_ID, self.image) or not argv:
            raise TaskError("worker_command", "容器执行缺少工作区或命令。")
        validate_python_execution(execution)
        source = execution.workspace
        try:
            if (source.resolve(strict=True) != source
                    or any(ch in str(exported) for ch in ',"\r\n')):
                raise ValueError
            workdir = REPOSITORY + "/" + cwd.resolve(strict=True).relative_to(source).as_posix()
            paths = [REPOSITORY + "/" + p.resolve().relative_to(source).as_posix()
                     for p in [*execution.python_paths, *(imports or [])]]
            if any(":" in path for path in paths):
                raise ValueError
            entry = argv[0]
            if execution.executable and Path(entry) == execution.executable:
                entry = "python"
            elif Path(entry).is_absolute():
                # 宿主预检会把已登记的程序冻结到绝对路径。只接受镜像内已知运行时的同名入口。
                program = Path(entry).stem.lower()
                if program not in {"python", "python3", "node", "java", "go", "cargo", "npm", "pytest", "mvn", "gradle"}:
                    raise ValueError
                entry = program
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._+-]*", entry):
                raise ValueError
            logical = [entry, *(arg.replace(str(source), REPOSITORY).replace("{workspace}", REPOSITORY)
                                for arg in argv[1:])]
        except (OSError, ValueError):
            raise TaskError("worker_command", "执行节点只允许镜像内的程序名和当前工作树目录。") from None
        identity = "65534:65534" if os.name == "nt" or os.getuid() == 0 else f"{os.getuid()}:{os.getgid()}"
        return [cli, "--context=default", "run", "--name", name, "--rm", "--pull=never", "--network=none",
                "--label", "io.kazami.owner=" + self.owner, "--read-only", "--user", identity,
                "--cpus=2", "--memory=2g", "--pids-limit=128", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                "--tmpfs", "/tmp:rw,exec,nosuid,nodev,size=768m,mode=1777",
                "--mount", f"type=bind,src={exported},dst=/input,readonly", "--workdir", "/tmp",
                "--env", "HOME=/tmp", "--env", "PYTHONDONTWRITEBYTECODE=1", "--env", "PYTHONPATH=" + ":".join(paths),
                "--env", "HARNESS_WORKSPACE=" + REPOSITORY, "--env", "HARNESS_RUN_ID=" + (extra_env or {}).get("HARNESS_RUN_ID", ""),
                *(["--interactive"] if stdin is not None else []), "--entrypoint", "/bin/sh", self.image,
                "-c", BOOT, "kazami", workdir, *logical]

    async def run(self, runner, argv, cwd, *, execution, extra_env, imports, stdin, **options) -> dict:
        """使用 runner 的输出、超时和取消协议执行 argv。cwd 与 execution 同属工作树，其他参数见 command。

        options 透传原进程的截止时间和登记回调。仅确认容器已回收后返回，未知状态抛受控错误或附在取消凭据上。
        """
        cli = await asyncio.to_thread(self.engine)
        name = "kazami-worker-" + uuid4().hex
        from agent_harness.projects.issue_checks import _disk, _scratch
        if not execution:
            raise TaskError("worker_command", "容器执行缺少受信工作区。")
        async with _scratch(self.records) as temporary:
            exported = temporary / "source"
            exported.mkdir()
            command = self.command(cli, name, argv, cwd, execution, extra_env, stdin, imports, exported)
            await _disk(self.export, execution.workspace, exported, cwd)
            return await self._execute(runner, cli, name, command, stdin, options)

    async def _execute(self, runner, cli, name, command, stdin, options) -> dict:
        """由 runner 执行 cli 的完整 command，传递 stdin、options，核对 name 容器已回收并返回进程结果。"""
        data = None
        try:
            data = await runner._run(command, Path(cli).parent, stdin_bytes=stdin, **options)
            return data
        except asyncio.CancelledError as error:
            data = getattr(error, "harness_process_result", None)
            raise
        finally:
            from agent_harness.projects.issue_checks import _disk
            try:
                await _disk(ensure_removed, cli, name)
            except TaskError:
                if data is None:
                    raise
                data.update(cleanup_status="unknown", error_code="worker_cleanup_unknown")
            if data is not None:
                data["sandbox_image"] = self.image
                if data.get("exit_code") in {125, 126, 127} and not data.get("cancelled"):
                    data["error_code"] = "worker_command_failed"


# 在每个持有作业租约的异步任务中绑定。子任务自动继承，退出时恢复，不影响同进程其他客户端。
active_sandbox: ContextVar[Sandbox | None] = ContextVar("active_sandbox", default=None)
