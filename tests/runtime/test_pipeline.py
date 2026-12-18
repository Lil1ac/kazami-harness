"""通过常规 Runner 入口证明新增策略只需注册，且宿主约束仍会执行。"""

from pathlib import Path
from contextlib import asynccontextmanager
import asyncio

import pytest

from agent_harness.composition import resolve, use_plugins
from agent_harness.kernel import Plugin
from agent_harness.providers.base import ModelResponse
from agent_harness.runtime import assembly
from agent_harness.runtime.contributions import runtime_plugin
from agent_harness.runtime.pipeline import Pipeline, Proceed, Replan, Stage
from agent_harness.runtime.session import Session
from agent_harness.storage.sessions import history_messages
from tests.runtime.test_auto_repair import repair_manifest
from tests.runtime.test_runner import call, manifest, response, run_script


def test_register_input_and_completion_without_changing_loop(tmp_path: Path) -> None:
    """在 tmp_path 注册两项策略，检查输入、候选重决策、真实验收与事件顺序；不修改 Loop。"""
    context_text = "[宿主示例] 本项目用 UTF-8 交付。"
    retry_text = "[宿主示例] 请补充交付摘要。"

    async def add_context(session: Session) -> Proceed:
        """将固定上下文补入 session 首次输入并保存，后续轮次继续使用原历史。"""
        if session.context.result.model_turns == 0:
            session.append({"role": "user", "content": context_text}, "pipeline_feedback")
        return Proceed()

    async def check_candidate(session: Session) -> Proceed | Replan:
        """对 session 的初次答复请求补充；已补充时允许宿主继续独立验收。"""
        return Replan(retry_text) if session.context.result.model_turns == 1 else Proceed()

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "answer.txt").write_text("good", encoding="utf-8")
    input_step = assembly.component("test.input", Stage.INPUT, add_context, before=("interaction.receive",), writes=("messages",))
    completion_step = assembly.component("test.completion", Stage.BEFORE_FINISH, check_candidate,
                                         after=("hooks.stop",), reads=("candidate",))
    value = repair_manifest(workspace, enabled=False)
    plugin = runtime_plugin("test.extension", stages=(input_step, completion_step))
    value.config.plugins.enable = [plugin.id]
    with use_plugins(plugin):
        outcome, requests, history = run_script(value, tmp_path / "records",
                                                [response(content="候选答复"), response(content="补充后的交付")])
    assert outcome.result.final_answer == "补充后的交付"
    assert outcome.result.validation_status == "passed"
    assert len(outcome.result.verification_attempts) == 1
    assert requests[0]["messages"][-1]["content"] == context_text
    assert requests[1]["messages"][-1]["content"] == retry_text
    assert history_messages(history)[-2]["content"] == retry_text
    traces = [item for event in history.events if event.type == "pipeline_stage" for item in event.payload["components"]]
    assert any(item["name"] == "test.input" and item["source"] == plugin.id for item in traces)
    assert [item["outcome"] for item in traces if item["name"] == "test.completion"] == ["replan", "proceed"]
    assert [item["outcome"] for item in traces if item["name"] == "completion.verification"] == ["proceed"]


def test_final_input_budget_remeasures_extended_projection(tmp_path: Path) -> None:
    """在 tmp_path 模拟组件改变投影却保留旧计量，网关在发送前按实际请求拒绝。"""
    async def enlarge_projection(session: Session) -> Proceed:
        """向 session 的已计量消息追加超限正文，模拟可变输入被扩展后沿用旧统计。"""
        assert session.turn.input is not None
        session.turn.input.messages.append({"role": "user", "content": "x" * (2 * 1024 * 1024)})
        return Proceed()

    entry = assembly.component("test.oversized", Stage.INPUT, enlarge_projection, after=(assembly.HANDOFF.name,),
                               reads=("input",), writes=("input",))
    plugin = runtime_plugin("test.oversized", stages=(entry,))
    value = manifest(tmp_path)
    value.config.plugins.enable = [plugin.id]
    with use_plugins(plugin):
        outcome, requests, _ = run_script(value, tmp_path / "records", [])
    assert outcome.result.stop_reason == "max_model_input_bytes"
    assert not requests and outcome.result.model_turns == 0


def test_assembly_rejects_missing_check_wrong_order_and_workspace_after_verify(tmp_path: Path) -> None:
    """检查必需验收、投影读写顺序和验收后禁写规则，装配阶段拒绝错误。"""
    compiled = resolve(manifest(tmp_path).config).pipelines["root"]
    entries = [step for group in compiled.stages.values() for step in group]
    with pytest.raises(ValueError, match="缺少必需"):
        Pipeline(tuple(item for item in entries if item is not assembly.ROOT_CHECK), assembly.REQUIRED, "root", compiled.owners)
    with pytest.raises(ValueError, match="顺序或读写"):
        Pipeline((assembly.COMPRESS, *(item for item in entries if item is not assembly.COMPRESS)), assembly.REQUIRED, "root", compiled.owners)
    invalid = assembly.component("test.write_late", Stage.AFTER_FINISH, assembly.BOUNDARY.run, writes=("workspace",))
    with pytest.raises(ValueError, match="顺序或读写"):
        Pipeline((*entries, invalid), assembly.REQUIRED, "root", compiled.owners)


def test_replaced_loop_still_runs_host_verification(tmp_path: Path) -> None:
    """替换 Loop 并关闭可选领域，验证真实验收仍运行，模型和停用领域都未被调用。"""
    workspace = tmp_path / "project"
    workspace.mkdir()
    (workspace / "answer.txt").write_text("good", encoding="utf-8")
    value = repair_manifest(workspace, enabled=False)
    value.config.plugins.profile = "minimal"
    value.config.plugins.disable = ["runtime.loop"]
    value.config.plugins.enable = ["test.loop"]
    value.config.tools = ["read_file"]

    async def candidate(driver):
        """在剩余预算内提交直接候选；不访问原始客户端或执行器，交回宿主独立验收。"""
        assert driver.remaining_model_turns > 0
        with pytest.raises(RuntimeError, match="所属调度协程"):
            await asyncio.create_task(driver.request())
        return "候选"

    with use_plugins(runtime_plugin("test.loop", services={"agent.loop": candidate})):
        outcome, requests, history = run_script(value, tmp_path / "records", [])
    assert not requests
    assert outcome.result.final_answer == "候选" and outcome.result.validation_status == "passed"
    kinds = {event.type for event in history.events}
    assert "verification_result" in kinds and "memory_prepared" not in kinds and "hooks_prepared" not in kinds
    assert not any(name.startswith("team.") for names in history.manifest.composition["roles"]["root"].values() for name in names)
    assert "tasks_snapshot" not in kinds


@pytest.mark.parametrize("rollback_failure", [False, True])
def test_agent_activation_failure_releases_owned_resources(tmp_path: Path, rollback_failure: bool) -> None:
    """注入初始化故障并逆序回收资源；rollback_failure 为真时还必须保留待核对的清理状态。"""
    order = []

    @asynccontextmanager
    async def run_resource(context):
        """为根 context 登记打开、关闭，以验证外层资源最后退出。"""
        order.append("run.open")
        try:
            yield
        finally:
            order.append("run.close")

    @asynccontextmanager
    async def agent_resource(context):
        """在 context 的执行段取得一项资源，退出时记录释放事实。"""
        order.append("agent.open")
        try:
            yield
        finally:
            order.append("agent.close")
            if rollback_failure:
                raise RuntimeError("模拟回滚失败")

    @asynccontextmanager
    async def broken(context):
        """用 context 模拟第二项段资源在激活期间失败，确保此前注册得到回滚。"""
        if context is not None:
            raise RuntimeError("初始化失败")
        yield

    def setup(ctx, config):
        """向 ctx 注册一次 Run 资源和两项 Agent 资源，空 config 不改变行为。"""
        ctx.effect("run", "test.outer", run_resource)
        ctx.effect("agent", "test.first", agent_resource)
        ctx.effect("agent", "test.broken", broken)

    value = manifest(tmp_path)
    plugin = Plugin("test.resources", "1", setup)
    value.config.plugins.enable = [plugin.id]
    with use_plugins(plugin):
        outcome, requests, _ = run_script(value, tmp_path / "records", [])
    assert outcome.result.execution_status == "failed" and not requests
    assert order == ["run.open", "agent.open", "agent.close", "run.close"]
    assert (outcome.result.cleanup_status == "incomplete") is rollback_failure


def test_registered_model_factory_is_used_and_closed(tmp_path: Path) -> None:
    """替换 model.factory，用正常 Runner 入口验证模型调用、计量、连接关闭和来源快照。"""
    calls = []

    class Adapter:
        """无需 HTTP 的模型实现；输出用于核对预算和记录。"""

        async def complete(self, messages, tools):
            """接收宿主投影的 messages/tools；返回带真实测试用量的单轮答复。"""
            assert messages and tools
            calls.append("request")
            return ModelResponse({"role": "assistant", "content": "替换模型完成"}, [], "stop", "fixture",
                                 usage={"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3})

    @asynccontextmanager
    async def adapter(config, api_key, **options):
        """由 Profile 取得 config 与凭据，打开测试适配器并在宿主退出时记录关闭。"""
        assert config.provider and api_key and options["on_attempt"] and options["on_delta"]
        calls.append("open")
        try:
            yield Adapter()
        finally:
            calls.append("close")

    plugin = runtime_plugin("fixture.model", services={"model.factory": adapter})
    value = manifest(tmp_path)
    value.config.plugins.disable = ["model.chat"]
    value.config.plugins.enable = [plugin.id]
    with use_plugins(plugin):
        outcome, requests, history = run_script(value, tmp_path / "records", [])
    assert not requests and calls == ["open", "request", "close"]
    assert (outcome.result.final_answer, outcome.result.model_turns, outcome.result.usage.total_tokens) == ("替换模型完成", 1, 3)
    assert history.manifest.composition["services"]["model.factory"] == plugin.id


def test_loop_cannot_skip_tool_receipts(tmp_path: Path) -> None:
    """错误实现的 Loop 收到工具调用后直接交付时，宿主补齐未执行回执并拒绝成功终态。"""
    async def abandon(driver):
        """读取真实离线模型返回的工具批，模拟调度策略遗漏执行。"""
        assert (await driver.request()).has_tools
        return "错误地声称已写入"

    plugin = runtime_plugin("test.abandon", services={"agent.loop": abandon})
    value = manifest(tmp_path)
    value.config.plugins.disable = ["runtime.loop"]
    value.config.plugins.enable = [plugin.id]
    pending = call("abandoned", "write_file", '{"path":"forbidden.txt","content":"bad"}')
    with use_plugins(plugin):
        outcome, _, history = run_script(value, tmp_path / "records", [response(pending)])
    assert outcome.result.stop_reason == "loop_unsettled_tools" and not (tmp_path / "forbidden.txt").exists()
    receipts = [event.payload for event in history.events if event.type == "tool_result"]
    assert len(receipts) == 1 and receipts[0]["result"]["error"]["code"] == "loop_unsettled_tools"
