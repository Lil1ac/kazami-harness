"""验证仓库根路径协议、无效复现纠正和两份隔离公开测试的保守归因。"""

import asyncio
import base64
import json
from unittest.mock import AsyncMock, Mock

import pytest

from agent_harness.evaluation.public_comparison import classify, public_observation, test_command as public_command
from agent_harness.evaluation.reproduction import (
    DEFAULT_SCRIPT, OBSERVATION_EXAMPLE, RepositoryDelivery, digest_bytes, observation, relative_file,
)
from agent_harness.evaluation.repository import RepositoryExecutor
from tests.tools.test_tool_workflow import _manifest


NODE = "tests/test_example.py::test_name"  # 公开的单条 pytest 节点，和隐藏评分材料无关。
FAIL = (f"{NODE} FAILED [100%]\nE       assert 'a' == 'b'\ntests/test_example.py:42: AssertionError\n"
        f"FAILED {NODE} - assert 'a' == 'b'\n")  # 单条失败含断言正文和异常位置。
PASS = f"{NODE} PASSED [100%]\n"  # 同一节点的成功输出。
PATCH = "diff --git a/src.py b/src.py\n--- a/src.py\n+++ b/src.py\n@@ -1 +1 @@\n-old\n+new\n"  # 已选源码补丁。


@pytest.mark.parametrize("path", ["../a.py", "/tmp/harness-repro.py", "/testbed/a.py", "a/../b.py",
                                   r"C:\outside.py", r"..\outside.py", ".git/config", ".", ""])
def test_deny_ambiguous_paths(path):
    """路径 path 非根目录相对普通文件时，要求一次给出可直接采用的脚本路径。"""
    with pytest.raises(ValueError, match=DEFAULT_SCRIPT):
        relative_file(path)
    assert relative_file("./nested/script.py") == "nested/script.py"


@pytest.mark.parametrize(("code", "log", "reason"), [
    (0, "SUMMARY\nAll tests passed - bug is fixed!", "observation_count"),
    (0, "All tests passed - bug not reproduced in this version", "observation_count"),
    (2, 'AppRegistryNotReady\nHARNESS_OBSERVATIONS {"操作":{"actual":"异常","expected":"结果"}}', "process_error"),
    (1, 'HARNESS_OBSERVATIONS {"操作":{"actual":1,"expected":1}}', "observation_exit"),
    (0, 'HARNESS_OBSERVATIONS {}', "observation_shape"),
    (0, 'HARNESS_OBSERVATIONS nope', "observation_json"),
])
def test_non_observations_have_a_repair(code, log, reason):
    """按历史无观察日志及错误形状检查退出码 code、日志 log 和纠正原因 reason，不接受普通成功文本。"""
    fact = observation({"exit_code": code}, log)
    assert fact["status"] == "error" and fact["reason"] == reason
    assert fact["next_action"]


@pytest.mark.parametrize(("actual", "code"), [("old", 1), ("new", 0)])
def test_observation_template(actual, code, capsys):
    """用实际值 actual 执行协议给出的收尾代码，通过 capsys 验证其退出码 code 和观察相符。"""
    with pytest.raises(SystemExit) as caught:
        exec(OBSERVATION_EXAMPLE.split("\n", 1)[1], {"actual": actual, "expected": "new"})
    assert caught.value.code == code
    fact = observation({"exit_code": code}, capsys.readouterr().out)
    assert fact["status"] == ("failed" if code else "passed")


def test_public_test_selector_stays_single():
    """只允许受控的仓库已有测试命令，不接受插件、越界、整文件及 shell 语句或错误仓库。"""
    for selector in ("../tests/test_x.py::test_a", "tests/test_x.py", "-p foo", NODE + "; echo", NODE + "[case]"):
        with pytest.raises(ValueError):
            public_command("pytest", selector, "repo/demo")
    with pytest.raises(ValueError):
        public_command("django", "app.tests.Case.test_a", "repo/demo")
    argv, path = public_command("django", "app.tests.Case.test_a", "django/django")
    assert argv[-1] == "app.tests.Case.test_a" and path == "tests/app/tests.py"


def test_failure_identity_must_match():
    """覆盖正常、修复、引入失败及不同位置或异常导致的不可归因情形。"""
    passed = public_observation("pytest", NODE, {"exit_code": 0}, PASS)
    failed = public_observation("pytest", NODE, {"exit_code": 1}, FAIL)
    assert classify(passed, passed)[0] == "passed"
    assert classify(failed, passed)[0] == "fixed"
    assert classify(passed, failed)[0] == "regression"
    assert classify(failed, failed)[0] == "preexisting"
    for output in (FAIL.replace(":42:", ":43:"), FAIL.replace("'a'", "'other'"), FAIL + PASS, "",
                   FAIL.replace("assert", "ValueError:"), FAIL.replace(NODE, "tests/test_z.py::test_z")):
        unknown = public_observation("pytest", NODE, {"exit_code": 1}, output)
        assert classify(failed, unknown)[0] == "inconclusive"
    expired = public_observation("pytest", NODE, {"exit_code": 1, "timed_out": True}, FAIL)
    assert classify(failed, expired)[0] == "inconclusive"


def test_django_test_failure():
    """Django 单条公开测试要求运行数量相符，收集错误不得归因为已有失败。"""
    label = "app.tests.Sample.test_ok"
    log = ('FAIL: test_ok (app.tests.Sample)\n  File "/testbed/tests/app/tests.py", line 8, in test_ok\n'
           'AssertionError: bad value\nRan 1 test in 0.01s\nFAILED (failures=1)\n')
    fail = public_observation("django", label, {"exit_code": 1}, log)
    assert fail["location"] == "/testbed/tests/app/tests.py:8"
    assert public_observation("django", label, {"exit_code": 1}, log.replace("FAIL:", "ERROR:"))["status"] == "unknown"
    assert public_observation("django", label, {"exit_code": 0},
                              "test_ok (app.tests.Sample) ... ok\nRan 1 test in 0.01s\nOK\n")["status"] == "passed"


def make_executor(tmp_path):
    """构建 tmp_path 下仅能运行模拟容器的仓库执行器，返回执行器和可核验调用参数的环境。"""
    work = tmp_path / "work"
    work.mkdir()
    config = _manifest(work).config
    env = Mock(directory=tmp_path, record={"repo": "demo/example", "base_commit": "base", "test_patch": "private"})
    env.public_self_test_metadata = None
    env.patch = AsyncMock(return_value=PATCH)
    env.command = AsyncMock(return_value={"exit_code": 0})
    executor = RepositoryExecutor(env, work, tmp_path / "runs", config)
    executor.permissions = Mock()
    executor.permissions.decision.return_value = "allow"
    executor.delivery = RepositoryDelivery(env, work, tmp_path / "proof")
    return executor, env


def test_repro_invalid_then_valid_and_delivered(tmp_path):
    """在 tmp_path 模拟缺少观察、真实复现及确认交付，断言每次回执内容冻结且复现脚本不进入补丁。"""
    executor, env = make_executor(tmp_path)
    env.container = AsyncMock(side_effect=[{"exit_code": c} for c in (0, 1, 0)])
    env.full_stdout.side_effect = [
        base64.b64encode(b"first"), "Tests passed!",
        base64.b64encode(b"corrected"), 'HARNESS_OBSERVATIONS {"op":{"actual":1,"expected":2}}',
        'HARNESS_OBSERVATIONS {"op":{"actual":2,"expected":2}}',
    ]

    async def exercise():
        """模拟模型按提示纠正脚本并选择实际交付文件，返回值为空。"""
        register = json.dumps({"argv": ["harness-reproduce"]})
        invalid = await executor.execute("run_command", register)
        assert not invalid["ok"] and invalid["error"]["code"] == "reproduction_error"
        assert "HARNESS_OBSERVATIONS" in invalid["error"]["message"]
        assert env.command.await_args.args[1][-1] == "/testbed/" + DEFAULT_SCRIPT
        red = await executor.execute("run_command", register)
        assert red["ok"] and red["data"]["baseline"]["status"] == "failed"
        bad = await executor.execute("run_command", json.dumps({"argv": ["harness-deliver", DEFAULT_SCRIPT]}))
        assert not bad["ok"] and not env.patch.await_count
        verified = await executor.execute("run_command", json.dumps({"argv": ["harness-deliver", "./src.py"]}))
        assert verified["ok"] and verified["data"]["status"] == "verified"
        assert red["data"]["status"] == "unverified"

    asyncio.run(exercise())


def test_clean_comparison_checks_permission_and_candidate(tmp_path):
    """核对 tmp_path 下两轮隔离挂载、公开测试授权和候选变化失效，拒绝将对照算成入口复现。"""
    executor, env = make_executor(tmp_path)
    delivery = executor.delivery
    delivery.selected = ("src.py",)
    delivery.fact = {"status": "verified", "patch_sha256": digest_bytes(PATCH.encode())}
    env.container = AsyncMock(side_effect=[{"exit_code": 1}, {"exit_code": 1}])
    env.full_stdout.side_effect = [FAIL, FAIL]
    command = json.dumps({"argv": ["harness-compare", "pytest", NODE]})

    async def exercise():
        """依次验证拒绝权限、干净对照、源码改变后不复用原结果。"""
        executor.permissions.decision.return_value = "deny"
        denied = await executor.execute("run_command", command)
        assert denied["error"]["code"] == "permission_denied" and not env.patch.await_count
        executor.permissions.decision.return_value = "allow"
        checked = await executor.execute("run_command", command)
        assert checked["ok"] and set(checked["data"]) == {"comparison"}
        assert checked["data"]["comparison"]["status"] == "preexisting"
        assert delivery.final(PATCH)["comparison"]["status"] == "preexisting"
        changed = PATCH.replace("+new", "+different")
        assert "comparison" not in delivery.final(changed)
        env.patch.return_value = changed
        assert not (await executor.execute("run_command", command))["ok"]

    asyncio.run(exercise())
    assert env.container.await_count == 2
    for call in env.container.await_args_list:
        argv, mounts, seconds = call.args
        assert 0 < seconds <= 30 and argv[-1] == NODE
        assert all("readonly" in item for item in mounts if item != "--mount")
        assert len(mounts) == 4 and "private" not in str(call) and "repro.py" not in str(mounts)
    proof = tmp_path / "proof" / "1-public"
    assert (proof / "baseline" / "candidate.patch").read_bytes() == b""
    assert (proof / "candidate" / "candidate.patch").read_bytes() == PATCH.encode()


def test_comparison_before_delivery_blocks_only_matching_patch(tmp_path):
    """在 tmp_path 先对照再交付，验证对照不直接选择文件，且其他公开测试通过无法覆盖同一补丁的回归。"""
    executor, env = make_executor(tmp_path)
    delivery = executor.delivery
    other = NODE.replace("::test_name", "::test_other")
    env.container = AsyncMock(side_effect=[{"exit_code": s} for s in (0, 1, 0, 0, 1, 0, 0)])
    env.full_stdout.side_effect = [
        PASS, FAIL, PASS.replace(NODE, other), PASS.replace(NODE, other), base64.b64encode(b"example"),
        'HARNESS_OBSERVATIONS {"obs":{"actual":1,"expected":2}}',
        'HARNESS_OBSERVATIONS {"obs":{"actual":2,"expected":2}}',
        'HARNESS_OBSERVATIONS {"obs":{"actual":2,"expected":2}}',
    ]

    async def exercise():
        """先检查两项公开测试再交付相同源码，确认更换补丁后旧结果失效。"""
        for selector in (NODE, other):
            argv = ["harness-compare", "pytest", selector, "src.py"]
            result = await executor.execute("run_command", json.dumps({"argv": argv}))
            assert result["ok"] == (selector == other)
            assert not delivery.selected
        submit = json.dumps({"argv": ["harness-deliver", "src.py"]})
        result = await executor.execute("run_command", submit)
        assert result["data"]["status"] == "verified"
        assert result["data"]["comparison"]["status"] == "regression"
        assert await executor.delivery_feedback()
        env.patch.return_value = PATCH.replace("+new", "+fixed")
        corrected = await executor.execute("run_command", submit)
        assert corrected["ok"] and "comparison" not in corrected["data"]
        assert await executor.delivery_feedback() is None

    asyncio.run(exercise())
