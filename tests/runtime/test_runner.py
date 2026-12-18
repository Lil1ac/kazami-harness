"""使用真实适配器与 MockTransport 验证模型—工具闭环，全程不联网。"""

from tests.helpers.streaming import model_stream_response

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from agent_harness.config import ConfigurationError
from agent_harness.schemas import RunConfig, RunLimits, RunManifest, TaskSpec
from tests.helpers.models import configured_run
from agent_harness.runtime.runner import exit_code, run_task
from agent_harness.storage.runs import RunStore, StorageError


SECRET = "dummy-key-never-persist"


def manifest(workspace: Path, **limits) -> RunManifest:
    """创建带固定文件分析任务的运行清单，并允许覆盖预算以触发控制边界。"""
    return RunManifest(
        run_id=uuid4(), task=TaskSpec(prompt="读取 app.log，统计 ERROR 类型。", workspace=workspace),
        config=configured_run(limits=RunLimits(**limits)),
    )


def call(identifier: str, name: str = "read_file", arguments: str = '{"path":"app.log"}') -> dict:
    """构造供应商格式的工具调用，便于组合正常、非法或未知工具批次。"""
    return {"id": identifier, "type": "function", "function": {"name": name, "arguments": arguments}}


def response(*calls: dict, content: str | None = None, usage: bool = True) -> dict:
    """构造工具调用或最终文本响应，并可选择省略用量字段。"""
    message = {"role": "assistant", "content": content, "reasoning_content": ""}
    if calls:
        message["tool_calls"] = list(calls)
    data = {
        "id": "response-test", "model": "deepseek-flash-test", "system_fingerprint": "fp-test",
        "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if calls else "stop"}],
    }
    if usage:
        data["usage"] = {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}
    return data


def run_script(value: RunManifest, root: Path, replies: list[dict | int]):
    """按预置响应序列运行真实模型适配器，返回运行结果、捕获请求和历史记录。"""
    requests = []

    def handler(request: httpx.Request):
        """依次消费预置响应，整数模拟 HTTP 错误码，字典模拟成功响应。"""
        requests.append(json.loads(request.content))
        item = replies[len(requests) - 1]
        return httpx.Response(item, json={"error": SECRET}) if isinstance(item, int) else model_stream_response(200, json=item)

    outcome = asyncio.run(run_task(value, root, SECRET, transport=httpx.MockTransport(handler)))
    return outcome, requests, RunStore.read(root, str(value.run_id))


def test_file_read_round_trip_persists_answer_and_can_show(tmp_path: Path):
    """验证读取文件后继续回答的完整闭环、消息配对、计数、落盘和凭据保护。"""
    (tmp_path / "app.log").write_text("ERROR timeout\nERROR timeout\nERROR database\n", encoding="utf-8")
    value = manifest(tmp_path)
    outcome, requests, history = run_script(value, tmp_path / "records", [response(call("call-1")), response(content="timeout 2 次，database 1 次。")])
    assert outcome.result.execution_status == "completed"
    assert outcome.result.validation_status == "unverified"
    assert outcome.result.final_answer == "timeout 2 次，database 1 次。"
    assert exit_code(outcome.result) == 3
    assert (outcome.result.model_turns, outcome.result.http_attempts, outcome.result.tool_calls) == (2, 2, 1)
    assert outcome.result.usage.total_tokens == 16
    assert outcome.result.usage_complete is True
    assert requests[1]["messages"][-2]["tool_calls"][0]["id"] == "call-1"
    result_message = requests[1]["messages"][-1]
    assert result_message["tool_call_id"] == "call-1"
    assert "ERROR database" in json.loads(result_message["content"])["data"]["content"]
    assert history.result == outcome.result
    assert history.interrupted is False
    assert outcome.event_count == len(history.events)
    assert [event.type for event in history.events].count("run_finished") == 1
    for file in outcome.run_dir.iterdir():
        assert SECRET not in file.read_text(encoding="utf-8")


def test_batch_pairs_unknown_and_invalid_calls_before_next_request(tmp_path: Path):
    """验证未知工具、非法 JSON 和文件错误都有配对结果，再发送下一轮请求。"""
    calls = [call("one", "unknown"), call("two", arguments="{"), call("three", arguments='{"path":"missing"}')]
    outcome, requests, history = run_script(manifest(tmp_path), tmp_path / "records", [response(*calls), response(content="未能读取文件。")])
    tools = requests[1]["messages"][-3:]
    assert [item["tool_call_id"] for item in tools] == ["one", "two", "three"]
    assert [json.loads(item["content"])["error"]["code"] for item in tools] == ["unknown_tool", "invalid_arguments", "file_not_found"]
    assert outcome.result.tool_calls == 3
    assert len([event for event in history.events if event.type == "tool_result"]) == 3


def test_entire_batch_is_skipped_if_tool_budget_insufficient(tmp_path: Path):
    """验证剩余额度不足时整批不执行，为每个调用记录跳过原因并终止。"""
    outcome, requests, history = run_script(manifest(tmp_path, max_tool_calls=1), tmp_path / "records", [response(call("one"), call("two"))])
    assert outcome.result.execution_status == "limit_exceeded"
    assert outcome.result.stop_reason == "max_tool_calls"
    assert outcome.result.tool_calls == 0
    assert len(requests) == 1
    assert not any(event.type == "tool_started" for event in history.events)
    skipped = [event.payload["result"]["error"]["code"] for event in history.events if event.type == "tool_result"]
    assert skipped == ["skipped_limit", "skipped_limit"]


def test_model_turn_limit_keeps_last_real_tool_result(tmp_path: Path):
    """验证模型轮次耗尽后保留已经执行的工具结果，且不额外发请求。"""
    (tmp_path / "app.log").write_text("ERROR one", encoding="utf-8")
    outcome, requests, history = run_script(manifest(tmp_path, max_model_turns=1), tmp_path / "records", [response(call("one"))])
    assert outcome.result.stop_reason == "max_model_turns"
    assert outcome.result.execution_status == "limit_exceeded"
    assert outcome.result.tool_calls == 1
    assert len(requests) == 1
    assert next(event for event in history.events if event.type == "tool_result").payload["result"]["ok"] is True


def test_http_retry_does_not_repeat_executed_tool(tmp_path: Path):
    """验证 HTTP 重试仅重发模型请求，不重复工具动作，并将用量标为不完整。"""
    (tmp_path / "app.log").write_text("ERROR one", encoding="utf-8")
    outcome, requests, history = run_script(manifest(tmp_path), tmp_path / "records", [response(call("one")), 503, response(content="one 1 次。")])
    assert (outcome.result.model_turns, outcome.result.http_attempts, outcome.result.tool_calls) == (2, 3, 1)
    assert requests[1] == requests[2]
    assert outcome.result.usage_complete is False
    assert len([event for event in history.events if event.type == "tool_started"]) == 1


def test_missing_usage_is_explicitly_incomplete(tmp_path: Path):
    """验证正常回答缺少用量时仍可完成，但必须明确用量不完整。"""
    outcome, _, _ = run_script(manifest(tmp_path), tmp_path / "records", [response(content="回答", usage=False)])
    assert outcome.result.execution_status == "completed"
    assert outcome.result.usage_complete is False
    assert outcome.result.usage.total_tokens == 0


@pytest.mark.parametrize("usage,complete,total", [
    ({"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}, True, 8),
    (None, False, 0), ({"prompt_tokens": 5}, False, 0), ({"total_tokens": -1}, False, 0),
])
def test_truncated_response_counts_usage_without_executing_tools(tmp_path, usage, complete, total):
    """验证截断响应usage完整/缺失/非法各边界；返回失败但保留可信计数，不执行其中看似完整的写工具。"""
    payload = response(call("write", "write_file", '{"path":"must-not-exist","content":"bad"}'))
    payload["choices"][0]["finish_reason"] = "length"
    payload["usage"] = usage
    outcome, requests, history = run_script(manifest(tmp_path), tmp_path / "records", [payload])
    assert outcome.result.execution_status == "failed"
    assert outcome.result.stop_reason == ("model_protocol_error" if usage == {"total_tokens": -1} else "model_output_truncated")
    assert outcome.result.usage_complete is complete and outcome.result.usage.total_tokens == total
    assert outcome.result.tool_calls == 0 and len(requests) == 1
    assert not (tmp_path / "must-not-exist").exists()
    assert not any(event.type == "tool_started" for event in history.events)
    assert history.result.usage == outcome.result.usage
    responses = [event for event in history.events if event.type == "model_response"]
    assert sum((event.payload.get("usage") or {}).get("total_tokens", 0) for event in responses) == total


def test_truncated_usage_does_not_hide_earlier_unknown_usage(tmp_path):
    """前一轮用量缺失不能被后一轮截断但完整的计数覆盖，已知消耗仍累计一次。"""
    (tmp_path / "app.log").write_text("hello", encoding="utf-8")
    truncated = response(content="unfinished")
    truncated["choices"][0]["finish_reason"] = "length"
    outcome, _, _ = run_script(manifest(tmp_path), tmp_path / "records", [response(call("read"), usage=False), truncated])
    assert outcome.result.usage.total_tokens == 8 and not outcome.result.usage_complete


def test_rejected_summary_usage_reaches_child_and_parent_ledger(tmp_path):
    """摘要失败的有效用量须计入子/父总预算各一次，事件保留summary用途而不生成执行工具。"""
    from types import SimpleNamespace
    from agent_harness.providers.base import ModelError
    from agent_harness.runtime.model_gateway import request_model
    from agent_harness.schemas import RunResult
    child = RunResult(run_id=uuid4(), execution_status="running", usage_complete=True)
    parent = RunResult(run_id=uuid4(), execution_status="running", usage_complete=True)
    events = []

    def consume(kind):
        """按kind扣除一次逻辑模型额度；本测试只接受model并更新子运行计数。"""
        assert kind == "model"
        child.model_turns += 1

    def emit(kind, payload):
        """保存kind/payload审计事件到本地列表，返回None，不写外部数据。"""
        events.append((kind, payload))

    class TruncatedSummary:
        """提供已校验用量但拒绝摘要正文的离线客户端。"""
        async def complete(self, messages, tools):
            """模拟messages/tools对应摘要截断，抛携带8个token的异常，不返回可执行响应。"""
            raise ModelError("model_output_truncated", "截断", usage={"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}, response_model="fixture")

    context = SimpleNamespace(result=child, budget_parent=SimpleNamespace(result=parent),
                              manifest=manifest(tmp_path), consume=consume, emit=emit, model_request_guard=None, deadline=float("inf"))
    with pytest.raises(ModelError) as error:
        asyncio.run(request_model(context, TruncatedSummary(), [], [], "summary"))
    assert error.value.usage_accounted
    assert child.usage.total_tokens == parent.usage.total_tokens == 8
    assert child.usage_complete and parent.usage_complete
    assert events[-1][0] == "model_response" and events[-1][1]["purpose"] == "summary"
    assert events[0][1]["remaining_tools"] is None and not events[0][1]["guidance_applied"]


@pytest.mark.parametrize("kind", ["run", "model"])
def test_request_timeout_persists_exactly_one_terminal_event(tmp_path: Path, kind: str):
    """验证总运行和单轮模型超时都保存唯一终态，并返回超时退出码。"""
    value = manifest(tmp_path, run_timeout_seconds=0.02 if kind == "run" else 3.0, model_turn_timeout_seconds=0.02 if kind == "model" else 3.0)

    async def handler(request):
        """延迟响应超过配置预算，供总超时与单轮超时用例复用。"""
        await asyncio.sleep(5)
        return model_stream_response(200, json=response(content="不应到达"))

    outcome = asyncio.run(run_task(value, tmp_path / "records", SECRET, transport=httpx.MockTransport(handler)))
    assert outcome.result.execution_status == "timed_out"
    assert outcome.result.stop_reason == ("run_timeout" if kind == "run" else "model_timeout")
    assert exit_code(outcome.result) == 124
    history = RunStore.read(tmp_path / "records", str(value.run_id))
    assert [event.type for event in history.events].count("run_finished") == 1
    assert history.interrupted is False


def test_cancellation_during_http_is_saved_and_not_retried(tmp_path: Path):
    """验证网络等待中取消会保存取消结果，且不会发起重试。"""
    value = manifest(tmp_path)
    attempts = []

    async def scenario():
        """等请求已进入处理器后取消运行任务，使取消时机确定且可重复。"""
        entered = asyncio.Event()

        async def handler(request):
            """记录请求并通知已进入等待，再阻塞到外层任务取消。"""
            attempts.append(request)
            entered.set()
            await asyncio.sleep(5)
            return model_stream_response(200, json=response(content="不应到达"))

        running = asyncio.create_task(run_task(value, tmp_path / "records", SECRET, transport=httpx.MockTransport(handler)))
        await entered.wait()
        running.cancel()
        return await running

    outcome = asyncio.run(scenario())
    assert outcome.result.execution_status == "cancelled"
    assert exit_code(outcome.result) == 130
    assert len(attempts) == 1
    assert RunStore.read(tmp_path / "records", str(value.run_id)).result == outcome.result


def test_storage_failure_stops_before_file_execution(tmp_path: Path, monkeypatch):
    """验证工具开始事件落盘失败后立即停止，不执行文件操作或伪造终态。"""
    value = manifest(tmp_path)
    original = RunStore.append

    def failing_append(self, event_type, payload=None):
        """仅在写 tool_started 事件时模拟磁盘故障，其他事件沿用真实存储实现。"""
        if event_type == "tool_started":
            raise StorageError("模拟磁盘故障")
        return original(self, event_type, payload)

    monkeypatch.setattr(RunStore, "append", failing_append)
    with pytest.raises(StorageError):
        run_script(value, tmp_path / "records", [response(call("one"))])
    history = RunStore.read(tmp_path / "records", str(value.run_id))
    assert history.interrupted is True
    assert history.result is None
    assert not any(event.type == "tool_result" for event in history.events)


def test_duplicate_provider_call_id_never_executes_file(tmp_path: Path):
    """验证供应商返回重复调用 ID 时协议失败，任何文件工具都不会启动。"""
    outcome, _, history = run_script(manifest(tmp_path), tmp_path / "records", [response(call("same"), call("same"))])
    assert outcome.result.execution_status == "failed"
    assert not any(event.type == "tool_started" for event in history.events)


@pytest.mark.parametrize("key", ["", "dummy\nsecret", "中文密钥"])
def test_bad_credentials_fail_before_creating_records(tmp_path: Path, key: str):
    """验证缺失或非法密钥在创建运行目录之前被拒绝。"""
    with pytest.raises(ConfigurationError):
        asyncio.run(run_task(manifest(tmp_path), tmp_path / "records", key))
    assert not (tmp_path / "records").exists()


def test_cancellation_inside_tool_pairs_remaining_batch_and_stops_http(tmp_path: Path):
    """验证工具执行中取消后补齐同批结果，不启动下一工具或下一轮请求。"""
    value = manifest(tmp_path)
    requests = []

    async def scenario():
        """在首个工具进入等待后取消运行，返回终态及实际执行次数。"""
        entered = asyncio.Event()

        class WaitingExecutor:
            """可观察调用次数并主动等待的替身工具，用于精确触发执行期间取消。"""
            definitions = []
            calls = 0

            async def execute(self, name, arguments_json):
                """登记调用并发出已进入信号，随后等待外层取消，不产生文件副作用。"""
                self.calls += 1
                entered.set()
                await asyncio.sleep(5)
                return {"ok": True}

        executor = WaitingExecutor()

        def handler(request):
            """返回包含两个调用的固定批次，并记录是否误发了后续模型请求。"""
            requests.append(request)
            return model_stream_response(200, json=response(call("one"), call("two")))

        task = asyncio.create_task(run_task(value, tmp_path / "records", SECRET, transport=httpx.MockTransport(handler), executor=executor))
        await entered.wait()
        task.cancel()
        return await task, executor.calls

    outcome, executed = asyncio.run(scenario())
    history = RunStore.read(tmp_path / "records", str(value.run_id))
    assert outcome.result.execution_status == "cancelled"
    assert executed == len(requests) == 1
    results = [event.payload for event in history.events if event.type == "tool_result"]
    assert [item["call_id"] for item in results] == ["one", "two"]
    assert [item["result"]["error"]["code"] for item in results] == ["tool_cancelled", "skipped_cancelled"]
    assert [event.type for event in history.events].count("run_finished") == 1


def test_internal_tool_fault_pairs_batch_without_echoing_exception(tmp_path: Path):
    """验证工具内部异常后补齐当前批次结果，保存失败终态且不泄露异常正文。"""
    value = manifest(tmp_path)

    class BrokenExecutor:
        """每次执行都抛出内部异常的替身工具，用于验证宿主错误收尾。"""
        definitions = []

        async def execute(self, name, arguments_json):
            """抛出包含敏感标记的异常，检查日志是否只保存受控错误码。"""
            raise RuntimeError(SECRET)

    def handler(request):
        """返回两个工具调用，使测试同时覆盖当前失败和剩余调用被跳过的结果。"""
        return model_stream_response(200, json=response(call("one"), call("two")))

    outcome = asyncio.run(run_task(value, tmp_path / "records", SECRET, transport=httpx.MockTransport(handler), executor=BrokenExecutor()))
    history = RunStore.read(tmp_path / "records", str(value.run_id))
    assert outcome.result.execution_status == "failed"
    assert outcome.result.stop_reason == "tool_internal_error"
    errors = [event.payload["result"]["error"]["code"] for event in history.events if event.type == "tool_result"]
    assert errors == ["tool_internal_error", "skipped_error"]
    assert SECRET not in (outcome.run_dir / "events.jsonl").read_text(encoding="utf-8")


def strategy_manifest(root, strategy, *, frozen=None, limit=8):
    """在 root 构造隔离工单，绑定 strategy、可选的旧摘要 frozen 和工具数 limit，返回真实运行清单。"""
    from agent_harness.guidance import Strategy, digest
    from agent_harness.schemas import GuidanceStamp, IssueSnapshot
    from tests.helpers.permissions import trusted_config

    workspace = root / "project"
    workspace.mkdir()
    cfg = trusted_config(limits=RunLimits(max_tool_calls=limit), tools=["read_file", "write_file", "search_files"])
    issue = IssueSnapshot(id=uuid4(), revision=1, description="显示异常", actual="转义", expected="中文",
                          criteria=[{"id": "a", "text": "直接显示中文"}], commands={}, timeout_seconds=5.0,
                          environment_digest="test")
    policy = Strategy.model_validate(strategy)
    task = TaskSpec(prompt="修正显示", workspace=workspace, issue=issue,
                    guidance=GuidanceStamp(strategy=policy, digest=frozen or digest(policy)))
    return RunManifest(run_id=uuid4(), task=task, config=cfg)


@pytest.mark.parametrize(("event", "limit", "expected"), [
    ("after_write", 6, True), ("after_write", 8, False), ("lookup_failed", 6, True),
])
def test_strategy_observes_previous_receipts(tmp_path, event, limit, expected):
    """在 tmp_path 改变触发事件 event 和上限 limit，按 expected 断言只有一条真实执行请求携带提示。"""
    policy = dict(trigger=dict(event=event, remaining_tools=5), steps=[dict(action="hint", text="先确认改动范围")])
    value = strategy_manifest(tmp_path, policy, limit=limit)
    first = call("read") if event == "lookup_failed" else call(
        "write", "write_file", json.dumps({"path": "app.log", "content": "ok"}),
    )
    outcome, requests, history = run_script(value, tmp_path / "records", [
        response(first), response(call("read-again")), response(content="核对完成。"),
    ])
    assert outcome.result.execution_status == "completed" and len(requests) == 3
    assert ["先确认改动范围" in str(req) for req in requests] == [False, expected, False]
    starts = [e.payload for e in history.events if e.type == "model_request_started"]
    assert [item["guidance_applied"] for item in starts] == [False, expected, False]
    assert [item["remaining_tools"] for item in starts] == [limit, limit - 1, limit - 2]


def test_strategy_steps_enforce_one_readonly_turn(tmp_path):
    """在 tmp_path 让模型无视只读范围，核对整批无副作用、下一轮权限恢复及摘要仅在指定轮出现。"""
    value = strategy_manifest(tmp_path, dict(
        trigger=dict(event="after_write"),
        steps=[dict(action="review_changes", text="核对写入清单"), dict(action="read_only", text="仅读取相关行")],
    ))

    def write(name):
        """构造写入 name 文件的请求，便于逐项核对实际副作用。"""
        return call(name, "write_file", json.dumps(dict(path=name, content="ok")))

    outcome, requests, history = run_script(value, tmp_path / "records", [
        response(write("app.log")), response(call("read")), response(call("blocked"), write("denied.txt")),
        response(write("allowed.txt")), response(content="完成"),
    ])
    assert outcome.result.execution_status == "completed"
    assert (value.task.workspace / "allowed.txt").is_file() and not (value.task.workspace / "denied.txt").exists()
    assert [e.payload["call_id"] for e in history.events if e.type == "tool_started"] == ["app.log", "read", "allowed.txt"]
    assert "最近写入路径" in str(requests[1]) and "app.log" in str(requests[1]["messages"][-1])
    assert "写入清单" not in str(requests[2]) and "仅读取相关行" not in str(requests[3])
    assert ["write_file" in str(req["tools"]) for req in requests] == [True, True, False, True, True]
    assert [e.payload["step"] for e in history.events if e.type == "issue_guidance"] == [1, 2]


@pytest.mark.parametrize("cause", ["over_budget", "version_changed", "tool_unavailable"])
def test_strategy_does_not_break_original_request(tmp_path, cause):
    """在 tmp_path 模拟 cause 引起的步骤跳过，主任务原样发出且不多耗请求。"""
    text = "测试建议" * 90
    action = "search_only" if cause == "tool_unavailable" else "hint"
    policy = dict(trigger=dict(event="start"), steps=[dict(action=action, text=text)])
    value = strategy_manifest(tmp_path, policy, frozen="a" * 64 if cause == "version_changed" else None)
    if cause == "over_budget":
        # 先测量未干预请求，再把上限设在两者之间，避免假定工具定义和系统提示的长度。
        neutral = value.model_copy(deep=True, update={"run_id": uuid4()})
        neutral.task.guidance = None
        _, _, events = run_script(neutral, tmp_path / "base", [response(content="已核对。")])
        size = next(e.payload["input_bytes"] for e in events.events if e.type == "context_checked")
        value.config.context.max_input_bytes = size + 100
    if cause == "tool_unavailable":
        value.config.tools = ["read_file"]
    result, requests, history = run_script(value, tmp_path / "records", [response(content="已核对。")])
    assert result.result.execution_status == "completed"
    assert len(requests) == 1 and text not in str(requests[0])
    assert [e.payload["status"] for e in history.events if e.type == "issue_guidance"] == [cause]
    assert not any(e.payload["guidance_applied"] for e in history.events if e.type == "model_request_started")
