"""真实 Git 与本地子进程覆盖工单按条件对照复验、异常区分和临时目录回收。"""

import asyncio
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest

from agent_harness.execution.processes import native_io_path
from agent_harness.projects import ProjectManager, ProjectPreset
from agent_harness.projects.integration_files import git
from agent_harness.projects.issue_checks import _changed_check, _outcome, run_issue_checks
from agent_harness.schemas import RunLimits, VerificationResult
from agent_harness.work.tasks import TaskError


@pytest.fixture
def issue_project(tmp_path: Path):
    """在 tmp_path 创建一个只有第一项被修复的两字段 Git 项目，返回管理器、项目配置和待固定的工作树。"""
    repository = tmp_path / "source"
    repository.mkdir()
    git(repository, "init", "-q")
    (repository / "fields.py").write_text("editable = False\nreadonly = False\n", encoding="utf-8")
    (repository / "check.py").write_text(
        "import fields, sys\nprint(sys.argv[1], getattr(fields, sys.argv[1]))\nassert getattr(fields, sys.argv[1])\n",
        encoding="utf-8",
    )
    (repository / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (repository / "tests").mkdir()
    (repository / "tests" / "test_bug.py").write_text("# 模拟原始故障。\ndef test_bug():\n    assert False\n", encoding="utf-8")
    (repository / "tests" / "other_test.py").write_text("# 保留正常回归。\ndef test_other():\n    assert True\n", encoding="utf-8")
    git(repository, "add", ".")
    git(repository, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
    projects = ProjectManager(tmp_path / "runs", tmp_path / "worktrees")
    preset = ProjectPreset(id="demo", label="表单", path=repository, python_executable=sys.executable)
    review = projects.prepare(preset, uuid4())
    (Path(review.worktree) / "fields.py").write_text("editable = True\nreadonly = False\n", encoding="utf-8")
    return projects, preset, review


@pytest.mark.parametrize("side,code,summary", [
    ("baseline", 1, "No tests found, exiting with code 1"), ("candidate", 0, "Ran 0 tests in 0.000s\n\nOK"),
    ("candidate", 0, "1 skipped in 0.01s"), ("baseline", 5, "no tests ran in 0.05s"),
])
def test_empty_suites_are_not_evidence(side, code, summary):
    """将 side 一侧替换为退出码 code 与空集合摘要 summary，确认不会把它当成行为失败或通过。"""
    before = VerificationResult(status="failed", reason="exit", exit_code=1, code_before="v1", code_after="v1")
    after = VerificationResult(status="passed", reason="ok", exit_code=0, code_before="v2", code_after="v2")
    assert _outcome(before, after, False) == ("passed", "fixed")
    record = before if side == "baseline" else after
    record.stdout, record.exit_code = summary, code
    assert _outcome(before, after, False) == ("blocked", side + "_empty_suite")


def test_transient_retry_requires_explicit_batch_consent(issue_project):
    """在 issue_project 两条命令均出现临时故障时，额外执行最多一次，且不会误报修复。"""
    projects, preset, review = issue_project
    saved = projects.capture(review.run_id)
    for allowed in (False, True):
        starts = []

        def observe(name, side, result):
            """记录 name 在 side 上 result 为空的启动次数，不假设有外部网络服务。"""
            if result is None:
                starts.append((name, side))

        checks = {key: [sys.executable, "-c", "raise ConnectionResetError('offline')", key] for key in ("one", "two")}
        receipt = asyncio.run(run_issue_checks(projects, saved, preset, RunLimits(), checks, uuid4(), observe, allowed))
        assert len(starts) == 4 + int(allowed)
        assert all(row["reason"] == "temporary_failure" for row in receipt["checks"])


def test_frozen_versions_report_partial_fix_and_save_evidence(issue_project):
    """同时改动活工作树和源目录，确认两项结论来自固定快照，原始日志保留且独立目录已移除。"""
    projects, preset, review = issue_project
    saved = projects.capture(review.run_id)
    for root in (preset.path, Path(review.worktree)):
        (root / "fields.py").write_text("editable = readonly = True\n", encoding="utf-8")
    request = uuid4()
    commands = {"first": ["python", "check.py", "editable"], "second": ["python", "check.py", "readonly"], "extra": []}
    commands["shared"] = list(commands["first"])
    evidence = asyncio.run(run_issue_checks(projects, saved, preset, RunLimits(), commands, request))
    assert evidence["base_commit"] == saved.base_commit
    assert evidence["patch_sha256"] == projects._ownership(saved.run_id)["patch_sha256"]
    first, second, extra, shared = evidence["checks"]
    assert shared == {**first, "check": "shared"}
    assert not (projects.runs_root / ".issue-checks" / str(review.run_id) / str(request) / "3").exists()
    assert first["status"] == "passed" and first["baseline"]["exit_code"] == 1
    assert evidence["candidate_digest"] == first["candidate"]["code_before"] == first["candidate"]["code_after"]
    assert first["candidate"]["exit_code"] == 0 and "editable True" in first["candidate"]["stdout"]
    assert second["status"] == "failed" and second["reason"] == "still_failing"
    assert second["candidate"]["exit_code"] == 1
    assert extra["status"] == "unverified" and extra["baseline"] is None and extra["candidate"] is None
    logs = projects.runs_root / ".issue-checks" / str(review.run_id) / str(request) / "0" / "candidate"
    # Windows 的工单日志常超过 260 字符，按写入时的原生路径核对实际文件和正文。
    streams = {item["kind"]: native_io_path(logs / item["path"]) for item in first["candidate"]["artifacts"]}
    assert streams.keys() == {"stdout", "stderr"}
    assert streams["stdout"].read_bytes().strip() == b"editable True"
    assert streams["stderr"].read_bytes() == b""
    assert not list((projects.worktrees_root / ".issue-checks").iterdir())


def test_baseline_pass_environment_failure_and_regression(issue_project):
    """分别识别起点已通过、基线依赖缺失、候选新回归、运行时修改代码和验证超时。"""
    projects, preset, review = issue_project
    commands = {
        "ok": [sys.executable, "-c", "print('ok')"],
        "dependency": [sys.executable, "-c", "import missing_issue_dependency"],
        "regression": [sys.executable, "-c", "import fields; assert not fields.editable"],
        "rewrite": [sys.executable, "-c", "open('fields.py','w').close()"],
    }
    evidence = asyncio.run(run_issue_checks(projects, projects.capture(review.run_id), preset, RunLimits(), commands, uuid4()))
    rows = evidence["checks"]
    assert [(row["status"], row["reason"]) for row in rows] == [
        ("not_reproduced", "baseline_passed"), ("blocked", "baseline_environment_error"),
        ("failed", "regression"), ("blocked", "source_changed"),
    ]
    assert rows[1]["baseline"]["exit_code"] == 1
    timeout = preset.model_copy(update={"test_timeout_seconds": 0.25})
    slow = {"slow": [sys.executable, "-c", "import time; time.sleep(30)"]}
    evidence = asyncio.run(run_issue_checks(projects, projects.get(review.run_id), timeout, RunLimits(), slow, uuid4()))
    row = evidence["checks"][0]
    assert row["status"] == "blocked" and row["baseline"]["timed_out"]
    assert row["baseline"]["cleanup_status"] == "complete"


def test_changed_check_never_look_like_fix(issue_project):
    """候选把显式复现脚本改成空操作时，保留退出码并阻止把结果误判为修复成功。"""
    projects, preset, review = issue_project
    (Path(review.worktree) / "check.py").write_text("print('ok')\n", encoding="utf-8")
    commands = {"first": ["python", "check.py", "editable"]}
    result = asyncio.run(run_issue_checks(projects, projects.capture(review.run_id), preset, RunLimits(), commands, uuid4()))
    row = result["checks"][0]
    assert row["baseline"]["exit_code"] == 1 and row["candidate"]["exit_code"] == 0
    assert row["status"] == "blocked" and row["reason"] == "check_definition_changed"


def test_pytest_discovery_cannot_hide_deleted_test(issue_project):
    """按目录和默认全量发现各跑一次真实 pytest。删除唯一失败用例使候选退出 0 时仍需人工核对。"""
    projects, preset, review = issue_project
    (Path(review.worktree) / "tests" / "test_bug.py").unlink()
    command = [sys.executable, "-m", "pytest", "-q"]
    checks = {"directory": [*command, "tests/"], "all": command}
    result = asyncio.run(run_issue_checks(projects, projects.capture(review.run_id), preset, RunLimits(), checks, uuid4()))
    for row in result["checks"]:
        assert row["baseline"]["exit_code"] == 1 and row["candidate"]["exit_code"] == 0
        assert row["status"] == "blocked" and row["reason"] == "check_definition_changed"


@pytest.mark.parametrize(("arguments", "changed", "expected"), [
    (["./tests/ui"], "tests/ui/forms/display_test.py", True),
    (["tests/ui/test_form.py::test_title"], "tests/conftest.py", True),
    (["tests/ui/test_form.py::test_title"], "conftest.py", True),
    (["{workspace}/tests/ui"], "tests/ui/forms/conftest.py", True),
    (["-q"], "tests/ui/forms/conftest.py", True),
    (["--ignore", "tests/ui/forms"], "tests/ui/test_form.py", True),
    (["tests/ui"], "tests/api/conftest.py", False),
    (["tests/ui/test_form.py::test_title"], "tests/ui/forms/display_test.py", False),
    (["tests/ui"], "tests/ui/test_extra.py", False),
    (["tests/ui"], "tests/ui/implementation.py", False),
])
def test_pytest_definition_scope(arguments, changed, expected):
    """针对指定 pytest 参数，检查候选修改 changed 后的判定是否与 expected 一致，保留范围外用例。"""
    baseline = {"tests/ui/test_form.py": 1, "tests/ui/forms/display_test.py": 1,
                "tests/conftest.py": 1, "tests/ui/implementation.py": 1}
    candidate = {**baseline, changed: 2}
    assert _changed_check([r"C:\env\Scripts\pytest.exe", *arguments], baseline, candidate) is expected


def test_tampered_patch_blocks_both_versions(issue_project):
    """补丁内容与登记摘要不符时提前阻断整批，避免为已失效审阅创建测试证据。"""
    projects, preset, review = issue_project
    saved = projects.capture(review.run_id)
    projects.patch_path(review.run_id).write_bytes(b"corrupt")
    with pytest.raises(TaskError) as caught:
        asyncio.run(run_issue_checks(projects, saved, preset, RunLimits(), {"one": [sys.executable, "-V"]}, uuid4()))
    assert caught.value.code == "issue_snapshot_unavailable"
    assert not list((projects.worktrees_root / ".issue-checks").iterdir())


def test_live_test_paths_rejected_before_any_check(issue_project):
    """第二条命令引用源目录或会话工作树时，首条也不能开始执行并留下误导性证据。"""
    projects, preset, review = issue_project
    saved = projects.capture(review.run_id)
    for root in (preset.path, Path(saved.worktree)):
        commands = {"valid": [sys.executable, "-V"], "live": [sys.executable, "-m", "pytest", str(root / "check.py") + "::test"]}
        with pytest.raises(TaskError) as caught:
            asyncio.run(run_issue_checks(projects, saved, preset, RunLimits(), commands, uuid4()))
        assert caught.value.code == "issue_check_path_invalid"
    assert not (projects.runs_root / ".issue-checks").exists()


def test_cancelling_baseline_reaps_process_and_skips_candidate(issue_project):
    """真实进程写出就绪标记后取消验收。核对取消向上传播、临时目录回收，候选命令没有启动。"""
    projects, preset, review = issue_project
    saved = projects.capture(review.run_id)
    command = [sys.executable, "-c", "from pathlib import Path; import time; Path('ready').touch(); time.sleep(30)"]
    request = uuid4()
    staging = projects.worktrees_root / ".issue-checks"

    async def cancel_running_check() -> None:
        """在进程已启动、单次超时前取消本批，返回前等待受控进程树完成清理。"""
        pending = asyncio.create_task(run_issue_checks(projects, saved, preset, RunLimits(), {"one": command}, request))
        try:
            async with asyncio.timeout(15):
                while not any(staging.rglob("ready")):
                    if pending.done():
                        pytest.fail(f"验收进程未到达就绪点，实际结果为 {pending.result()}")
                    await asyncio.sleep(0.05)
        finally:
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending

    asyncio.run(cancel_running_check())
    assert not list(staging.iterdir())
    logs = projects.runs_root / ".issue-checks" / str(review.run_id) / str(request) / "0"
    assert (logs / "baseline").is_dir() and not (logs / "candidate").exists()


def test_docker_command_bounds(issue_project):
    """用 issue_project 检查容器单个只读挂载、参数边界和固定镜像，不要求存在 Docker。"""
    from agent_harness.execution.python import prepare_python_execution
    from agent_harness.projects.issue_docker import container_command, map_command

    _, preset, review = issue_project
    execution = prepare_python_execution(preset.path, [], python_executable=sys.executable)
    image = "sha256:" + "a" * 64
    arguments = map_command([sys.executable, "{workspace}/check.py", "a value"], execution.executable)
    assert arguments == ["python", "/repo/check.py", "a value"]
    command = container_command("docker", image, "kazami-check-one", arguments, execution, review.run_id)
    assert command[-5:] == ["--entrypoint", "python", image, "/repo/check.py", "a value"]
    assert set(command) >= {"--rm", "--pull=never", "--network=none", "--read-only", "--cpus=2",
                            "--memory=2g", "--pids-limit=128", "--cap-drop=ALL", "--security-opt=no-new-privileges"}
    assert command.count("--mount") == 1
    assert command[command.index("--mount") + 1].endswith(",dst=/repo,readonly")
    for unsafe in [["--version"], ["node", "{screenshot}"], ["node", "--path=D:/host"], ["node", "/host/file"]]:
        with pytest.raises(ValueError):
            map_command(unsafe, execution.executable)


@pytest.mark.skipif(not os.environ.get("KAZAMI_TEST_IMAGE"), reason="须显式提供本机 Python 镜像 ID")
@pytest.mark.parametrize("action", ["cancel", "timeout"])
def test_container_reclaimed_after_interruption(issue_project, monkeypatch, action):
    """用 issue_project 实跑长命令，分别验证 action 对应的中途取消和超时能回收具名容器。"""
    from agent_harness.projects import issue_docker

    projects, preset, review = issue_project
    saved = projects.capture(review.run_id)
    image = os.environ["KAZAMI_TEST_IMAGE"]
    engine = issue_docker.local_engine(image)
    assert engine
    names = []  # 仅查本次真实调用分配的随机名，不操作外部容器。
    original = issue_docker.container_command

    def capture(cli, image_id, name, args, execution, run_id):
        """记录当前调用的 name，将 cli、image_id、args、execution 和 run_id 原样传入真实组装器。"""
        names.append(name)
        return original(cli, image_id, name, args, execution, run_id)

    def present(name: str, *, all_states: bool = False) -> bool:
        """检查本次 name 是否在运行，all_states 为真时包含已退出仍未移除的容器。"""
        cmd = [engine, "--context=default", "ps", *(["-a"] if all_states else []), "--filter", "name=" + name,
               "--format", "{{.Names}}"]
        return name in subprocess.check_output(cmd, text=True, timeout=8).splitlines()

    async def scenario():
        """等待容器进入真实运行状态后取消，或等两侧自然超时；返回前要求已清理。"""
        cfg = preset.model_copy(update={"test_timeout_seconds": 50 if action == "cancel" else 4})
        command = [sys.executable, "-c", "import time; time.sleep(60)"]
        pending = asyncio.create_task(run_issue_checks(
            projects, saved, cfg, RunLimits(), {"sleep": command}, uuid4(), docker_image=image,
        ))
        if action == "timeout":
            row = (await pending)["checks"][0]
            assert row["status"] == "blocked" and row["baseline"]["timed_out"] and row["candidate"]["timed_out"]
            assert len(set(names)) == 2
        else:
            try:
                async with asyncio.timeout(30):
                    while not names or not await asyncio.to_thread(present, names[0]):
                        if pending.done():
                            pytest.fail(f"检查过早结束 {pending.result()}")
                        await asyncio.sleep(0.15)
            finally:
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
            assert len(names) == 1

    monkeypatch.setattr(issue_docker, "container_command", capture)
    asyncio.run(scenario())
    assert not any(present(name, all_states=True) for name in names)
    assert not list((projects.worktrees_root / ".issue-checks").iterdir())
