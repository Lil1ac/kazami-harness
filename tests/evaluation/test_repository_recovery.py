"""验证仓库执行器接入正常运行循环后的失败传播和交付证据失效条件。"""

import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent_harness.evaluation.repository import RepositoryCleanupError, RepositoryEnvironment, RepositoryEnvironmentError, RepositoryExecutor
from agent_harness.evaluation.mini import MiniBridge
from agent_harness.evaluation.engine import entry_request_counts
from agent_harness.evaluation.reproduction import RepositoryDelivery, entry_requirement, replay
from agent_harness.runtime.runner import AgentStopped, run_task
from tests.tools.test_tool_workflow import _call, _manifest, _reply, _transport


def test_repository_timeout_reaches_next_turn(tmp_path):
    """在 tmp_path 通过实际运行循环读取局部超时回执后继续调用工具并正常结束。"""
    work = tmp_path / "w"
    work.mkdir()
    manifest = _manifest(work, command_timeout_seconds=2)
    env = RepositoryEnvironment({}, tmp_path / "env", manifest.config, tmp_path)
    env.sessions[work.resolve()] = "trial"
    normal = {"exit_code": 0, "cleanup_status": "complete", "stdout": "trial\n"}
    logs = env.directory / "processes"
    logs.mkdir(parents=True)
    (logs / "stop").write_bytes(b"trial\n")
    (logs / "slow").write_bytes(b"partial\n" + b"x" * 3500 + b"last observed line\n")
    env.host = AsyncMock(side_effect=[
        {**normal, "exit_code": -1, "timed_out": True, "error_code": "command_timeout", "stdout": "partial", "stdout_ref": "artifacts/slow"},
        {**normal, "stdout": "tr", "stdout_ref": "artifacts/stop"}, normal, {**normal, "stdout": "continued"}])
    root = tmp_path / "runs"
    executor = RepositoryExecutor(env, work, root, manifest.config)
    requests = []
    replies = [_reply(_call("slow", "run_command", {"argv": ["sleep", "30"]})),
               _reply(_call("next", "run_command", {"argv": ["echo", "continued"]})), _reply(answer="完成")]
    result = asyncio.run(run_task(manifest, root, "offline", executor=executor, transport=_transport(replies, requests)))
    assert result.result.execution_status == "completed" and result.result.model_turns == 3
    observation = json.loads(requests[1]["messages"][-1]["content"])
    assert observation["error"]["code"] == "command_timeout" and observation["data"]["recovered"]
    assert observation["data"]["stdout"] == "partial" and observation["data"]["remaining_seconds"] > 0
    assert observation["data"]["output_tail"]["stdout"].endswith("last observed line\n")
    assert [call.args[0][1] for call in env.host.await_args_list] == ["exec", "stop", "start", "exec"]
    assert len({call.kwargs["deadline"] for call in env.host.await_args_list}) == 1


def test_last_regular_answer_checks_delivery_without_another_request(tmp_path):
    """最后一轮普通答复仍触发宿主核对，不为返回的反馈多发一个模型请求。"""
    tree = tmp_path / "work"
    tree.mkdir()
    manifest = _manifest(tree, max_model_turns=1)
    root = tmp_path / "r"
    executor = RepositoryExecutor(Mock(), tree, root, manifest.config)
    executor.delivery_feedback = AsyncMock(return_value="还有一项观察未验证")
    requests = []
    result = asyncio.run(run_task(manifest, root, "offline", executor=executor,
                                  transport=_transport([_reply(answer="提交现有结果")], requests)))
    assert result.result.execution_status == "completed" and len(requests) == 1
    executor.delivery_feedback.assert_awaited_once()


@pytest.mark.parametrize("expired", [True, False])
def test_uncertain_or_expired_session_stops(tmp_path, expired):
    """在 tmp_path 模拟过期或容器停止确认失败，断言不放行下一命令且清理原会话。"""
    env = RepositoryEnvironment({}, tmp_path / "e", _manifest(tmp_path).config, tmp_path)
    env.sessions[tmp_path.resolve()] = "trial"
    timeout = {"timed_out": True, "error_code": "command_timeout", "cleanup_status": "complete"}
    env.host = AsyncMock(side_effect=[timeout, {"exit_code": 1}, {"exit_code": 0}])

    async def run():
        """以当前单调时间构造 deadline，断言终止类型及容器清理事实。"""
        deadline = asyncio.get_running_loop().time() + (-1 if expired else 5)
        if expired:
            env.host.side_effect = TimeoutError()
            env.close_session = AsyncMock()
        with pytest.raises(TimeoutError if expired else RepositoryCleanupError):
            await env.command(tmp_path, ["-c", "sleep 60"], 2, deadline=deadline)
        if expired:
            env.close_session.assert_awaited_once_with(tmp_path)
            env.host.assert_not_awaited()
        else:
            assert tmp_path.resolve() not in env.sessions
            assert "start" not in [call.args[0][1] for call in env.host.await_args_list]

    asyncio.run(run())


@pytest.mark.parametrize(("failure", "reason"), [(TimeoutError(), "run_timeout"),
    (RepositoryCleanupError(), "cleanup_unconfirmed"), (RepositoryEnvironmentError(), "repository_environment_error")])
def test_mini_uses_shared_stop_reasons(tmp_path, failure, reason):
    """模拟仓库环境 failure，核验外部执行器向正式评测返回可区分的 reason，不追加请求。"""
    manifest = _manifest(tmp_path)
    env = Mock()
    env.command = AsyncMock(side_effect=failure)

    async def run():
        """在一个时钟下建立对照桥接并检查运行状态。"""
        mini = MiniBridge(manifest.config, env, tmp_path, str(manifest.run_id), None, None,
                          SimpleNamespace(config={"environment": {}}))
        with pytest.raises(AgentStopped) as stopped:
            await mini.command({"command": "echo test"})
        assert stopped.value.reason == reason and mini.result.tool_calls == 1
        assert mini.result.model_turns == 0

    asyncio.run(run())


def test_repro_identity_invalidates_candidate(tmp_path, monkeypatch):
    """在 tmp_path 重登同一字节复用基线，更换脚本后原候选及文件范围必须失效。"""
    env = Mock()
    env.command = AsyncMock(return_value={"exit_code": 0})
    env.full_stdout.side_effect = [base64.b64encode(s) for s in (b"first", b"first", b"second")]
    replay = AsyncMock(return_value={"status": "failed", "observations": {}})
    monkeypatch.setattr("agent_harness.evaluation.reproduction.replay", replay)
    delivery = RepositoryDelivery(env, tmp_path, tmp_path)

    async def run():
        """依次登记脚本并建立一个已验证候选，检查基线复用与新脚本失效规则。"""
        await delivery.register(2, "probe.py")
        delivery.fact.update(status="verified", patch_sha256="old")
        delivery.selected = ("src.py",)
        await delivery.register(2, "probe.py")
        assert delivery.selected == ("src.py",) and delivery.baseline_reuses == 1
        await delivery.register(2, "probe.py")
        assert not delivery.selected and "patch_sha256" not in delivery.fact
        assert replay.await_count == 2 and delivery.repro_paths == {"probe.py"}

    asyncio.run(run())
    assert entry_requirement("UserAdmin regression\nThe change form renders a broken widget", "django/django") == ("admin", "")


@pytest.mark.parametrize(("kind", "symbol"), [("api", "Figure.clear"), ("cli", "pytest")])
def test_observer_receives_original_target(tmp_path, kind, symbol):
    """在 tmp_path 验证 kind 的目标 symbol 从回放调用到输出筛选始终一致，挂载路径不能覆盖它。"""
    env = Mock(directory=tmp_path, record={"base_commit": "base"})
    env.container = AsyncMock(return_value={"exit_code": 0})
    row = {"symbol": symbol} if kind == "api" else {"command": [symbol]}
    env.full_stdout.return_value = 'HARNESS_OBSERVATIONS {"op":{"actual":1,"expected":1}}\nHARNESS_ENTRY_TRACE ' + json.dumps([row])
    fact = asyncio.run(replay(env, b"pass", "", tmp_path / "proof", 3, (kind, symbol)))
    assert env.container.await_args.args[0][-2:] == [kind, symbol]
    assert fact["observed_entries"] == [row]


def test_stage_requests_use_only_confirmed_receipts():
    """阶段计数以有效基线和已验候选为界；错误入口、摘要和重复登记不改变既有分段。"""
    request = SimpleNamespace(type="model_request_started", payload={"purpose": "execution"})

    def result(**data):
        """把 data 封装成正式仓库工具的完成事件，供首次证明的阶段切换使用。"""
        return SimpleNamespace(type="tool_result", payload={"name": "run_command", "result": {"ok": True, "data": data}})

    failed = {"status": "failed"}
    events = [request, result(baseline=failed, next_action="请请求页面"), request, result(baseline=failed),
              request, result(baseline=failed, status="verified", patch_sha256="sha"), request,
              SimpleNamespace(type="model_request_started", payload={"purpose": "summary"})]
    assert entry_request_counts(events) == {"before_baseline": 2, "before_verification": 1, "after_verification": 1}
