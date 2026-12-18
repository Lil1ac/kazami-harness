"""真实仓库评测环境：固定镜像、无网络命令、干净副本评分，绝不挂载Docker socket给Agent。"""

import asyncio
import json
import hashlib
from collections.abc import Callable
from pathlib import Path, PurePosixPath
import posixpath
import tarfile
from agent_harness.evaluation.archive import CandidateArchive
from tempfile import TemporaryDirectory
from uuid import uuid4

from agent_harness.evaluation.public_self_test import (
    MAX_PUBLIC_SELF_TEST_SECONDS, PUBLIC_SELF_TEST_DRIVER, PYTEST_SELF_TEST_ARGV, PYTEST_SELF_TEST_CASES,
    PYTEST_SELF_TEST_NODE, VERSION_PROBE, archive_pytest_candidate, freeze_pytest_self_test_metadata, pytest_self_test_result,
)
from agent_harness.execution.processes import ProcessRunner, native_io_path
from agent_harness.schemas import RunConfig
from agent_harness.runtime.progress import Progress, Remaining
from agent_harness.tools.catalog import ToolInvocation, tool_error
from agent_harness.tools.registry import ToolExecutor, _CLEANUP_RANK
from agent_harness.tools.command import RunCommandArguments
from agent_harness.execution.workspace import Workspace, WorkspaceError


class RepositoryCleanupError(RuntimeError):
    """标记宿主或容器没有确认进程回收，禁止继续该试次。"""


class RepositoryEnvironmentError(RuntimeError):
    """宿主未能启动仓库命令，无法将这一轮归因给解题策略。"""


class RepositoryEnvironment:
    """一题的宿主环境管理器；模型只接触源码和命令容器，不接触记录、答案和评分器。"""

    def __init__(self, record: dict, directory: Path, config: RunConfig, python: Path, *, public_self_test: bool = False):
        """固定 record 任务、directory 证据目录、config 进程限额与独立评分 python；不运行命令。

        public_self_test 默认 False，显式启用时仅接纳已批准的两个 pytest 实例，否则抛 ValueError。
        """
        if public_self_test and (record.get("instance_id") not in PYTEST_SELF_TEST_CASES or record.get("repo") != "pytest-dev/pytest"):
            raise ValueError("公开自测仅支持两道冻结的 pytest 评测题")
        self.record = record  # 官方完整任务，仅宿主持有，含参考及测试补丁。
        self.directory = directory.resolve()  # 此题专属证据，永不挂载到Agent命令容器。
        self.config = config  # 两组共享的工具及进程配置。
        self.python = python.resolve()  # 安装swebench 4.1.0的解释器。
        self.image = ""  # prepare后为不可变sha256镜像ID，不用浮动标签执行。
        self.archive = self.directory / "source.tar"  # 仅基线commit文件，无完整Git历史。
        self.baseline = ""  # 评分镜像在本地生成并固定的可比较 Git 提交。
        self.spec = {}  # 上游官方评分脚本和版本，prepare后填充。
        self.baselines = {}  # 工作区绝对路径到初始Git提交，保存在宿主，Agent提交不会重置比较基准。
        self.sessions: dict[Path, str] = {}  # 每个活动工作树独占的容器名，清理确认后移除。
        self.generated: set[str] = set()  # 来自固定镜像的未跟踪运行依赖，不作为候选新文件导出。
        self.public_self_test = public_self_test  # 两种策略冻结相同环境的显式试验开关。
        self.public_self_test_metadata: dict | None = None  # 固定镜像材质的版本、公开基线用例和驱动指纹。
        self.public_version_file = self.directory / "pytest-version.py"  # 只挂到自测临时容器，不进入候选工作树。
        self._baseline_source_sha256: str | None = None  # 保存已验真原始基线，用于核对自测只读挂载。

    def full_stdout(self, result: dict) -> str:
        """读取result关联的完整有界stdout原件；没有产物引用返回空字符串，不用预览冒充完整输出。"""
        reference = result.get("stdout_ref")
        raw = self.directory / "processes" / Path(reference).relative_to("artifacts") if reference else None
        return native_io_path(raw).read_text(encoding="utf-8", errors="replace") if raw else ""

    def output_tail(self, result: dict) -> dict[str, str]:
        """从 result 的有界日志各取末尾 2048 字节；没有原件时返回已有预览的末尾。"""
        tails = {}
        for stream in ("stdout", "stderr"):
            reference = result.get(stream + "_ref")
            if reference:
                file = self.directory / "processes" / Path(reference).relative_to("artifacts")
                with native_io_path(file).open("rb") as reader:
                    length = reader.seek(0, 2)
                    reader.seek(max(0, length - 2048))
                    tails[stream] = reader.read(2048).decode("utf-8", errors="replace")
            else:
                tails[stream] = result.get(stream, "")[-2048:]
        return tails

    async def host(self, argv: list[str], seconds: float = 600, *, deadline: float | None = None, before_spawn: Callable[[], None] | None = None) -> dict:
        """在证据目录执行可信 argv，返回真实回执；seconds 为超时秒数，argv 不经 Shell 解释。

        deadline 为含等待进程槽位的绝对单调截止时间，None 不额外限制；before_spawn 非空时在取得槽位后调用。
        """
        self.directory.mkdir(parents=True, exist_ok=True)
        limits = self.config.limits.model_copy(update={"command_timeout_seconds": seconds})
        return await ProcessRunner(limits, self.directory / "processes").run(
            argv, self.directory, timeout_seconds=seconds, deadline=deadline, before_spawn=before_spawn,
        )

    async def checked(self, argv: list[str], seconds: float = 600) -> str:
        """执行可信argv并返回stdout；超时、非零或未确认清理抛受控环境错误。"""
        result = await self.host(argv, seconds)
        if result.get("exit_code") != 0 or result.get("timed_out") or result.get("cleanup_status") not in {"complete", "not_needed"}:
            raise ValueError("仓库环境命令失败；详见该题processes原始日志")
        return result.get("stdout", "")

    async def container(self, command: list[str], mounts: list[str], seconds: float = 600, *, deadline: float | None = None) -> dict:
        """以固定镜像运行 command 并返回进程回执；mounts 仅由宿主构造。

        seconds 是执行限时，deadline 非空时还限制进程槽位等待；已接纳的容器最终必须完成清理。
        """
        name = "ah-eval-" + uuid4().hex
        admitted = deadline is None  # 未启用额外截止时间时沿用既有清理契约。

        def mark_admitted() -> None:
            """在真实进程创建前标记容器需清理；返回 None。"""
            nonlocal admitted
            admitted = True

        argv = ["docker", "run", "--name", name, "--pull=never", "--network=none", "--cpus=2", "--memory=4g",
                "--pids-limit=256", "--cap-drop=ALL", "--security-opt=no-new-privileges", *mounts,
                "--entrypoint", "/bin/bash", self.image, *command]
        try:
            if deadline is None:
                result = await self.host(argv, seconds)
            else:
                result = await self.host(argv, seconds, deadline=deadline, before_spawn=mark_admitted)
            result["container_name"] = name  # 对应本次唯一容器，便于独立验证超时后的删除结果。
            return result
        finally:
            if admitted:
                # docker 客户端退出不表示容器内进程终止，必须单独核验删除。
                removed = await asyncio.shield(self.host(["docker", "rm", "-f", name], 30))
                if removed.get("exit_code") != 0:
                    raise RepositoryCleanupError("容器清理未确认，禁止继续试次")

    async def prepare(self, expected: dict | None = None, *, local_images_only: bool = False) -> dict:
        """按可选预检指纹 expected 导出基线并返回环境指纹，local_images_only 禁止缺图时自动拉取。"""
        self.directory.mkdir(parents=True, exist_ok=True)
        record_path = self.directory / "record.json"
        record_path.write_text(json.dumps(self.record, ensure_ascii=False), encoding="utf-8")
        worker = Path(__file__).with_name("swe_worker.py")
        # 隔离脚本目录与 PYTHONPATH，避免本地 datasets.py 遮蔽评分器依赖的 datasets 包。
        await self.checked([str(self.python), "-I", "-X", "utf8", str(worker), str(record_path), str(self.directory / "spec.json")])
        self.spec = json.loads((self.directory / "spec.json").read_text(encoding="utf-8"))
        if expected is None:
            # 本地已有官方镜像时直接冻结实际ID；只有缓存缺失才访问镜像仓库。
            try:
                self.image = (await self.checked(["docker", "image", "inspect", "--format", "{{.Id}}", self.spec["image"]])).strip()
            except ValueError:
                if local_images_only:
                    raise ValueError("缺少研究所需的本地官方镜像") from None
                if self.public_self_test:
                    raise ValueError("两题离线自测需要本机已缓存的固定官方镜像") from None
                await self.checked(["docker", "pull", self.spec["image"]], 1200)
                self.image = (await self.checked(["docker", "image", "inspect", "--format", "{{.Id}}", self.spec["image"]])).strip()
        else:
            try:
                self.image = (await self.checked(["docker", "image", "inspect", "--format", "{{.Id}}", expected["image_id"]])).strip()
            except ValueError:
                if local_images_only:
                    raise ValueError("本地预检镜像已失效，请重新准备") from None
                # 本轮允许回收已登记的镜像；重新拉取后必须匹配预检时的不可变ID。
                await self.checked(["docker", "pull", expected["image"]], 1200)
                self.image = (await self.checked(["docker", "image", "inspect", "--format", "{{.Id}}", expected["image"]])).strip()
                if self.image != expected["image_id"]:
                    raise ValueError("重新取得的镜像与冻结预检ID不同")
        if not self.image.startswith("sha256:"):
            raise ValueError("无法固定镜像ID")
        # 在容器本地目录生成完整 Git 基线。Windows 绑定挂载只交换归档，避免几万次 Git 小文件写入。
        export = """set -eu
cd /testbed
git reset --hard "$1" >/dev/null
git archive --format=tar --output=/export/source.tar "$1"
test "$(git rev-parse HEAD)" = "$1"
git ls-files --others -z > /export/image-files.z
tar --null --no-recursion -cf /export/image-files.tar -T /export/image-files.z
mkdir -p /tmp/harness-baseline
tar -xf /export/source.tar -C /tmp/harness-baseline
cd /tmp/harness-baseline
python - <<'PY'
from pathlib import Path
for entry in Path('.').rglob('*'):
    if entry.is_symlink():
        data = entry.read_bytes()
        entry.unlink()
        entry.write_bytes(data)
PY
git init -qb master
git config core.autocrlf false
git config core.filemode false
git add -f .
GIT_AUTHOR_DATE=2000-01-01T00:00:00Z GIT_COMMITTER_DATE=2000-01-01T00:00:00Z \
    git -c user.name='Harness Eval' -c user.email=eval@localhost commit -qm 'fixed baseline'
git rev-parse HEAD >/export/baseline.txt
git repack -adq
# repack 可能把分支移到 packed-refs，显式保留这一份固定分支引用。
cp /export/baseline.txt .git/refs/heads/master
# 仅归档试次需要的对象、索引和引用，排除 reflog、样例钩子与动态目录元数据。
tar -C .git -cf /tmp/harness-git.tar HEAD config index refs objects
cp /tmp/harness-git.tar /export/baseline.git.tar
"""
        outcome = await self.container(["-c", export, "export", self.record["base_commit"]],
            ["--mount", f"type=bind,source={self.directory},target=/export"])
        if outcome.get("exit_code") != 0:
            raise ValueError("镜像无法导出声明的基线commit")
        baseline = (self.directory / "baseline.txt").read_text(encoding="ascii").strip()
        if len(baseline) != 40 or any(char not in "0123456789abcdef" for char in baseline):
            raise ValueError("镜像无法生成固定差异基准")
        self.baseline = baseline
        self.generated = set((self.directory / "image-files.z").read_bytes().decode("utf-8").split("\0")) - {""}
        evidence = {"kind": "docker", "repository": self.record["repo"], "base_commit": self.record["base_commit"],
                "image": self.spec["image"], "image_id": self.image, "grader": "swebench==4.1.0",
                "grader_timeout_seconds": 600, "network": "none", "cpus": 2, "memory_bytes": 4294967296,
                "grader_sha256": hashlib.sha256(self.spec["script"].encode("utf-8")).hexdigest(),
                "source_sha256": hashlib.sha256(self.archive.read_bytes()).hexdigest(), "git_baseline": baseline,
                "worktree_mode": "prepared_image_session", "generated_files": len(self.generated)}
        self._baseline_source_sha256 = evidence["source_sha256"]
        if self.public_self_test:
            version_probe = await self.container(["-c", VERSION_PROBE, "pytest-version", self.record["base_commit"]], [],
                                                 MAX_PUBLIC_SELF_TEST_SECONDS)
            if (version_probe.get("exit_code") != 0 or version_probe.get("timed_out")
                    or version_probe.get("output_limit_exceeded")):
                raise ValueError("无法从固定官方镜像核验 pytest 版本；详见离线探测原始输出")
            self.public_self_test_metadata = freeze_pytest_self_test_metadata(
                self.full_stdout(version_probe), self.archive, self.public_version_file,
            )
            evidence["public_self_test"] = self.public_self_test_metadata
        if expected is not None and evidence != expected:
            raise ValueError("固定镜像、源码或评分规格与零模型预检不一致")
        return evidence

    async def workspace(self, path: Path) -> None:
        """将基线解包至新path；内部普通文件链接物化为相同字节，拒绝目录链接/越界，返回None。"""
        path.mkdir(parents=True, exist_ok=False)
        with tarfile.open(self.archive) as archive:
            aliases = {}  # Windows不要求创建符号链接权限；只物化归档内直接指向普通文件的别名。
            for member in archive.getmembers():
                if not (path / member.name).resolve().is_relative_to(path.resolve()):
                    raise ValueError("仓库归档含链接、特殊文件或越界路径")
                if member.issym():
                    target = posixpath.normpath(str(PurePosixPath(member.name).parent / member.linkname))
                    if target.startswith(("../", "/")) or not archive.getmember(target).isfile():
                        raise ValueError("归档链接必须直接指向内部普通文件")
                    aliases[member.name] = archive.extractfile(target).read()
                elif not (member.isfile() or member.isdir()):
                    raise ValueError("仓库归档含不支持的特殊文件")
            archive.extractall(path, members=[member for member in archive.getmembers() if not member.issym()], filter="data")
            for name, content in aliases.items():
                (path / name).write_bytes(content)
        with tarfile.open(self.directory / "baseline.git.tar") as archive:
            if any(PurePosixPath(member.name).parts[:1] not in {("HEAD",), ("config",), ("index",), ("refs",), ("objects",)}
                   or not (member.isfile() or member.isdir())
                   for member in archive.getmembers()):
                raise ValueError("基线索引归档只能含 .git 内的普通文件和目录")
            archive.extractall(path / ".git", filter="data")
        self.baselines[str(path.resolve())] = self.baseline

    async def start_session(self, path: Path) -> None:
        """启动 path 独占的试次容器，保留镜像构建产物及跨命令临时文件；启动失败时回收。"""
        path = path.resolve(strict=True)
        name = "ah-trial-" + uuid4().hex
        if path in self.sessions:
            raise ValueError("工作树已有活动容器")
        self.sessions[path] = name
        try:
            mounts = ["--mount", f"type=bind,source={path},target=/testbed",
                      "--mount", f"type=bind,source={self.directory / 'image-files.tar'},target=/image-files.tar,readonly"]
            await self.checked(["docker", "run", "-d", "--name", name, "--pull=never", "--network=none",
                "--cpus=2", "--memory=4g", "--pids-limit=256", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                "--env", "PYTHONIOENCODING=utf-8", *mounts, "--entrypoint", "/bin/sleep", self.image, "infinity"])
            await self.checked(["docker", "exec", "-w", "/testbed", name, "tar", "--no-same-owner",
                                "--no-same-permissions", "-xf", "/image-files.tar"])
        except BaseException:
            await asyncio.shield(self.close_session(path))
            raise

    async def close_session(self, path: Path) -> None:
        """销毁 path 的专属容器；重复调用无副作用，删除未确认时抛异常并保留名称。"""
        key = path.resolve()
        name = self.sessions.get(key)
        if name is not None:
            result = await self.host(["docker", "rm", "-f", name], 30)
            if result.get("exit_code") != 0 and "No such container" not in result.get("stderr", ""):
                raise RepositoryCleanupError("试次容器清理未确认：" + name)
            self.sessions.pop(key)

    async def command(self, path: Path, argv: list[str], seconds: float, *, deadline: float | None = None,
                      env: dict | None = None) -> dict:
        """在 path 的活动容器运行 Bash argv，返回原始进程回执。seconds 和可选绝对 deadline 共同限时。"""
        flags = [part for key, value in (env or {}).items() for part in ("-e", f"{key}={value}")]
        try:
            if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError
            name = self.sessions[path.resolve()]
            result = await self.host(["docker", "exec", *flags, "-w", "/testbed", name,
                                      "/bin/bash", *argv], seconds, deadline=deadline)
            if result.get("cleanup_status") in {"unknown", "incomplete"}:
                raise RepositoryCleanupError("仓库命令宿主进程清理未确认")
            if result.get("error_code") == "command_spawn_failed":
                raise RepositoryEnvironmentError("宿主未能启动 Docker 命令")
            if result.get("timed_out") or result.get("output_limit_exceeded"):
                if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError
                # 停止整只容器以回收子进程。重新启动同一只容器能保留可写层中的临时用例和挂载的工作树。
                async with asyncio.timeout_at(deadline):
                    for action in (["stop", "--timeout", "0"], ["start"]):
                        ack = await self.host(["docker", *action, name], 30, deadline=deadline)
                        output = self.full_stdout(ack) if ack.get("stdout_ref") else ack.get("stdout", "")
                        if (ack.get("exit_code") != 0 or ack.get("timed_out") or ack.get("cleanup_status")
                                not in {"complete", "not_needed"} or name not in output.splitlines()):
                            raise RepositoryCleanupError("试次容器恢复未确认：" + name)
                result.update(exit_code=124 if result.get("timed_out") else 1, recovered=True, output_tail=self.output_tail(result),
                              remaining_seconds=None if deadline is None else max(0, deadline - asyncio.get_running_loop().time()))
        except (asyncio.CancelledError, TimeoutError, RepositoryCleanupError):
            await asyncio.shield(self.close_session(path))
            raise
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            await self.close_session(path)
            raise TimeoutError
        return result

    async def verify_workspace(self, path: Path) -> None:
        """实测 path 已解包的基线能在实际容器挂载中读取，比较提交身份与空差异；失败抛 ValueError。"""
        result = await self.command(path, ["-c", 'git rev-parse HEAD && git --no-pager diff --cached --exit-code HEAD'], 60)
        if result.get("exit_code") != 0 or self.full_stdout(result).strip() != self.baselines[str(path.resolve())]:
            raise ValueError("工作区基线身份与固定 Git 索引不一致")
        imports = {"django/django": "import django as target",
                   "astropy/astropy": "from astropy.io import fits as target",
                   "matplotlib/matplotlib": "from matplotlib import pyplot as target; target.close(target.figure())"}
        probe = imports.get(self.record["repo"])
        if probe:
            script = probe + "; from pathlib import Path; assert Path('/testbed') in Path(target.__file__).resolve().parents; print(target.__file__)"
            result = await self.command(path, ["-c", 'source /opt/miniconda3/bin/activate testbed && MPLBACKEND=Agg exec python -c "$1"',
                                               "import", script], 60)
            if result.get("exit_code") != 0:
                raise ValueError("工作区入口导入失败：" + (result.get("stderr") or result.get("stdout", ""))[-1500:])

    async def verify_public_self_test(self, workspace: Path) -> dict:
        """真实离线预检 workspace 的公开 pytest 自测，返回事实及环境原始日志位置。"""
        fact, process = await self._run_public_self_test(workspace, MAX_PUBLIC_SELF_TEST_SECONDS)
        return {**fact, "source": "preflight",
                "stdout_ref": process.get("stdout_ref"), "stderr_ref": process.get("stderr_ref")}

    async def _run_public_self_test(self, workspace: Path, timeout_seconds: float) -> tuple[dict, dict]:
        """以固定版本和公开基线测试验证 workspace 的源码快照，返回事实与原始进程回执。

        timeout_seconds 是含准备、等待槽位的总执行秒数；超时、字段错误与环境异常分别返回。
        Docker 清理失败抛 RuntimeError；取消原样传播，由持有 Run 的适配器登记。
        """
        started = asyncio.get_running_loop().time()
        fact = {"selector": PYTEST_SELF_TEST_NODE, "candidate_sha256": None, "tests_run": 0,
                "tests_collected": 0, "tests_skipped": 0, "exit_code": None}
        metadata = self.public_self_test_metadata
        if not self.public_self_test or not metadata:
            return {**fact, "status": "error", "reason": "self_test_environment", "elapsed_ms": 0}, {}

        def elapsed() -> int:
            """返回从自测准备开始经过的整数毫秒；不修改任何计时状态。"""
            return round((asyncio.get_running_loop().time() - started) * 1000)

        try:
            with self.archive.open("rb") as stream:
                actual_source = hashlib.file_digest(stream, "sha256").hexdigest()
            with self.public_version_file.open("rb") as stream:
                actual_version = hashlib.file_digest(stream, "sha256").hexdigest()
            if actual_source != self._baseline_source_sha256 or actual_version != metadata["version_sha256"]:
                raise ValueError("冻结的公开自测材料改变")
        except (OSError, ValueError):
            return {**fact, "status": "error", "reason": "self_test_environment", "elapsed_ms": elapsed()}, {}

        deadline = started + min(timeout_seconds, MAX_PUBLIC_SELF_TEST_SECONDS)
        with TemporaryDirectory(dir=self.directory, prefix="test-") as directory:
            snapshot = Path(directory) / "c.tar"
            try:
                fact["candidate_sha256"] = archive_pytest_candidate(workspace, snapshot)
            except (OSError, ValueError, tarfile.TarError):
                return {**fact, "status": "error", "reason": "candidate_archive_invalid", "elapsed_ms": elapsed()}, {}
            seconds = deadline - asyncio.get_running_loop().time()
            try:
                if seconds <= 0:
                    raise TimeoutError
                process = await self.container(
                    ["-c", PUBLIC_SELF_TEST_DRIVER, "public-self-test", metadata["selector"],
                     metadata["version"], metadata["version_sha256"]],
                    ["--mount", f"type=bind,source={snapshot},target=/candidate.tar,readonly",
                     "--mount", f"type=bind,source={self.archive},target=/baseline-source.tar,readonly",
                     "--mount", f"type=bind,source={self.public_version_file},target=/pytest-version.py,readonly"],
                    seconds, deadline=deadline,
                )
            except TimeoutError:
                return {**fact, "status": "timed_out", "reason": "self_test_timeout", "elapsed_ms": elapsed()}, {}
        result = pytest_self_test_result(process, self.full_stdout(process))
        return {**fact, **result, "elapsed_ms": elapsed()}, process

    async def patch(self, path: Path, output: Path, selected: tuple[str, ...] = (), *,
                    names_only: bool = False, deadline: float | None = None) -> str:
        """将试次目录 path 相对固定基线的改动写入 output，返回完整补丁正文。

        selected 为空时包含全部候选。names_only 为真时仅返回和保存 NUL 分隔的差异路径。
        deadline 可限制容器执行与排队的单调时钟截止时间，None 表示常规送评限时。
        文件与 Git 基线经独立的只读归档导入容器。若归档、命令或输出不完整则抛错。
        """
        baseline = self.baselines[str(path.resolve())]

        def include_entry(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
            """保留可由 Git 比较的归档成员 member；遇到任意层级 Git 管理入口返回 None 并跳过子树。"""
            parts = PurePosixPath(member.name).parts
            if PurePosixPath(member.name).as_posix() in self.generated:
                return None
            if parts and parts[-1].casefold() == ".git":
                return None
            if member.isdir() and path.joinpath(*parts).is_junction():
                raise ValueError("无法归档工作区内的目录联接")
            if not (member.isfile() or member.isdir() or member.issym() or member.islnk()):
                raise ValueError("工作区补丁包含不支持的特殊文件")
            return member

        # Windows 仅传输归档，避免容器通过绑定目录反复扫描数千个小文件。
        # 只解包可信 Git 基线，Agent 创建的提交、配置与钩子不会参与补丁计算。
        command = """set -eu
cd "$(mktemp -d)"
tar -xf /candidate.tar --no-same-owner
mkdir .git
tar -xf /baseline.git.tar -C .git --no-same-owner
git add -N .
format=$1
base=$2
shift 2
if [ "$format" = names ]; then set -- --name-only -z "$base" -- "$@"; else set -- --binary "$base" -- "$@"; fi
git --literal-pathspecs --no-pager diff --no-ext-diff --no-textconv "$@"
"""
        with TemporaryDirectory(dir=self.directory, prefix="patch-") as temp:
            candidate = Path(temp) / "candidate.tar"
            with CandidateArchive.open(candidate, "w", dereference=False) as archive:
                archive.add(path, arcname=".", filter=include_entry)
            result = await self.container(["-c", command, "patch", "names" if names_only else "patch", baseline, *selected], [
                "--mount", f"type=bind,source={candidate},target=/candidate.tar,readonly",
                "--mount", f"type=bind,source={self.directory / 'baseline.git.tar'},target=/baseline.git.tar,readonly",
            ], **({"deadline": deadline} if deadline is not None else {}))
        if result.get("exit_code") != 0 or result.get("timed_out") or result.get("output_limit_exceeded"):
            raise ValueError("无法完整采集补丁")
        patch = self.full_stdout(result)
        output.write_text(patch, encoding="utf-8", newline="\n")
        return patch

    async def grade(self, patch: str, evidence: Path) -> dict:
        """在全新官方镜像应用patch与固定测试补丁；返回官方FAIL_TO_PASS/PASS_TO_PASS判断和日志路径。"""
        evidence.mkdir(parents=True, exist_ok=False)
        for name, content in {"candidate.patch": patch, "eval.sh": self.spec["script"]}.items():
            (evidence / name).write_text(content, encoding="utf-8", newline="\n")
        command = 'exec 2>&1; cd /testbed && git reset --hard "$1" && if [ -s /evidence/candidate.patch ]; then git apply /evidence/candidate.patch || exit 97; fi; bash /evidence/eval.sh'
        result = await self.container(["-c", command, "grade", self.record["base_commit"]],
            ["--mount", f"type=bind,source={evidence},target=/evidence,readonly"], 600)
        # 完整进程输出用于官方解析，不使用被截断的页面摘要。
        stdout = self.full_stdout(result)
        stderr = result.get("stderr", "")
        log = evidence / "test_output.txt"
        log.write_text(stdout + "\n" + stderr, encoding="utf-8", newline="\n")
        if result.get("exit_code") == 97:
            return {"status": "failed", "reason": "patch_apply_failed", "stdout": stdout[-8000:], "stderr": stderr[-2000:]}
        if result.get("timed_out") or result.get("output_limit_exceeded") or result.get("exit_code") not in {0, 1}:
            # 保留宿主回执里的具体退出原因，便于区分评分超时、输出超限和其他进程故障。
            return {"status": "error", "reason": "grading_process_failed", "stderr": stderr[-4000:],
                    "timed_out": bool(result.get("timed_out")),
                    "output_limit_exceeded": bool(result.get("output_limit_exceeded")),
                    "exit_code": result.get("exit_code")}
        output = evidence / "official.json"
        # -I 忽略 PYTHONUTF8，Windows 下必须显式指定日志编码，避免上游按 GBK 读取。
        await self.checked([str(self.python), "-I", "-X", "utf8", str(Path(__file__).with_name("swe_worker.py")),
            str(self.directory / "record.json"), str(output), str(log)])
        official = json.loads(output.read_text(encoding="utf-8"))
        status = "passed" if official["resolved"] else "failed" if official.get("tests_status") else "error"
        return {"status": status, "reason": None if status != "error" else "tests_not_parsed", "official": official,
                "stdout": stdout[-8000:], "stderr": stderr[-2000:], "exit_code": result.get("exit_code")}


class RepositoryExecutor:
    """评测专用工具适配；文件沿用既有边界，项目命令只进入挂载本试次源码的无网络容器。"""

    def __init__(self, environment: RepositoryEnvironment, workspace: Path, runs_root: Path, config: RunConfig):
        """绑定environment与唯一workspace；config仅允许本轮固定工具，不注入子Agent和后台命令。"""
        self.environment = environment  # 不可变镜像及宿主生命周期。
        self.inner = ToolExecutor(workspace, runs_root, config)  # 复用文件校验与历史证据读取。
        self.workspace = workspace  # 仅此目录进入命令容器。
        self.cleanup_status = "not_needed"  # 不确定容器清理会升级为unknown。
        self.artifact_refs = []  # 补丁由宿主单独采集，文件产物沿用Runner。
        self.permissions = None  # Runner绑定后用于逐次核验。
        self.run_deadline: float | None = None  # 运行总截止时间；在两次工具批次之间核对交付时仍有效。
        self.run_dir = None  # Runner绑定后存放可通过现有API回看的原始命令输出。
        self._emit_public_self_test: Callable[[str, dict], None] | None = None  # RunContext 的持久化事件入口。
        self._last_public_self_test: dict | None = None  # 最近自测回执，检查候选指纹前不作为收尾依据。
        self.delivery = None  # 仓库修复运行时由引擎指定证据目录，普通工具夹具不要求交付。
        self.batch_count = 0  # 已结算工具的批次数，仅用于定位本次工作树采样。

    async def progress_feedback(self, progress: Progress, budget: Remaining) -> str | None:
        """将公开入口、候选及工作树事实写入 progress，按 budget 选择采样时机，返回当前建议。

        采样错误保留 unknown，不根据空结果断言没有修改。已验证时重新读取选中补丁，
        只有与交付回执同一指纹且没有已知风险时，才允许进入只读答复。
        """
        if self.delivery is None:
            return None
        self.batch_count += 1
        fact = self.delivery.fact
        progress.entry = fact.get("status", "unverified")
        progress.verified_sha = None
        baseline = fact.get("baseline") or {}
        if baseline.get("status") == "failed":
            progress.evidence("baseline", baseline.get("script_sha256"))
        comparison = fact.get("comparison") or {}
        if comparison:
            progress.evidence("comparison", [fact.get("patch_sha256"), comparison.get("status")])
        risk = comparison.get("status") in {"regression", "inconclusive"}
        if fact.get("patch_sha256"):
            progress.evidence("candidate", [fact["patch_sha256"], progress.entry])
        if progress.entry == "verified" and self.delivery.selected:
            patch = await self.environment.patch(self.workspace, self.delivery.folder / "selected.patch",
                                                 self.delivery.selected, deadline=self.run_deadline)
            progress.entry = self.delivery.final(patch)["status"]
            if progress.entry == "verified" and not (risk or fact.get("coverage_review") or fact.get("next_action")):
                progress.verified_sha = fact["patch_sha256"]
                progress.candidate = "source"
                return "已选文件与原入口复验通过的补丁一致。仅说明修改、已做的验证和限制，勿声称外部评分已通过。"
        if progress.should_scan(budget) and budget.seconds > 15:
            self.delivery.folder.mkdir(parents=True, exist_ok=True)
            progress.scanned_at, progress.dirty = progress.calls, False
            try:
                scan = await self.environment.patch(self.workspace, self.delivery.folder / f"progress-{self.batch_count}.paths",
                                                    names_only=True, deadline=self.run_deadline)
            except (OSError, ValueError):
                progress.candidate = "unknown"
                self.delivery.progress.append({"batch": self.batch_count, "tools": progress.calls, "state": "unavailable"})
            else:
                names = sorted(set(scan.split("\0")) - {""})
                sources = [name for name in names if name not in self.delivery.repro_paths and name != "harness-repro.py"
                           and not {"test", "tests", "testing", "build", "dist", "__pycache__"}.intersection(PurePosixPath(name).parts)
                           and not PurePosixPath(name).name.lower().startswith(("test_", "repro", ".tmp", "tmp_repro"))
                           and PurePosixPath(name).suffix.lower() not in {".log", ".pyc", ".o", ".so"}]
                progress.candidate = "source" if sources else "auxiliary" if names else "empty"
                if sources:
                    progress.evidence("sources", sources)
                self.delivery.progress.append({"batch": self.batch_count, "tools": progress.calls,
                                               "state": progress.candidate, "paths": names[:12], "path_count": len(names)})
        if progress.candidate == "source":
            progress.phase = "verify"
        elif baseline.get("status") == "failed":
            progress.phase = "edit"
        elif baseline or progress.candidate == "auxiliary":
            progress.phase = "reproduce"
        else:
            progress.phase = "explore"
        if risk:
            return comparison.get("next_action") or "公开对照结果仍有风险，请检查回归或对照失败原因。"
        if fact.get("next_action") or fact.get("coverage_review"):
            return fact.get("next_action") or fact["coverage_review"]
        if progress.phase == "verify":
            return ("已有候选。若已有公开测试失败，先用 harness-compare 指定源码对照基线，排查原有失败；"
                    "再用 harness-deliver 选择源码并复验。")
        if progress.phase == "edit":
            return "基线已经复现，先完成可验证的最小修复，再用 harness-deliver 选择文件复验。"
        return "用仓库相对路径 harness-repro.py 和 harness-reproduce 登记最小复现，明确实际值与期望值。"

    async def delivery_feedback(self, *, expected_sha: str | None = None) -> str | None:
        """复核选中文件的补丁；expected_sha 非空代表只读收尾，只检查身份，不自动重跑或替换证据。

        返回 None 表示验证无阻塞或未启用，字符串说明未完成的下一步；普通候选变化时允许重新核验。
        """
        if self.delivery is None:
            return None
        if self.delivery.fact.get("next_action"):
            return self.delivery.fact["next_action"]
        if self.delivery.selected:
            patch = await self.environment.patch(self.workspace, self.delivery.folder / "selected.patch", self.delivery.selected,
                                                 deadline=self.run_deadline)
            checked = self.delivery.final(patch)
            if expected_sha is not None and checked.get("submitted_sha256") != expected_sha:
                return "交付期间补丁已变化，原入口复验失效。"
            if checked["status"] == "candidate_changed" and expected_sha is None:
                async with asyncio.timeout_at(self.run_deadline):
                    try:
                        checked = await self.delivery.candidate(list(self.delivery.selected), self.inner.config.limits.command_timeout_seconds)
                    except ValueError as error:
                        return str(error)
            if checked["status"] == "verified":
                comparison = checked.get("comparison") or {}
                if comparison.get("status") in {"regression", "inconclusive"}:
                    return comparison.get("next_action") or "公开测试对照未排除回归。"
                return checked.get("coverage_review")
        if self.delivery.fact.get("baseline", {}).get("status") == "failed":
            return "基线已复现。用 harness-deliver 选择改动文件并复验；若已复验仍失败，请检查返回的实际值。"
        return "仓库入口尚未验证。请按用户操作登记复现用例，必要时说明阻塞原因。"

    @property
    def public_self_test_available(self) -> bool:
        """返回当前执行器是否启用且完成冻结公开自测；仅读取固定环境。"""
        return bool(getattr(self.environment, "public_self_test_metadata", None))

    def bind_public_self_test_events(self, emit: Callable[[str, dict], None], *, deadline: float | None = None) -> None:
        """绑定 emit 及本 Run 的单调时钟绝对 deadline；None 表示独立调用无额外期限。"""
        self.run_deadline = deadline
        self._emit_public_self_test = emit

    def public_self_test_facts(self, *, emit_invalidation: bool = True) -> dict | None:
        """返回仍绑定于当前候选的最近自测证据；失效时返回 None。

        emit_invalidation 默认 True，在活跃 Run 记录失效并清除缓存；False 仅重新校验，
        供已关闭的 Run 读取报告，不修改状态或事件。
        """
        fact = self._last_public_self_test
        if not fact or not fact["candidate_sha256"]:
            return None
        try:
            with TemporaryDirectory(dir=self.environment.directory, prefix="match-") as directory:
                current = archive_pytest_candidate(self.workspace, Path(directory) / "c.tar")
            if current == fact["candidate_sha256"]:
                return dict(fact)
        except (OSError, ValueError, tarfile.TarError):
            pass  # 无法复核完整候选时同样不能将旧测试认作当前证据。
        if not emit_invalidation:
            return None
        self._last_public_self_test = None
        if self._emit_public_self_test:
            self._emit_public_self_test("public_self_test_invalidated", {
                "self_test_id": fact["self_test_id"], "candidate_sha256": fact["candidate_sha256"],
                "selector": fact["selector"], "source": fact["source"], "reason": "candidate_changed",
            })
        return None

    def _save_command_output(self, result: dict) -> list[dict]:
        """把 result 关联的原始双流拷入 Run，返回本次引用；无 Run 存储时返回空表。"""
        captures = []
        for stream in ("stdout", "stderr"):
            reference = result.get(stream + "_ref")
            if reference and self.run_dir is not None:
                source = self.environment.directory / "processes" / Path(reference).relative_to("artifacts")
                target = self.run_dir / reference
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(source.read_bytes())
                captured = {"location": "run", "path": reference, "kind": stream}
                captures.append(captured)
                self.artifact_refs.append(captured)
        return captures

    async def run_public_self_test(self, *, source: str = "handoff", timeout_seconds: float = MAX_PUBLIC_SELF_TEST_SECONDS, call: ToolInvocation | None = None) -> dict:
        """对当前候选执行冻结公开用例并返回扁平回执，原始日志随 Run 保存。

        source 是发起方，handoff 由宿主在工具额度接纳后调用，model 已走模型工具批次。
        timeout_seconds 是执行秒数且最多三十秒，call 仅在模型调用时指定，固定追溯编号和截止时间。
        """
        started = asyncio.get_running_loop().time()
        base = {"self_test_id": uuid4().hex, "selector": PYTEST_SELF_TEST_NODE, "source": source,
                "candidate_sha256": None, "exit_code": None, "tests_run": 0, "artifact_refs": []}
        if call is not None:
            base["call_id"] = call.call_id
        if (not self.public_self_test_available or self.permissions is None
                or "run_command" not in self.inner.config.tools or self.permissions.decision("run_command") != "allow"):
            return {**base, "status": "not_run", "reason": "permission_denied", "elapsed_ms": 0}
        seconds = min(timeout_seconds, self.inner.config.limits.command_timeout_seconds, MAX_PUBLIC_SELF_TEST_SECONDS)
        deadline = call.deadline if call is not None else self.run_deadline
        if deadline is not None:
            seconds = min(seconds, deadline - started)
        if seconds <= 0:
            return {**base, "status": "not_run", "reason": "self_test_timeout", "elapsed_ms": 0}
        if self._emit_public_self_test:
            self._emit_public_self_test("public_self_test_started", {**base, "timeout_seconds": seconds})
        try:
            details, process = await self.environment._run_public_self_test(self.workspace, seconds)
            if process:
                cleanup = process.get("cleanup_status", "complete")
                self.cleanup_status = max(self.cleanup_status, "complete", cleanup, key=_CLEANUP_RANK.__getitem__)
                if cleanup in {"unknown", "incomplete"}:
                    details.update(status="error", reason="cleanup_unconfirmed")
            fact = {**base, **details, "artifact_refs": self._save_command_output(process)}
        except RuntimeError:
            self.cleanup_status = max(self.cleanup_status, "unknown", key=_CLEANUP_RANK.__getitem__)
            fact = {**base, "status": "error", "reason": "cleanup_unconfirmed"}
        except (OSError, ValueError, tarfile.TarError):
            fact = {**base, "status": "error", "reason": "self_test_environment"}
        except asyncio.CancelledError as error:
            process = getattr(error, "harness_process_result", {}) or {}
            if process:
                self.cleanup_status = max(self.cleanup_status, process.get("cleanup_status", "unknown"), key=_CLEANUP_RANK.__getitem__)
            fact = {**base, "status": "cancelled", "reason": "self_test_cancelled",
                    "elapsed_ms": round((asyncio.get_running_loop().time() - started) * 1000),
                    "artifact_refs": self._save_command_output(process)}
            self._last_public_self_test = fact
            if self._emit_public_self_test:
                self._emit_public_self_test("public_self_test_finished", fact)
            error.harness_tool_receipt = {**tool_error("tool_cancelled", "公开自测被取消"), "data": {"public_self_test": fact}}
            raise
        fact.setdefault("elapsed_ms", round((asyncio.get_running_loop().time() - started) * 1000))
        self._last_public_self_test = fact
        if self._emit_public_self_test:
            self._emit_public_self_test("public_self_test_finished", fact)
        return fact

    @property
    def definitions(self) -> list[dict]:
        """返回固定工具声明；命令明确只支持前台，避免广告不可用能力。"""
        definitions = self.inner.definitions
        for item in definitions:
            if item["function"]["name"] == "search_files":
                item["function"]["description"] += " 限定单个文件时，directory 填父目录，glob 填文件名。"
            if item["function"]["name"] == "run_command":
                item["function"]["description"] = "在无网络Linux容器/testbed运行argv，cwd为相对目录；python使用已安装项目环境；只支持前台执行。"
                item["function"]["parameters"]["properties"]["background"]["const"] = False
                if self.delivery is not None:
                    item["function"]["description"] += (
                        "仓库根目录下用 harness-reproduce 登记相对路径脚本、harness-deliver 选文件，"
                        "harness-compare 可对照一个已有公开测试。"
                    )
                if self.public_self_test_available:
                    item["function"]["description"] += (
                        f"本题受控公开自测请以 argv={json.dumps(list(PYTEST_SELF_TEST_ARGV))}、cwd='.' 调用。"
                    )
        return definitions

    def tool_sources(self) -> dict[str, str]:
        """返回本试次可见工具来源；仓库命令实际由无网络容器适配器执行，文件工具沿用运行插件。"""
        sources = self.inner.tool_sources()
        if "run_command" in sources:
            sources["run_command"] = "evaluation.repository"
        return sources

    def bind_context(self, archive, messages: list[dict]) -> None:
        """绑定宿主 archive 与原始 messages 供历史工具使用；返回 None，不挂载到命令容器。"""
        self.inner.bind_context(archive, messages)

    def bind_run(self, run_dir: Path, emit=None) -> None:
        """绑定run_dir以存放可点击的命令原始输出；emit由Runner提供但不启用宿主命令控制器。"""
        self.run_dir = run_dir  # 仅宿主写入运行证据，绝不挂载到模型容器。
        self.inner.bind_run(run_dir)

    async def execute(self, name: str, arguments_json: str) -> dict:
        """独立执行 name 的 JSON 参数；没有 Run 时仍经过相同的逐次授权和容器边界。"""
        return await self.invoke(name, arguments_json, ToolInvocation())

    async def _entry_command(self, argv: list[str], seconds: float) -> dict:
        """执行已授权的仓库协议 argv，seconds 为容器秒数上限。返回独立快照，防止后续操作改写历史回执。"""
        from copy import deepcopy

        action, *paths = argv
        if action == "harness-reproduce" and len(paths) <= 1:
            fact = await self.delivery.register(seconds, *paths)
            error = fact.get("next_action")
        elif action == "harness-deliver":
            fact = await self.delivery.candidate(paths, seconds)
            error = None
            if fact["status"] != "verified":
                error = (fact["candidate"].get("next_action")
                         or "候选未通过同一入口验证，请对照实际值、预期值和入口路径修正实现。")
        elif action == "harness-compare" and len(paths) >= 2:
            comparison = await self.delivery.compare(paths[0], paths[1], seconds, paths[2:])
            # 对照结果独立封装，不能把公开测试的失败或通过计作入口复现或交付。
            fact = {"comparison": comparison}
            error = comparison["next_action"] if comparison["status"] in {"regression", "inconclusive"} else None
        else:
            raise ValueError("harness-reproduce 接受一个相对脚本路径，harness-compare 需要运行器、单个公开测试及源码路径。")
        if error:
            code = "comparison_error" if action == "harness-compare" else "reproduction_error"
            return {**tool_error(code, error), "data": deepcopy(fact)}
        return {"ok": True, "data": deepcopy(fact), "error": None, "truncated": False, "artifact_refs": []}

    async def invoke(self, name: str, arguments_json: str, call: ToolInvocation) -> dict:
        """在 call 固定的日志与期限内执行 name，回传工具回执；容器故障不会回退宿主命令。"""
        self.inner.permissions = self.permissions
        if name != "run_command":
            try:
                result = await self.inner.invoke(name, arguments_json, call)
                if name in {"write_file", "edit_file"} and result.get("ok"):
                    self.public_self_test_facts()
                return result
            finally:
                self.cleanup_status = max(self.cleanup_status, self.inner.cleanup_status, key=_CLEANUP_RANK.__getitem__)
                for reference in self.inner.artifact_refs:
                    if reference not in self.artifact_refs:
                        self.artifact_refs.append(reference)
        try:
            args = RunCommandArguments.model_validate_json(arguments_json)
            cwd = Workspace(self.workspace, self.inner.runs_root).resolve(args.cwd, must_exist=True)
            if name not in self.inner.config.tools or args.background or self.permissions is None or self.permissions.decision(name) != "allow":
                return tool_error("permission_denied", "本轮容器仅允许已授权的前台命令")
            call.started()
            relative = cwd.relative_to(self.workspace).as_posix()
            if self.delivery is not None and args.argv[0] in {"harness-reproduce", "harness-deliver", "harness-compare"}:
                seconds = self.inner.config.limits.command_timeout_seconds
                if call.deadline is not None:
                    seconds = min(seconds, call.deadline - asyncio.get_running_loop().time())
                if seconds <= 0:
                    raise TimeoutError
                try:
                    if relative != ".":
                        raise ValueError("仓库协议要求 cwd 为 .，所有文件相对仓库根目录指定。")
                    async with asyncio.timeout_at(call.deadline):
                        return await self._entry_command(args.argv, seconds)
                except ValueError as error:
                    code = "comparison_error" if args.argv[0] == "harness-compare" else "reproduction_error"
                    return tool_error(code, str(error))
            if self.public_self_test_available and relative == "." and tuple(args.argv) == PYTEST_SELF_TEST_ARGV:
                fact = await self.run_public_self_test(source="model", call=call)
                return {"ok": fact["status"] == "passed", "data": {"public_self_test": fact, "exit_code": fact["exit_code"],
                        "timed_out": fact["status"] == "timed_out", "cleanup_status": self.cleanup_status},
                        "error": None if fact["status"] == "passed" else {
                            "code": fact["reason"], "message": "公开自测未通过；查看本次回执和日志",
                        }, "artifact_refs": fact["artifact_refs"]}
            command = 'source /opt/miniconda3/bin/activate testbed && cd "/testbed/$1" && shift && exec "$@"'
            result = await self.environment.command(self.workspace, ["-c", command, "agent", relative, *args.argv],
                self.inner.config.limits.command_timeout_seconds, deadline=call.deadline)
            self.cleanup_status = max(self.cleanup_status, "complete", key=_CLEANUP_RANK.__getitem__)
            # 非预设命令可能写工作区；只有候选指纹未变时才保留之前的自测事实。
            self.public_self_test_facts()
            captures = self._save_command_output(result)
            code = result.get("error_code")
            if result.get("recovered") and self.delivery:
                self.delivery.recoveries.append({"batch": self.batch_count + 1, "reason": code,
                                                 "remaining_seconds": result.get("remaining_seconds")})
            if not code and result.get("exit_code") != 0:
                code = "command_nonzero_exit"
            return {"ok": result.get("exit_code") == 0, "data": result,
                    "error": None if code is None else {"code": code, "message": "进程已清理，工作树已保留，请依据输出继续。" if result.get("recovered") else "容器命令未成功"}, "truncated": bool(result.get("truncated")),
                    "artifact_refs": captures}
        except WorkspaceError as error:
            return tool_error(error.code, error.message)
        except RepositoryCleanupError as error:
            self.cleanup_status = "unknown"
            return {"ok": False, "data": {"cleanup_status": "unknown"}, "truncated": False,
                    "error": {"code": "cleanup_unconfirmed", "message": str(error)}}
        except RepositoryEnvironmentError as error:
            return tool_error("repository_environment_error", str(error))
        except TimeoutError:
            raise
        except (ValueError, OSError):
            return tool_error("invalid_arguments", "容器命令参数或工作目录无效")
        except BaseException:
            self.cleanup_status = max(self.cleanup_status, "unknown", key=_CLEANUP_RANK.__getitem__)
            raise
