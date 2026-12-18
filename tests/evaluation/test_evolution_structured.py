"""离线核验提议的线上请求形状、诊断脱敏、触发证据和停止边界。"""

import asyncio
import json

import httpx
import pytest

from agent_harness.evaluation.evolution.evidence import profile, record
from agent_harness.evaluation.evolution.generator import complete_proposal, inputs, messages_for, parse, retryable
from agent_harness.evaluation.evolution.models import Mutation
from agent_harness.evaluation.evolution.runner import rank_development
from agent_harness.providers.base import ModelResponse
from agent_harness.providers.chat import ChatCompletionsClient
from tests.helpers.evolution_fixture import mutation
from tests.helpers.models import configured_run
from tests.helpers.streaming import model_stream_response


@pytest.mark.parametrize(("address", "name", "structured"), [
    ("https://chat.ecnu.edu.cn/open/api/v1", "ecnu-plus", True),
    ("https://chat.ecnu.edu.cn/open/api/v1", "other-model", False),
    ("https://other.example.test/v1", "ecnu-plus", False),
])
def test_proposal_transport(address, name, structured):
    """在模拟流式服务上用 address、name 判断是否应发送 structured 约束，不更改普通执行请求。"""
    provider = dict(name="隔离测试", base_url=address, default_model=name, api_key_env="HARNESS_TEST_MODEL_KEY")
    cfg = configured_run(custom_providers={"custom-fixture": provider}, requested_model=name)
    bodies = []

    def respond(request):
        """截获测试 request，返回带有有效提议和计量的离线 SSE 流，真实网络不可达。"""
        bodies.append(json.loads(request.content))
        message = dict(role="assistant", content=json.dumps(mutation("复核修改")))
        return model_stream_response(200, json=dict(model=name, usage=dict(total_tokens=42),
                                                     choices=[dict(message=message, finish_reason="stop")]))

    async def exercise():
        """在同一客户端请求一次提议和两次普通对话，验证提议选项不会泄漏到后续请求。"""
        async with ChatCompletionsClient("test-only", cfg, transport=httpx.MockTransport(respond)) as client:
            messages = messages_for(cfg, {"generation": 1})
            response = await complete_proposal(client, messages)
            assert parse(response)[1] == dict(code="ok", fields=[])
            assert response.usage["total_tokens"] == 42
            await client.complete(messages, [])
            await client.complete(messages, [dict(type="function", function=dict(name="read_file"))])

    asyncio.run(exercise())
    proposal, ordinary, execution = bodies
    if structured:
        assert proposal.pop("response_format") == {"type": "json_schema", "json_schema": {
            "name": "mutation", "schema": Mutation.model_json_schema(),
        }}
    assert proposal == ordinary and "tools" not in proposal and "response_format" not in ordinary
    assert "response_format" not in execution and execution["tools"][0]["function"]["name"] == "read_file"


@pytest.mark.parametrize(("body", "finish", "code", "correct"), [
    ('{"x": 1, "x": 2}', "stop", "invalid_json", True),
    ('```json\n{}\n```', "stop", "invalid_json", True),
    ("{}{}", "stop", "invalid_json", True),
    ("x" * 12001, "stop", "too_long", True),
    (" ", "stop", "empty", False),
    ("{}", "length", "truncated", False),
    ("{}", "tool_calls", "tool_calls", False),
    ("{}", "content_filter", "incomplete", False),
])
def test_repair_only_format(body, finish, code, correct):
    """验证 body 和结束状态 finish 对应的受控 code 及允许纠错的标记 correct。"""
    proposal, diagnostic = parse(ModelResponse(dict(content=body), [], finish, "fixture"))
    assert proposal is None and diagnostic == dict(code=code, fields=[])
    assert retryable(diagnostic) is correct


def test_validation_paths_do_not_echo_messages():
    """字段名、值及校验异常都可能带原文，仅允许将宿主字段路径带入纠错。"""
    bad = mutation("保密字串")
    bad["strategy"]["steps"][0].update(action="保密字串", 保密字段="保密字串")
    bad["strategy"]["trigger"].update(count=True)
    proposal, diagnostic = parse(ModelResponse(dict(content=json.dumps(bad)), [], "stop", "fixture"))
    assert proposal is None and retryable(diagnostic)
    assert diagnostic == dict(code="invalid_schema",
                              fields=["strategy.steps.0", "strategy.steps.0.action", "strategy.trigger.count"])
    facts = {"generation": 1}
    correction = messages_for(configured_run(), facts, diagnostic)
    assert "保密" not in str(correction) and facts == {"generation": 1}
    assert json.loads(correction[-1]["content"]) == dict(facts, correction=diagnostic)


def test_evidence_uses_only_observable_opportunities():
    """用匿名失败簇验证工具分布、干预时机和既往回放覆盖，不向模型传入私有来源或轨迹。"""
    steps = [dict(event="model_request_started", purpose="execution", remaining_tools=3),
             dict(event="tool_result", name="read_file", ok=True, text="保密"),
             dict(event="tool_result", name="search_files", ok=True),
             dict(event="model_request_started", purpose="summary", remaining_tools=2),
             dict(event="model_request_started", purpose="execution", remaining_tools=1),
             dict(event="tool_result", name="保密", ok=True)]
    rows = [record(f"保密{i}", "独立检查失败", steps, family=f"保密族{i}", signals=dict(stop="max_tool_calls"))
            for i in (1, 2)]
    replay = dict(failed=2, failed_hits=1, other_hits=0, target_runs=2, target_hits=1)
    item = dict(best=0, plan=dict(baseline=None), rounds=[dict(
        number=1, status="discarded", proposal=None, reason="未提升", replay=dict(replay, details=["保密"]),
        feedback=dict(triggered=1, losses=1))])
    facts = inputs(item, rows, profile(rows))
    assert "保密" not in str(facts)
    assert facts["feedback"][0]["replay"] == replay and facts["feedback"][0]["results"]["losses"] == 1
    sample = facts["source"]["samples"][0]
    assert sample["pattern"]["representative"] and sample["pattern"]["families"] == 2
    assert sample["tool_counts"] == dict(read_file=1, search_files=1, other=1)
    assert sample["remaining_at_requests"] == [3, 1]
    assert sample["longest_lookup_streak"] == 2 and sample["tool_limit_reached"]


def test_patience_requires_actual_trigger():
    """只在真实开发配对触发且无改进时累计次数，未触发的代次既不增加也不重置计数。"""
    item = dict(plan=dict(config=dict(rounds=3, patience=2)), best=0, stale=0, rounds=[], stop=None)
    for triggered, expected in [(True, 1), (False, 1), (True, 2)]:
        item["rounds"].append({})
        candidate = dict(run_id="dev", truth=False, delivery=False, regression=True, calls=1, tokens=1)
        pair = dict(baseline=dict(candidate, run_id="baseline"), candidate=candidate, loss=False, triggered=triggered)
        result = dict(keep=False, reasons=[], pairs=[pair], totals={}, triggered=int(triggered), improved=0)
        rank_development(item, result, [dict(run="dev", reason="独立检查失败", events=[])])
        assert item["stale"] == expected and bool(item["stop"]) == (expected == 2)
    assert item["stage"] == "done" and "连续未提升" in item["stop"]
