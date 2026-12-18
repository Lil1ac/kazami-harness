"""在独立、可核对的 Git 副本中，用同一条工单验收命令对照原始版本和固定候选。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile
from uuid import UUID, uuid4

from agent_harness.execution.python import PythonExecutionError, prepare_python_execution, resolve_python_executable
from agent_harness.projects.integration_files import IntegrationFiles, entry, fingerprint, identity, normalized, tree_fingerprint
from agent_harness.issues.discovery import empty_suite
from agent_harness.issues.materials import verified_image
from agent_harness.projects import issue_docker
from agent_harness.projects.manager import ProjectError, ProjectManager
from agent_harness.projects.models import ProjectPreset, ProjectReview
from agent_harness.runtime.verifier import Verifier
from agent_harness.schemas import RunLimits, VerificationResult, VerifierSpec
from agent_harness.work.tasks import TaskError


async def _disk(operation, *args):
    """在线程中运行同步磁盘操作并返回结果。取消时先等当前操作结束，避免与临时目录回收竞争。"""
    pending = asyncio.create_task(asyncio.to_thread(operation, *args))
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:
        while not pending.done():
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError:
                continue
        raise


@asynccontextmanager
async def _scratch(parent: Path):
    """在受控父目录 parent 下分配独占目录。退出时等待文件清理完成，路径被替换时拒绝继续。"""
    root = Path(tempfile.mkdtemp(dir=parent))
    original = identity(root)
    try:
        yield root
    finally:
        try:
            if root.parent != parent or identity(root) != original:
                raise TaskError("issue_cleanup_unknown", "验收临时目录归属发生变化，请核对现场。")
            await _disk(shutil.rmtree, root)
        except (TaskError, OSError) as error:
            raise TaskError("issue_cleanup_unknown", "验收临时目录清理无法确认，请核对现场。") from error


def _owned_snapshot(projects: ProjectManager, review: ProjectReview, preset: ProjectPreset) -> tuple[dict, Path]:
    """按 projects 的记录核对 review 与 preset 的归属，返回固定快照及 Git 目录，仓库变化时拒绝。"""
    saved = projects.get(review.run_id)
    if (saved is None or saved.snapshot_status != "ready" or review.base_commit != saved.base_commit
            or saved.project_id != preset.id or saved.repository != str(preset.path)):
        raise TaskError("issue_snapshot_unavailable", "项目与固定审阅版本无法对应，请重新打开工单。")
    projects.patch_path(saved.run_id)
    owned = projects._ownership(saved.run_id)
    common = Path(owned["common_git_dir"])
    if (owned.get("delegation_parent_id") or identity(common) != owned["common_identity"]
            or identity(preset.path) != owned["source_identity"]):
        raise TaskError("issue_snapshot_unavailable", "来源仓库身份已变化，无法复验。")
    return owned, common


def candidate_identity(projects: ProjectManager, review: ProjectReview, preset: ProjectPreset) -> dict:
    """从 projects 中 review 对应的固定 Git 树计算普通修复指纹，preset 用于核对身份，不触碰活工作树。"""
    try:
        owned, common = _owned_snapshot(projects, review, preset)
        digest = tree_fingerprint(projects.metadata_root, owned["snapshot_tree"], git_dir=common)
        return {"base_commit": review.base_commit, "snapshot_tree": owned["snapshot_tree"],
                "candidate_digest": digest, "patch_sha256": owned["patch_sha256"]}
    except (ProjectError, OSError, KeyError, UnicodeError, ValueError):
        raise TaskError("issue_snapshot_unavailable", "无法核对工单候选，请刷新后检查。") from None


def _read_snapshots(
    projects: ProjectManager, review: ProjectReview, preset: ProjectPreset, files: IntegrationFiles,
) -> tuple[dict, dict, dict, str]:
    """核对 projects 中 review 和 preset 的归属后写入 files，返回归属、两份清单和候选源码指纹。"""
    owned, common = _owned_snapshot(projects, review, preset)
    baseline = files.git_tree(projects.metadata_root, review.base_commit, git_dir=common)
    candidate = files.git_tree(projects.metadata_root, owned["snapshot_tree"], git_dir=common)
    # 与项目回归、成果采纳共用规范化文件指纹，换行差异不会影响同一候选的判定。
    digest = fingerprint({name: entry(normalized(files.read(item)), item["mode"]) for name, item in candidate.items()})
    return owned, baseline, candidate, digest


def _materialize(files: IntegrationFiles, workspace: Path, manifest: dict) -> None:
    """将 manifest 的原始内容写入新 workspace，忽略 Python 运行自动生成的缓存，便于核对源码稳定性。"""
    files.materialize(workspace, manifest)
    info = workspace / ".git" / "info"
    info.mkdir(exist_ok=True)
    with (info / "exclude").open("a", encoding="utf-8") as stream:
        stream.write("\n__pycache__/\n.pytest_cache/\n")


async def _verify(
    files: IntegrationFiles, manifest: dict, preset: ProjectPreset, limits: RunLimits,
    argv: list[str], logs: Path, run_id: UUID, captures: list | None = None,
    *, docker_image: str | None = None, engine: str | None = None,
) -> VerificationResult:
    """在 manifest 的一次性副本执行已确认的 argv，按 preset 的秒级时限与 limits 输出上限返回进程事实。

    captures 非空且登记参数含 {screenshot} 时，只接收独立临时目录中的单张普通图片。
    logs 为本条件和版本专属的日志目录，run_id 标识关联任务。调用方取消时等进程树回收，再传播取消。
    docker_image 不为 None 时只使用已核验的 engine 和已映射的命令；无法启动时不得在宿主执行。
    """
    if docker_image is not None and not engine:
        return issue_docker.blocked("container_unavailable", "本机 Docker 未启动或指定的 Linux 镜像不存在。")
    async with _scratch(files.root) as directory:
        workspace = directory / "repo"
        await _disk(_materialize, files, workspace, manifest)
        verifier = Verifier(limits, logs)
        try:
            executable = resolve_python_executable(preset.path, preset.python_executable)
            execution = prepare_python_execution(
                workspace, preset.python_paths, python_executable=str(executable) if executable else None,
            )
            if docker_image is not None and engine:
                name = "kazami-check-" + uuid4().hex
                try:
                    command = issue_docker.container_command(engine, docker_image, name, argv, execution, run_id)
                except ValueError as error:
                    return issue_docker.blocked("container_command_invalid", str(error))
                spec = VerifierSpec(kind="project_tests", argv=command, cwd=workspace,
                                    timeout_seconds=preset.test_timeout_seconds)
                try:
                    return await verifier.run(spec, workspace, run_id, python_execution=execution)
                finally:
                    # 客户端退出和容器进程终止不是同一时刻，确认回收后才允许下一项执行。
                    await _disk(issue_docker.ensure_removed, engine, name)
            output = directory / "capture.png"
            spec = VerifierSpec(
                kind="project_tests", argv=[part.replace("{workspace}", str(workspace)).replace("{screenshot}", str(output)) for part in argv],
                cwd=workspace, timeout_seconds=preset.test_timeout_seconds,
            )
            result = await verifier.run(spec, workspace, run_id, python_execution=execution)
            if captures is not None and any("{screenshot}" in arg for arg in argv):
                # 不跟随脚本创建的链接，不在未回收进程仍可能写入时接收图片。
                if result.cleanup_status in {"complete", "not_needed"} and output.is_file() and output.resolve() == output:
                    info = output.lstat()
                    if info.st_nlink == 1 and not output.is_symlink() and 0 < info.st_size <= 2 * 1024**2:
                        with output.open("rb") as stream:
                            raw = stream.read(2 * 1024**2 + 1)
                        if len(raw) == info.st_size and await _disk(verified_image, raw):
                            captures.append(raw)
            return result
        except PythonExecutionError as error:
            return VerificationResult(status="error", reason="python_environment_invalid", stderr=str(error), elapsed_ms=0)
        finally:
            if verifier.last_result and verifier.last_result.cleanup_status not in {"complete", "not_needed"}:
                raise TaskError("issue_cleanup_unknown", "工单验收进程清理尚未确认，请先核对进程。")


def _pytest_changed(arguments: list[str], baseline: dict, candidate: dict) -> bool:
    """根据 pytest 的 arguments 定位文件或目录，判断候选是否更改基线用例或会参与收集的 conftest。

    省略路径按全仓发现处理。新增普通用例可以补充覆盖，已存在用例被修改或删除则需人工核对。
    """
    names = baseline.keys() | candidate.keys()
    targets = []
    tokens = iter(arguments)
    for arg in tokens:
        # 这些开关的取值可能恰巧也是仓库目录。把它误当作显式收集范围会漏掉其他目录中被删除的用例。
        if arg in {"-k", "-m", "-p", "-c", "--ignore", "--ignore-glob", "--deselect", "--confcutdir",
                   "--rootdir", "--basetemp", "--log-file", "--junitxml", "--junit-xml"}:
            next(tokens, None)
            continue
        if arg.startswith("-"):
            continue
        name = arg.partition("::")[0].replace("\\", "/").removeprefix("{workspace}/")
        path = PurePosixPath(name)
        if path.as_posix() in names:
            if baseline.get(path.as_posix()) != candidate.get(path.as_posix()):
                return True
            targets.append(path)
        elif path == PurePosixPath(".") or any(item.startswith(path.as_posix() + "/") for item in names):
            targets.append(path)
    if not targets:
        targets.append(PurePosixPath("."))
    for name in names:
        if baseline.get(name) == candidate.get(name):
            continue
        path = PurePosixPath(name)
        if path.name == "conftest.py":
            # 父目录对显式文件生效，目录发现还会加载其子树内的夹具和收集钩子。
            if any(target.is_relative_to(path.parent) or path.is_relative_to(target) for target in targets):
                return True
        elif name in baseline and (path.match("test_*.py") or path.match("*_test.py")):
            if any(path.is_relative_to(target) for target in targets):
                return True
    return False


def _changed_check(argv: list[str], baseline: dict, candidate: dict) -> bool:
    """识别 argv 的 pytest 目录发现、节点选择器或显式复现脚本。入口在两份清单中变化时返回真。"""
    for index, arg in enumerate(argv):
        if PurePosixPath(arg.replace("\\", "/")).name.lower().removesuffix(".exe") in {"pytest", "py.test"}:
            return _pytest_changed(argv[index + 1:], baseline, candidate)
    for arg in argv[1:]:
        name = arg.partition("::")[0].replace("\\", "/").removeprefix("{workspace}/")
        path = PurePosixPath(name)
        if baseline.get(path.as_posix()) == candidate.get(path.as_posix()):
            continue
        if ("::" in arg or path.name.lower().startswith(("test", "check", "repro", "verify"))
                or re.search(r"(^|[./_-])(tests?|spec)([./_-]|$)", name, re.IGNORECASE)):
            return True
    return False


def _validate_paths(review: ProjectReview, checks: dict[str, list[str]]) -> None:
    """在启动首条命令前检查所有条件。显式引用源目录或活工作树会绕开固定版本，抛出可纠正的错误。"""
    roots = (Path(review.repository), Path(review.worktree))
    for argv in checks.values():
        for argument in argv[1:]:
            value = argument.split("=", 1)[-1] if argument.startswith("-") else argument
            path = Path(value.partition("::")[0])
            if path.is_absolute() and any(path.resolve().is_relative_to(root) for root in roots):
                raise TaskError("issue_check_path_invalid", "验收参数指向原仓库或活工作树，请使用相对路径或 {workspace}。")


def transient(result: VerificationResult) -> bool:
    """只认 result 中明确的临时网络错误，未知副作用、主动取消、超时和断言失败一律不重试。"""
    output = result.stdout + "\n" + result.stderr
    return (result.status != "passed" and not result.timed_out and not result.cancelled
            and result.cleanup_status in {"complete", "not_needed"} and result.code_before is not None
            and result.code_before == result.code_after and "AssertionError" not in output
            and bool(re.search(r"ConnectionResetError:|EAI_AGAIN\b|Temporary failure in name resolution", output)))


def _environment_error(result: VerificationResult) -> bool:
    """检查 result 的进程状态和明确的依赖、收集错误。避免将退出码同为 1 的环境失败误记为复现。"""
    if result.status == "error":
        return True
    if result.status == "passed":
        return False
    output = result.stdout + "\n" + result.stderr
    return bool(re.search(
        r"ModuleNotFoundError:|ImportError:|No module named |can't open file |Cannot find module "
        r"|ERR_MODULE_NOT_FOUND|ERROR collecting |file or directory not found:|command not found",
        output, re.IGNORECASE,
    ))


def _outcome(before: VerificationResult, after: VerificationResult, changed_check: bool) -> tuple[str, str]:
    """结合原版本 before、候选 after 和测试入口是否改动，返回单项状态及稳定原因码。"""
    if changed_check:
        return "blocked", "check_definition_changed"
    # 退出码 0 与 1 都可能只是未收集测试。它们既不能证明已复现，也不能证明已修复。
    for side, result in (("baseline", before), ("candidate", after)):
        if empty_suite(result.stdout + "\n" + result.stderr, result.exit_code):
            return "blocked", side + "_empty_suite"
    if transient(before) or transient(after):
        return "blocked", "temporary_failure"
    if _environment_error(before):
        return "blocked", "baseline_environment_error"
    if _environment_error(after):
        return "blocked", "candidate_environment_error"
    if any(result.code_before is None or result.code_before != result.code_after for result in (before, after)):
        return "blocked", "source_changed"
    if before.status == "passed":
        return ("not_reproduced", "baseline_passed") if after.status == "passed" else ("failed", "regression")
    return ("passed", "fixed") if after.status == "passed" else ("failed", "still_failing")


async def run_issue_checks(
    projects: ProjectManager, review: ProjectReview, preset: ProjectPreset, limits: RunLimits,
    checks: dict[str, list[str]], request_id: UUID, progress=None, retry_transient: bool = False,
    *, docker_image: str | None = None,
) -> dict:
    """逐项对照 review 的基线和固定候选，返回版本、补丁摘要与两个版本的执行证据。

    projects 管理固定快照与临时目录，preset 给出登记项目及单次超时秒数，limits 限制输出和清理。
    checks 按检查名传入已获准的 argv，空列表保留为未验证。request_id 唯一标识本批日志。
    retry_transient 明确授权时每批最多重试一次临时故障，progress 非空时在命令前后保存阶段回执。宿主已核对授权及租约，取消原样传播。
    docker_image 默认为 None，沿用当前进程执行环境。仅本机可额外指定断网镜像，托管作业强制使用节点沙箱。
    """
    from agent_harness.execution.containers import REPOSITORY, active_sandbox
    sandbox = active_sandbox.get()
    staging = projects.worktrees_root / ".issue-checks"
    logs = projects.runs_root / ".issue-checks" / str(review.run_id) / str(request_id)
    try:
        _validate_paths(review, checks)
        if sandbox and docker_image is not None:
            raise TaskError("worker_image", "节点不允许嵌套启动其他验收容器。")
        if (sandbox or docker_image is not None) and retry_transient:
            raise TaskError("issue_retry_offline", "Docker 断网验收不支持网络重试。")
        engine = await _disk(issue_docker.local_engine, docker_image) if docker_image is not None else None
        projects._safe_mkdir(staging)
        projects._safe_mkdir(logs.parent)
        logs.mkdir(exist_ok=False)
        async with _scratch(staging) as directory:
            files = IntegrationFiles(directory)
            owned, baseline, candidate, digest = await _disk(_read_snapshots, projects, review, preset, files)
            outcomes = []
            executed = {}  # 同一批次的相同参数只执行一对检查，避免同一命令被不同条件重复触发。
            for index, (name, argv) in enumerate(checks.items()):
                row = {"check": name, "argv": argv, "status": "unverified",
                       "reason": "not_configured", "baseline": None, "candidate": None}
                outcomes.append(row)
                if not argv:
                    continue
                key = tuple(argv)
                if key in executed:
                    row.update(executed[key], check=name)
                    continue
                log_dir = logs / str(index)
                if engine or sandbox:
                    try:
                        executable = resolve_python_executable(preset.path, preset.python_executable)
                        # 节点通过 ProcessRunner 统一入容器，本机 Docker 单独启动。两种方式都记录镜像实际参数。
                        row["argv"] = issue_docker.map_command(argv, executable, workspace=REPOSITORY if sandbox else "/repo")
                    except (PythonExecutionError, ValueError) as error:
                        blocked = issue_docker.blocked("container_command_invalid", str(error)).model_dump(mode="json")
                        row.update(status="blocked", reason="container_command_invalid", baseline=blocked, candidate=blocked)
                        executed[key] = row
                        continue
                receipts = []
                for side, manifest in (("baseline", baseline), ("candidate", candidate)):
                    for attempt in range(2):
                        if progress:
                            progress(name, side, None)
                        captures = []
                        target = log_dir / (side if attempt == 0 else side + "-retry")
                        result = await _verify(files, manifest, preset, limits, row["argv"], target, review.run_id, captures,
                                               docker_image=docker_image, engine=engine)
                        if progress:
                            progress(name, side, result, *captures)
                        if not retry_transient or not transient(result):
                            break
                        retry_transient = False  # 整批仅一份重试授权，不随条件数量增加。
                    receipts.append(result)
                before, after = receipts
                status, reason = _outcome(before, after, _changed_check(argv, baseline, candidate))
                row.update(status=status, reason=reason, baseline=before.model_dump(mode="json"),
                           candidate=after.model_dump(mode="json"))
                executed[key] = row
            return {"base_commit": review.base_commit, "snapshot_tree": owned["snapshot_tree"], "candidate_digest": digest,
                    "patch_sha256": owned["patch_sha256"], "checks": outcomes}
    except ProjectError as error:
        raise TaskError(error.code, error.message) from None
    except (OSError, KeyError, UnicodeError) as error:
        raise TaskError("issue_snapshot_unavailable", "无法读取固定版本或准备工单验收目录，请核对仓库和记录。") from error
