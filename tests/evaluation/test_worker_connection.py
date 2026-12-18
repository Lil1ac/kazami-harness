"""验证冻结对照的免费检查、传输阶段记录和暂停边界。"""

import asyncio
import importlib
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest


@pytest.fixture
def launcher(monkeypatch):
    """将仓库专用入口加入测试导入路径，返回调度模块；monkeypatch 在用例结束时还原。"""
    path = Path(__file__).resolve().parents[2] / "evals/repository-recovery"
    monkeypatch.syspath_prepend(str(path))
    return importlib.import_module("run")


@pytest.mark.parametrize("status,ready", [(401, True), (200, False), (302, False), (429, False)])
def test_probe_is_only_anonymous_empty_request(launcher, status, ready):
    """模拟 status 响应，验证只发送匿名空对象，且仅预期的认证拒绝表示链路就绪。"""
    def respond(request):
        """检查 request 的身份、路径和正文，再返回固定状态，禁止隐式跟随跳转。"""
        assert request.method == "POST" and str(request.url) == launcher.NETWORK_ENDPOINT
        assert request.content == b"{}"
        assert not {"cookie", "authorization", "x-api-key"}.intersection(request.headers)
        return httpx.Response(status, headers={"Location": "https://invalid.invalid"})

    result = asyncio.run(launcher.check_connection(launcher.NETWORK_ENDPOINT, httpx.MockTransport(respond)))
    assert result["ready"] is ready and result["http_status"] == status


def test_tls_failure_blocks_admission(launcher, tmp_path):
    """在 tmp_path 注入 TLS 中断；检查持久回执可定位握手层且正式账本与槽位都未创建。"""
    async def reset(request):
        """向请求级追踪回调传入握手失败，再模拟外层客户端的 ConnectError。"""
        error = ConnectionResetError(10054, "sensitive-transport-detail")
        await request.extensions["trace"]("connection.start_tls.failed", {"exception": error})
        raise httpx.ConnectError("sensitive-url") from error

    result = asyncio.run(launcher.check_connection(launcher.NETWORK_ENDPOINT, httpx.MockTransport(reset)))
    with pytest.raises(RuntimeError, match="TLS"):
        launcher.require_connection(result, tmp_path / "diagnosis" / "sample.json")
    record = json.loads((tmp_path / "diagnosis/sample.json").read_bytes())
    assert record["stage"] == "TLS" and record["errors"][-1]["errno"] == 10054
    assert "sensitive" not in str(record)
    assert not (tmp_path / "ledger.json").exists() and not (tmp_path / "slots").exists()


def test_pause_precedes_any_campaign_or_worker_setup(launcher, tmp_path, monkeypatch):
    """在 tmp_path 放置暂停标记，验证直接发起 worker 和整轮调度都会在准备或发单前停止。"""
    monkeypatch.setattr(launcher, "DATA", tmp_path)
    (tmp_path / "pause.json").write_text("{}")
    prepare = Mock(side_effect=AssertionError("暂停期间不应准备工作区"))
    monkeypatch.setattr(launcher, "materialize", prepare)
    launcher.campaign()
    asyncio.run(launcher.worker("live", "unused", "candidate"))
    prepare.assert_not_called()
    assert list(tmp_path.iterdir()) == [tmp_path / "pause.json"]


@pytest.mark.parametrize("arm", ["baseline", "candidate", "mini"])
def test_failed_worker_probe_never_creates_a_paid_slot(launcher, tmp_path, monkeypatch, arm):
    """用 tmp_path 代替实验数据目录，检查 arm 的正式入口遇到 TLS 故障时先于计费退出。"""
    import agent_harness
    from agent_harness.evaluation import campaign_budget

    case = "local"
    record = tmp_path / "cases" / case / "record.json"
    record.parent.mkdir(parents=True)
    record.write_text("{}")
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"cases": [{"instance_id": case, "record_sha256": launcher.sha(record)}]}))
    monkeypatch.setattr(launcher, "PLAN", plan)
    monkeypatch.setattr(launcher, "DATA", tmp_path)
    monkeypatch.setattr(launcher.sys, "path", list(launcher.sys.path))
    version = "baseline" if arm == "baseline" else "candidate"
    monkeypatch.setattr(agent_harness, "__file__", str(tmp_path / "versions" / version / "src/agent_harness/__init__.py"))
    budget = Mock(side_effect=AssertionError("握手失败后不应打开账本"))
    monkeypatch.setattr(campaign_budget, "CampaignBudget", budget)
    monkeypatch.setattr(launcher, "approved_proxy", lambda: "http://127.0.0.1:8888")  # 测试只构造传输，探测本身被替换。
    probe = AsyncMock(return_value={"ready": False, "stage": "TLS"})
    monkeypatch.setattr(launcher, "check_connection", probe)
    with pytest.raises(RuntimeError, match="TLS"):
        asyncio.run(launcher.worker("live", case, arm))
    assert len(list((tmp_path / "connection-checks" / case / arm).glob("*.json"))) == 1
    assert not (tmp_path / "slots").exists() and not (tmp_path / "ledger.json").exists()
    probe.assert_awaited_once()
    assert probe.await_args.args[0] == launcher.NETWORK_ENDPOINT
    assert isinstance(probe.await_args.args[1], httpx.AsyncHTTPTransport)
    assert json.loads((tmp_path / "pause.json").read_bytes())["arm"] == arm
    budget.assert_not_called()


def test_model_connection_reset_pauses_without_retry(launcher, tmp_path, monkeypatch):
    """用临时账本目录模拟代理握手断开，检查真实传输适配器只尝试一次并留下全局暂停。"""
    monkeypatch.setattr(launcher, "DATA", tmp_path)
    failed = AsyncMock(side_effect=httpx.ConnectError("reset"))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", failed)

    async def send_once():
        """用一次空模拟请求触发连接重置，退出传输上下文时回收连接池。"""
        async with launcher.PaidProxyTransport("http://127.0.0.1:8888", "local", "mini") as transport:
            await transport.handle_async_request(httpx.Request("POST", launcher.NETWORK_ENDPOINT))

    with pytest.raises(httpx.ConnectError):
        asyncio.run(send_once())
    failed.assert_awaited_once()
    pause = json.loads((tmp_path / "pause.json").read_bytes())
    assert (pause["case"], pause["arm"], pause["reason"]) == ("local", "mini", "ConnectError")
    assert not pause["resume_authorized"]


@pytest.mark.parametrize("broken", [False, True])
def test_worker_probe_detects_missing_thread_wakeup(launcher, monkeypatch, broken):
    """在隔离循环模拟本机唤醒通知丢失，检查免费探测能结束并与正常的线程回调区分。"""
    async def measure():
        """broken 时仅屏蔽测试循环的线程通知，保留定时器；返回探测回执。"""
        if broken:
            monkeypatch.setattr(asyncio.get_running_loop(), "_write_to_self", lambda: None)
        return await launcher.worker_wake_probe()

    assert asyncio.run(measure())["ready"] is (not broken)


@pytest.mark.skipif(sys.platform != "win32", reason="验证 Windows IOCP 工作进程")
def test_worker_takes_snapshot_completion_after_wakeup_loss(launcher, monkeypatch):
    """模拟线程唤醒写入丢失，修复后的宿主必须及时取到冻结 Runner 快照线程的返回值。"""
    import time
    from agent_harness.runtime.runner import _file_operation

    async def snapshot():
        """保留真实线程和 shield 等待；两秒保护定时器用于让回归失败可有界退出。"""
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "_write_to_self", lambda: None)
        started = loop.time()
        await asyncio.wait_for(_file_operation(time.sleep, .1), 2)
        return loop.time() - started

    assert launcher.run_worker(snapshot()) < 1.5


def test_one_interrupted_hold_preserves_cap_and_blocks_next_unknown(launcher, tmp_path):
    """在临时目录恢复一笔明确批准的预留，确认同一上限及下一笔未知阻断仍然生效。"""
    from agent_harness.evaluation.campaign_budget import atomic_json, receipt_sha256
    from interrupted_budget import ResumedCampaignBudget

    path = tmp_path / "ledger.json"
    options = {"total_limit": 800_000_000_000, "total_calls": 10, "phases": {"formal": (800_000_000_000, 10)}}
    budget = ResumedCampaignBudget(path, "freeze", **options)
    budget.bind("formal", {}, lambda: None)
    budget.authorize("old", 1, "execution")
    budget.settle("old", 1, None, None, "operator_interrupted")
    row, = budget.state["requests"]
    hold = row["reserved_usd_picos"]
    decision = tmp_path / "operator-resume/decision.json"
    atomic_json(decision, {"protocol_sha256":"freeze", "closed_request_sha256":receipt_sha256(row),
                           "hold_picos":hold, "run_id":"old", "turn":1})
    budget.state.update(stop_reason=None, operator_hold={"run_id":"old", "turn":1, "decision_sha256":launcher.sha(decision)})
    budget.save()
    restored = ResumedCampaignBudget(path, "freeze", **options)
    restored.bind("formal", {}, lambda: None)
    assert restored.blocking_reason() is None and restored.state["reserved_usd_picos"] == hold
    restored.authorize("new", 1, "execution")
    restored.settle("new", 1, None, None, "model_transport")
    assert restored.blocking_reason() and restored.has_pending_request()
    assert restored.state["reserved_usd_picos"] == 2 * hold and restored.state["limit_usd_picos"] == options["total_limit"]
