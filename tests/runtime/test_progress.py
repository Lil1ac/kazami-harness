"""覆盖真实模型回执暴露的预算错位、重复探索和过期补丁，测试不请求外部模型。"""

import asyncio
import json
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent_harness.evaluation.repository import RepositoryExecutor
from agent_harness.evaluation.reproduction import RepositoryDelivery, digest_bytes
from agent_harness.providers.base import ToolCall
from agent_harness.runtime.progress import Progress, Remaining, check_closeout
from agent_harness.runtime.runner import AgentStopped, run_task
from agent_harness.storage.runs import RunStore
from tests.tools.test_tool_workflow import _call, _manifest, _reply, _transport


def budget(tools=32, turns=40, seconds=1000, ratio=.20):
    """指定剩余 tools 工具数、turns 轮数、seconds 秒数和 ratio 占用比例，返回开发协议的预算快照。"""
    return Remaining(tools, turns, seconds, ratio, 40, 1200)


def action(progress, command):
    """把命令 command 的成功回执交给 progress；无磁盘写入，不真的执行命令。"""
    progress.observe(ToolCall("id", "run_command", json.dumps({"argv": [command]})),
                     {"ok": True, "data": {"exit_code": 0, "stdout": command}})


@pytest.mark.parametrize(("operations", "reason"), [
    (["a"] * 3, "repeated_tool"),
    (["a", "b"] * 3, "cycle"),
    ([str(i) for i in range(8)], "stalled"),
])
def test_no_evidence_and_repeated_tools(operations, reason):
    """operations 含重复、循环和不同命令三类信号，核对 reason 及相同风险不反复注入历史。"""
    progress = Progress()
    for command in operations:
        action(progress, command)
    assert progress.decide(budget()) == reason
    assert progress.decide(budget()) is None
    for index in range(12):
        progress.observe(ToolCall(str(index), "read_file", "{}"),
                         {"ok": True, "data": {"content": "x", "path": f"file{index}"}})
    assert not progress.stagnant and progress.decide(budget()) is None


def test_exploration_feedback_depends_on_tool_count():
    """按真实工具次数进入三个阶段；已修改的候选可继续验证，反复停滞才保留成果退出。"""
    progress = Progress(candidate="empty")
    events = []
    for i in range(1, 37):
        action(progress, str(i))
        remaining = budget(tools=40-i)
        if progress.should_scan(remaining):
            progress.scanned_at = i  # 此场景的每次采样都确认没有差异。
        reason = progress.decide(remaining)
        if reason:
            events.append((i, reason))
        if progress.close:
            break
    assert events == [(8, "stalled"), (20, "no_candidate"), (30, "narrow_scope"), (34, "no_progress")]
    assert progress.phase == "blocked"
    active = Progress(candidate="source", stagnant=30)
    assert active.decide(budget(tools=4, turns=19)) == "tool_reserve"
    assert active.close is None
    assert active.decide(budget(tools=0, turns=19)) == "tool_reserve"
    assert active.close and active.phase == "blocked"


@pytest.mark.parametrize(("remaining", "reason"), [
    (budget(turns=2), "model_reserve"), (budget(seconds=50), "time_reserve"),
    (budget(ratio=.94), "context_reserve"), (budget(tools=4), "tool_reserve"),
])
def test_first_budget_to_run_low(remaining, reason):
    """任一 remaining 资源先到预留线时返回 reason，余量未耗尽时仍可验证或修改。"""
    progress = Progress(candidate="source")
    assert progress.decide(remaining) == reason and progress.close is None


@pytest.mark.parametrize(("remaining", "reason", "stop"), [
    (budget(tools=3, turns=23, seconds=8), "time_reserve", "time_reserve"),
    (budget(tools=0, turns=2, seconds=800), "tool_reserve", "max_tool_calls"),
    (budget(tools=3, turns=2, ratio=1), "context_reserve", "context_reserve"),
    (budget(tools=4, turns=1), "model_reserve", "max_model_turns"),
])
def test_terminal_resource_overrides_early_warning(remaining, reason, stop):
    """用重叠余量 remaining 核对调度原因 reason 与真实未完成终态 stop，软预警不能抢占停止原因。"""
    progress = Progress(candidate="source")
    assert progress.decide(remaining) == progress.close == reason
    session = SimpleNamespace(progress=progress, context=SimpleNamespace(result=SimpleNamespace()))
    with pytest.raises(AgentStopped) as error:
        asyncio.run(check_closeout(session, "未完成"))
    assert error.value.status == "limit_exceeded" and error.value.reason == stop


@pytest.mark.parametrize(("outcome", "state", "closed"), [
    ("written", "source", None), ("failed_write", "source", None),
    ("unavailable", "unknown", None), ("empty", "empty", "no_progress"),
])
def test_rescan_before_stopping_after_last_command(tmp_path, outcome, state, closed):
    """在 tmp_path 重现第 28 次采样后第 34 个命令写入。按 outcome 核对候选状态 state 和收尾原因 closed。"""
    work = tmp_path / "work"
    work.mkdir()
    progress = Progress(calls=28, scanned_at=28, candidate="empty", stagnant=28, last_notice={"stalled", "no_candidate"})
    for i in range(29, 34):
        progress.observe(ToolCall(str(i), "read_file", "{}"), {"ok": False, "error": {"code": "file_not_found"}})
        progress.decide(budget(tools=40-i))
    assert "narrow_scope" in progress.last_notice and progress.scanned_at == 28

    # 命令先创建文件再失败时仍然有副作用。以真实目录内容生成本次差异路径，不依赖在线镜像。
    body = "pass"
    if outcome in {"written", "failed_write"}:
        body = "from pathlib import Path; Path('candidate.py').write_text('changed')"
    if outcome == "failed_write":
        body += "; raise SystemExit(1)"
    argv = [sys.executable, "-B", "-c", body]
    command = subprocess.run(argv, cwd=work, timeout=10)
    progress.observe(ToolCall("last", "run_command", json.dumps({"argv": argv})),
                     {"ok": command.returncode == 0, "data": {"exit_code": command.returncode}})
    remaining = budget(tools=6)
    assert progress.calls == 34 and progress.should_scan(remaining)
    assert progress.decide(remaining) is None  # 缺少第 34 次的核对，不能直接根据第 28 次采样终止。
    paths = "".join(p.name + "\0" for p in work.iterdir())
    env = Mock()
    env.patch = AsyncMock(side_effect=OSError("scan unavailable") if outcome == "unavailable" else None, return_value=paths)
    executor = RepositoryExecutor(env, work, tmp_path / "runs", _manifest(work).config)
    executor.delivery = RepositoryDelivery(env, work, tmp_path / "delivery")
    asyncio.run(executor.progress_feedback(progress, remaining))
    assert env.patch.await_count == 1 and env.patch.await_args.kwargs["names_only"]
    assert progress.candidate == state and progress.scanned_at == 34
    assert progress.decide(remaining) == progress.close == closed


def test_progress_observes_the_same_shortened_page_as_the_model(tmp_path):
    """在 tmp_path 用不同读取上限读同一页。核对真实文件、已持久化回执、发送投影及停滞提醒。"""
    (tmp_path / "sample.txt").write_text("中文" * 3000, encoding="utf8")
    manifest = _manifest(tmp_path)
    manifest.config.context.compression = "hybrid"
    manifest.config.context.inline_tool_bytes = 1024
    replies = [_reply(_call(f"p{i}", "read_file", {"path": "sample.txt", "max_bytes": 2000 + i * 500}))
               for i in range(9)]
    requests = []
    root = tmp_path / "runs"
    result = asyncio.run(run_task(manifest, root, "offline",
                                  transport=_transport([*replies, _reply(answer="只读完成")], requests))).result
    events = RunStore.read(root, str(manifest.run_id)).events
    pages = [e.payload["result"]["data"] for e in events if e.type == "tool_result"]
    first = json.loads(requests[1]["messages"][-1]["content"])["data"]
    assert result.execution_status == "completed" and len(pages) == 9
    assert all(page == first for page in pages) and 0 < first["bytes_read"] < 2000
    assert [e.payload["stagnant_calls"] for e in events if e.type == "agent_progress"
            and e.payload["reason"] == "stalled"] == [8]


def run_repository(tmp_path, replies, *, limit=40, verified=False, changed=False, comparison=None):
    """用 tmp_path 及 replies 运行离线仓库任务，返回结果、请求和事件。

    limit 为工具总额；verified 设置初始已验证候选，changed 模拟答复期间补丁变化，
    comparison 为公开对照状态，None 表示没有执行额外公开验证。
    """
    work, root = tmp_path / "workspace", tmp_path / "runs"
    work.mkdir()
    (work / "example.py").write_text("sample")
    manifest = _manifest(work, max_tool_calls=limit)
    env = Mock()
    env.patch = AsyncMock(return_value="")
    executor = RepositoryExecutor(env, work, root, manifest.config)
    delivery = executor.delivery = RepositoryDelivery(env, work, tmp_path / "delivery")
    if verified:
        patch = "diff --git a/example.py b/example.py\n--- a/example.py\n+++ b/example.py\n@@ -1 +1 @@\n-old\n+new\n"
        env.patch.side_effect = [patch, patch.replace("+new", "+stale") if changed else patch]
        delivery.selected = ("example.py",)
        delivery.fact = {"status": "verified", "patch_sha256": digest_bytes(patch.encode()),
                         "selected": list(delivery.selected), "preview": patch, "baseline": {"status": "failed"}}
        if comparison:
            delivery.fact["comparison"] = {"status": comparison}
    requests = []
    # 与评测引擎保持一致。关闭普通进度策略时，仓库独立的入口核验和缩批仍然生效。
    outcome = asyncio.run(run_task(manifest, root, "offline", executor=executor, local_progress_enabled=False,
                                  transport=_transport(replies, requests)))
    return outcome.result, requests, RunStore.read(root, str(manifest.run_id)).events


def read(identifier):
    """由 identifier 生成只读工具请求，便于核对是否被宿主真正执行。"""
    return _call(identifier, "read_file", {"path": "example.py"})


def test_replan_whole_batch_once(tmp_path):
    """在 tmp_path 超出额度时第一批无副作用地退回、第二批正常执行，末轮禁用工具并保留未完成。"""
    result, requests, events = run_repository(tmp_path, [
        _reply(read("a"), read("b")), _reply(read("c")), _reply(answer="没有足够证据。")], limit=1)
    assert result.execution_status == "limit_exceeded" and result.stop_reason == "max_tool_calls"
    assert result.tool_calls == 1 and "没有足够证据" in result.final_answer
    assert len(requests) == 3 and not requests[-1].get("tools")
    assert [e.payload["call_id"] for e in events if e.type == "tool_started"] == ["c"]
    assert [e.payload["call_id"] for e in events if e.type == "tool_result"] == ["a", "b", "c"]
    assert [e.payload["reason"] for e in events if e.type == "agent_progress"] == ["batch_too_large", "tool_reserve"]


def test_second_overflow_is_terminal(tmp_path):
    """在 tmp_path 连续两次超额时直接停止，四条工具均有跳过回执且不消耗工具次数。"""
    result, requests, events = run_repository(tmp_path, [
        _reply(read("a"), read("b")), _reply(read("c"), read("d"))], limit=1)
    assert result.stop_reason == "max_tool_calls" and not result.tool_calls and len(requests) == 2
    assert len([e for e in events if e.type == "tool_result"]) == 4


def test_model_cannot_declare_its_own_delivery(tmp_path):
    """在 tmp_path 缺少有效入口回执时，两次自称完成只能保留未完成的答复。"""
    result, requests, _ = run_repository(tmp_path, [_reply(answer="完成"), _reply(answer="完成")])
    assert len(requests) == 2 and result.stop_reason == "entry_unverified"
    assert result.execution_status == "failed" and "未完成交付" in result.final_answer


@pytest.mark.parametrize("changed", [False, True])
def test_verified_closeout_rechecks_identity(tmp_path, changed):
    """从 tmp_path 发起已验证收尾；changed 时答复过程中换掉补丁，必须保留不成功结论。"""
    result, requests, events = run_repository(tmp_path, [
        _reply(read("a")), _reply(answer="完成入口验证。")], verified=True, changed=changed)
    assert len(requests) == 2 and not requests[-1].get("tools")
    assert result.stop_reason == ("candidate_changed" if changed else "final_answer")
    assert any(e.type == "agent_progress" and e.payload["reason"] == "verified" for e in events)


@pytest.mark.parametrize("comparison", ["regression", "inconclusive"])
def test_risky_comparison_does_not_force_close(tmp_path, comparison):
    """在 tmp_path 设置有风险的 comparison，确认后续仍保留工具以便纠正。"""
    result, requests, events = run_repository(tmp_path, [
        _reply(read("a")), _reply(read("b"), read("c"), read("d")), _reply(read("e"), read("f"), read("g"))],
        verified=True, comparison=comparison, limit=3)
    assert result.stop_reason == "max_tool_calls"
    assert requests[1].get("tools") and not any(
        e.type == "agent_progress" and e.payload["reason"] == "verified" for e in events)


@pytest.mark.parametrize("status", ["partial", "ready"])
def test_local_work_uses_verified_write_handoff(tmp_path, status):
    """普通可编辑任务在 tmp_path 用完工具后只接收带 status 的答复，不注入仓库专用命令。"""
    manifest = _manifest(tmp_path, max_tool_calls=1)
    requests = []
    replies = [_reply(_call("a", "write_file", {"path": "artifact.py", "content": "data"})),
               _reply(answer=json.dumps({"status": status, "answer": "已写文件，未运行测试。"}))]
    result = asyncio.run(run_task(manifest, tmp_path / "runs", "offline",
                                  transport=_transport(replies, requests))).result
    assert result.execution_status == ("completed" if status == "ready" else "limit_exceeded")
    assert "未运行测试" in result.final_answer
    assert not requests[1].get("tools")
    assert "harness-deliver" not in json.dumps(requests)


def test_offline_control_preserves_the_model_tools_on_last_turn(tmp_path):
    """在 tmp_path 显式关闭日常提醒，验证未配置根收尾的离线对照保留末轮工具和原始历史。"""
    manifest = _manifest(tmp_path, max_model_turns=2)
    requests, root = [], tmp_path / "runs"
    replies = [_reply(_call("a", "write_file", {"path": "artifact.py", "content": "data"})),
               _reply(answer="已写文件。")]
    result = asyncio.run(run_task(manifest, root, "offline", local_progress_enabled=False,
                                  transport=_transport(replies, requests))).result
    assert result.execution_status == "completed" and requests[-1].get("tools")
    assert requests[-1]["messages"][-1]["role"] == "tool"
    assert not any(e.type in {"agent_progress", "budget_handoff_started"}
                   for e in RunStore.read(root, str(manifest.run_id)).events)
