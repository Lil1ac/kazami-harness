"""用真实结构的事件与公开进程结果验证工单报告、失败分类和敏感字段处理。"""

import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_harness.issues.discovery import _select, discover
from agent_harness.issues.report import _tools, command_receipts
from agent_harness.runtime.issue_workflow import classify_public
from agent_harness.runtime.verifier import _map_result
from agent_harness.schemas import TaskSpec
from tests.helpers.models import configured_run


def event(kind: str, **values):
    """构造事件类型 kind 与原始载荷 values，仅用于测试报告对同步和后台进程回执的投影。"""
    return SimpleNamespace(type=kind, payload=values)


def test_offline_repository_issue_does_not_use_public_discovery(tmp_path: Path) -> None:
    """在 tmp_path 绑定离线评测题，仓库存在公开入口也不激活普通修复，模型只看到公开现象和行为约束。"""
    from agent_harness.evaluation.engine import bind_repository_issue
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": "node secret-test.js"}}), encoding="utf-8")
    task = TaskSpec(prompt="订单取消后库存未恢复", workspace=tmp_path)
    bind_repository_issue(task, "orders-1", None, {"target": "independent-secret", "reference": "hidden.patch"})
    frozen = discover(task, configured_run(), 2)
    assert frozen.issue.verification_mode == "strict" and not frozen.issue.commands
    assert frozen.issue_workflow is None and frozen.issue_build is None and frozen.verifier is None
    prompt = frozen.user_content()
    assert all(word not in prompt for word in ("independent-secret", "hidden.patch", "secret-test.js", "普通修复"))
    assert "订单取消后库存未恢复" in prompt


@pytest.mark.parametrize("files,expected", [
    (["pom.xml"], ["mvn", "test"]),
    (["build.gradle.kts"], ["gradle", "test"]),
    (["go.mod"], ["go", "test", "./..."]),
    (["Cargo.toml"], ["cargo", "test"]),
    (["pytest.ini", "main.py"], ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]),
    (["main.py", "tests/test_order.py"], ["python", "-m", "unittest", "discover", "-s", "tests"]),
    (["package.json", "order.test.mjs"], ["node", "--test"]),
    (["README.md"], []),
])
def test_select_only_recognizes_supported_entries(tmp_path: Path, files: list[str], expected: list[str]) -> None:
    """使用临时路径 tmp_path 和已跟踪样本 files 核对固定参数 expected，不执行工具链或安装依赖。"""
    if "package.json" in files:
        (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    tests = [name for name in files if "test" in name]
    assert _select(tmp_path, set(files), tests) == (expected, [])


def test_command_evidence_uses_terminal_status_once() -> None:
    """同步命令的进程与工具事件只算一次，后台命令使用嵌套退出码，不能把进程结束当作通过。"""
    result = {"exit_code": 1, "cleanup_status": "complete"}
    sync = {"id": "x", "call_id": "a", "argv": ["npm", "run", "build"], "status": "completed", "result": result}
    background = {"id": "y", "call_id": "b", "argv": ["node", "test.js", "--token", "PRIVATE"],
                  "status": "completed", "result": {**result, "exit_code": 0}}
    commands = _tools([
        event("tool_started", name="run_command", call_id="a", arguments_json='{"argv":["npm","run","build"]}'),
        event("command_snapshot", command=sync),
        event("tool_result", name="run_command", call_id="a", result={"ok": False, "data": result}),
        event("command_snapshot", command=background),
    ])
    assert len(commands) == 2
    assert commands[0] == {"command": "npm run build", "exit_code": 1, "ok": False}
    assert commands[1]["ok"] and commands[1]["exit_code"] == 0 and "PRIVATE" not in str(commands)


def test_commands_keep_origin_and_trust_exit_codes() -> None:
    """审批前后的回执各自绑定真实运行，只保留最近十二条，工具协议成功不能冲销非零进程退出码。"""
    before, after = uuid4(), uuid4()
    failed = [
        event("tool_started", name="run_command", call_id="a", arguments_json='{"argv":["pytest","--token","PRIVATE"]}'),
        event("tool_result", name="run_command", call_id="a", result={"ok": True, "data": {"exit_code": 2}}),
    ]
    first = command_receipts(before, failed, [])
    assert len(first) == 1 and first[0].run_id == before and not first[0].ok
    assert "PRIVATE" not in first[0].command
    latest = command_receipts(after, [
        event("command_snapshot", command={"id": "y", "call_id": "a", "argv": ["npm", "test"], "status": "completed",
                                           "result": {"exit_code": 0, "cleanup_status": "complete"}})
    ], first * 12)
    assert len(latest) == 12 and latest[-2].run_id == before and latest[-1].run_id == after and latest[-1].ok


@pytest.mark.parametrize("output,code,expected", [
    ("Ran 0 tests in 0.000s", 0, "no_tests"),
    ("no tests ran in 0.03s", 5, "no_tests"),
    ("?   example/domain [no test files]\n?   example/api [no test files]", 0, "no_tests"),
    ("[INFO] No tests to run.", 0, "no_tests"),
    ("No tests found, exiting with code 1", 1, "no_tests"),
    ("Ran 3 tests in 0.1s\nOK (skipped=3)", 0, "no_tests"),
    ("3 skipped in 0.09s", 0, "no_tests"),
    ("Cannot find module 'xyz'", 1, "test_environment"),
    ("[ERROR] Could not resolve dependencies", 1, "test_environment"),
])
def test_inconclusive_checks_are_not_repair_inputs(output: str, code: int, expected: str) -> None:
    """将进程 output 与退出 code 映射为预期 expected 原因，验证不触发代码返修或伪通过。"""
    raw = _map_result({"stdout": output, "exit_code": code, "cleanup_status": "complete"}, 10)
    raw.code_before = raw.code_after = "e" * 64
    detail = classify_public(raw)
    assert detail.status == "error" and detail.reason == expected


@pytest.mark.parametrize("output", [
    "?   example/domain [no test files]\nok   example/api 0.01s",
    "running 0 tests\ntest result: ok. 0 passed\nrunning 2 tests\ntest result: ok. 2 passed",
    "Ran 4 tests in 0.03s\nOK (skipped=3)",
    "Tests run: 0, Failures: 0\nTests run: 3, Failures: 0",
    "1 passed, 3 skipped in 0.09s",
])
def test_mixed_suites_preserve_real_passes(output: str) -> None:
    """部分模块为空时保留 output 中其他模块已执行的通过事实。"""
    raw = _map_result({"stdout": output, "exit_code": 0, "cleanup_status": "complete"}, 10)
    raw.code_before = raw.code_after = "e" * 64
    assert classify_public(raw).status == "passed"
