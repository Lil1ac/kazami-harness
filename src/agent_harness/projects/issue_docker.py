"""用户逐批确认的 Linux 容器验收。只接受本机镜像 ID，容器看不到活工作树和运行数据库。"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from uuid import UUID

from agent_harness.execution.processes import _child_environment
from agent_harness.schemas import PythonExecution, VerificationResult
from agent_harness.work.tasks import TaskError


IMAGE_ID = r"^sha256:[a-f0-9]{64}$"  # 完整内容 ID；不允许标签、远端名称和选项。


def local_engine(image: str) -> str | None:
    """核验 image 对应本机 Linux 镜像并返回 Docker CLI 绝对路径；不可用返回 None，绝不拉取镜像。"""
    engine = shutil.which("docker")
    if not engine or not re.fullmatch(IMAGE_ID, image):
        return None
    try:
        result = subprocess.run(
            [engine, "--context=default", "image", "inspect", "--format", "{{.Id}} {{.Os}}", image],
            env=_child_environment(), stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return engine if result.returncode == 0 and result.stdout.strip() == (image + " linux").encode() else None


def blocked(reason: str, message: str) -> VerificationResult:
    """为未启动的检查生成受阻证据；reason 是原因码，message 是展示给用户的可行动说明。"""
    return VerificationResult(status="error", reason=reason, stderr=message, elapsed_ms=0)


def map_command(argv: list[str], executable: Path | None, *, workspace: str = "/repo") -> list[str]:
    """将登记 argv 映射为镜像内实际命令。executable 是宿主 Python 入口，未配置时不改写程序名。

    workspace 是宿主固定的容器内仓库位置，默认是本机只读验收目录。映射失败抛 ValueError。
    返回值同时用于容器执行和展示，避免证据误指向宿主解释器。
    """
    entry = argv[0]
    if executable and Path(entry) == executable:
        entry = "python"
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._+-]*", entry):
        raise ValueError("Docker 验收要求使用镜像内的程序名，例如 python 或 node。")
    args = []
    for argument in argv[1:]:
        if "{screenshot}" in argument:
            raise ValueError("容器只读验收不导出截图，请使用单独的无截图检查。")
        raw = argument.partition("=")[2] if argument.startswith("-") and "=" in argument else argument
        if Path(raw).is_absolute() or re.match(r"^(?:[a-zA-Z]:[\\/]|[\\/])", raw):
            raise ValueError("容器不能引用宿主路径，请改用仓库相对路径或 {workspace}。")
        args.append(argument.replace("{workspace}", workspace))
    return [entry, *args]


def container_command(engine: str, image: str, name: str, argv: list[str], execution: PythonExecution,
                      run_id: UUID) -> list[str]:
    """为 run_id 在 execution 副本内执行映射后的 argv，返回不经过 shell 的本地 Docker 参数。

    engine 和 image 来自本机核验，name 由宿主随机生成。挂载参数包含分隔符时抛出 ValueError。
    """
    source = execution.workspace
    if not re.fullmatch(IMAGE_ID, image) or any(c in str(source) for c in ',"\n\r'):
        raise ValueError("请核对镜像 ID 和工作目录，挂载路径不能包含逗号、引号或换行。")
    python_paths = ["/repo/" + path.relative_to(source).as_posix() for path in execution.python_paths]
    return [
        engine, "--context=default", "run", "--name", name, "--rm", "--pull=never", "--network=none", "--read-only",
        "--cpus=2", "--memory=2g", "--pids-limit=128", "--cap-drop=ALL", "--security-opt=no-new-privileges",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m", "--mount", f"type=bind,src={source},dst=/repo,readonly",
        "--workdir", "/repo", "--env", "HOME=/tmp", "--env", "PYTHONDONTWRITEBYTECODE=1",
        "--env", "HARNESS_WORKSPACE=/repo", "--env", "HARNESS_RUN_ID=" + str(run_id),
        *(["--env", "PYTHONPATH=" + ":".join(python_paths)] if python_paths else []),
        "--entrypoint", argv[0], image, *argv[1:],
    ]


def ensure_removed(engine: str, name: str) -> None:
    """确认 engine 中本次 name 容器已删除。客户端被取消时仍强制回收，无法确认则保留队列租约。"""
    try:
        result = subprocess.run([engine, "--context=default", "rm", "-f", "-v", name], stdin=subprocess.DEVNULL,
                                env=_child_environment(), capture_output=True, timeout=20)
        if result.returncode == 0 or b"no such container" in result.stderr.lower():
            return
    except (OSError, subprocess.TimeoutExpired):
        pass
    raise TaskError("issue_cleanup_unknown", f"无法确认容器 {name} 已回收，请核对 Docker 后再继续。")
