"""离线核对 ecnu-plus 时段费率、请求预留及跨协议接续，不读取真实研究目录。"""

import asyncio
from datetime import datetime
import importlib
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

import pytest

from agent_harness.evaluation.engine import fingerprint
from agent_harness.runtime.runner import AgentStopped

OLD = "1" * 64  # 已执行前两题时的合成协议摘要。
NEW = "2" * 64  # 从第三题开始使用的合成协议摘要。
USAGE = dict(prompt_tokens=100, prompt_tokens_details=dict(cached_tokens=70),
             completion_tokens=10, total_tokens=110)  # 70 命中、30 未命中、10 输出。
RESERVE = 512 * 1024 * 160 + 4096 * 640  # 峰时整窗输入及额外输出预留，单位为微点。


@pytest.fixture
def service(monkeypatch):
    """用 monkeypatch 隔离同名脚本和计费时钟，返回无密钥配置、预算及可控的北京时间。"""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "evals/evolution-v1"))
    names = ("journal", "service_meter", "prepare", "roster", "analysis")
    for name in names:
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.delenv("CHATECNU_API_KEY", raising=False)
    try:
        journal = importlib.import_module("journal")
        meter = importlib.import_module("service_meter")
        cfg = importlib.import_module("prepare").config()
        caps = SimpleNamespace(max_seconds=300, max_model_calls=10, max_known_tokens=10000,
                               max_cost_credits=100, max_cost_cents=None)
        clock = SimpleNamespace(local="22:00:00")  # 工作日默认谷时，各测试独立推进。

        def now(tz):
            """按测试设置的北京时间返回 tz 时区的模拟时刻，不依赖主机时钟。"""
            return datetime.fromisoformat(f"2026-12-15T{clock.local}+08:00").astimezone(tz)

        monkeypatch.setattr(meter, "datetime", SimpleNamespace(now=now, fromisoformat=datetime.fromisoformat))
        yield SimpleNamespace(journal=journal, meter=meter, cfg=cfg, caps=caps, clock=clock)
    finally:
        for name in names:
            sys.modules.pop(name, None)


@pytest.mark.parametrize("stamp, expected", [
    ("2026-12-14T23:59:59+00:00", "off_peak"),
    ("2026-12-15T00:00:00+00:00", "peak"),
    ("2026-12-15T21:59:59+08:00", "peak"),
    ("2026-12-15T22:00:00+08:00", "off_peak"),
    ("2026-12-19T12:00:00+08:00", "off_peak"),
    ("2026-12-20T12:00:00+08:00", "off_peak"),
])
def test_beijing_tariff(service, stamp, expected):
    """用 service 核对带时区的 stamp 对应 expected，包含跨日换算及周末。"""
    assert service.meter.period(datetime.fromisoformat(stamp)) == expected


def guard_for(service, prior=0):
    """为 service 创建单题门禁，prior 是此前已用微点，默认无历史费用，返回门禁和保存快照。"""
    batch = dict(active=dict(run_id="demo", strategy="A"), ledger=[], seconds=0, reason=None,
                 prior=dict(charge=prior))
    saves = []

    def save():
        """记录每次保存时的独立回执副本，防止结算覆盖先前预留状态。"""
        saves.append([dict(row) for row in batch["ledger"]])

    peak = service.meter.tariff(service.cfg)
    return service.meter.ServiceGuard(service.caps, batch, save, service.cfg, tariffs={"A": peak}), saves


@pytest.mark.parametrize("start, end, band, charge", [
    ("07:59:59", "08:00:00", "peak", 12320),
    ("21:59:59", "22:00:00", "peak", 12320),
    ("22:00:00", "22:00:01", "off_peak", 6160),
])
def test_reserve_then_settle(service, start, end, band, charge):
    """模拟 service 从 start 到 end 的请求，核对先预留、跨时段取高档及结算的 band 和微点 charge。"""
    guard, saves = guard_for(service)
    peak = guard.tariffs["A"]
    service.clock.local = start
    guard.authorize("demo", 1, "execution")
    pending = saves[-1][0]
    assert pending["reserve"] == RESERVE and pending["status"] == "reserved"
    assert pending["requested_at"] == f"2026-12-15T{start}+08:00"
    service.clock.local = end
    assert guard.settle("demo", 1, USAGE, "qwen4-35b-a3b") is None
    row = saves[-1][0]
    assert row["model"] == "qwen4-35b-a3b" and row["status"] == "settled"
    assert row["settled_at"] == f"2026-12-15T{end}+08:00" and row["period"] == band
    assert row["breakdown"] == dict(hit=70, miss=30, output=10, estimated=False)
    assert row["charge"] == charge and row["unit"] == "microcredits"
    assert guard.tariffs["A"] is peak and peak.reserve == RESERVE
    assert peak.rates == dict(prompt_cache_hit_tokens=16, prompt_cache_miss_tokens=160, completion_tokens=640)


def test_reserve_boundary_and_unknown_response(service):
    """验证 service 即使谷时也按峰时控制额度，余额少一微点拒发，未知回执名原样记录并阻断后续。"""
    prior = service.caps.max_cost_credits * 10**6 - RESERVE
    denied, _ = guard_for(service, prior + 1)
    with pytest.raises(AgentStopped):
        denied.authorize("demo", 1, "execution")
    assert not denied.records and denied.batch["reason"] == "batch_cost_limit"
    allowed, _ = guard_for(service, prior)
    allowed.authorize("demo", 1, "execution")
    assert allowed.settle("demo", 1, USAGE, "unknown-backend") == "response_model_mismatch"
    assert allowed.records[0]["model"] == "unknown-backend"
    with pytest.raises(AgentStopped):
        allowed.authorize("demo", 2, "execution")
    assert len(allowed.records) == 1


def test_ambiguous_billing(service):
    """检查 service 拒绝无时区时间与未知档位，缓存缺失按全未命中估算并明确标记。"""
    with pytest.raises(ValueError):
        service.meter.period(datetime(2026, 12, 15, 22))
    with pytest.raises(ValueError):
        service.meter.applied(service.meter.tariff(service.cfg), "invalid")
    guard, _ = guard_for(service)
    guard.authorize("demo", 1, "execution")
    usage = dict(prompt_tokens=100, completion_tokens=10, total_tokens=110)
    assert guard.settle("demo", 1, usage, "qwen4") is None
    assert guard.records[0]["breakdown"] == dict(hit=0, miss=100, output=10, estimated=True)
    assert guard.records[0]["charge"] == 11200


@pytest.fixture
def inherited(service, tmp_path):
    """用 service 在 tmp_path 合成两条旧协议已结算试次，返回仅对临时账本生效的接续入口。"""
    keys = ["demo-1", "demo-2", "demo-3"]
    calls = []

    async def execute(*, slot, strategy, budget):
        """仅为基线 slot 在 budget 内模拟一笔回执，strategy 必须为空，返回可核对的合成评分。"""
        assert strategy is None
        calls.append(slot["case_id"])
        run = slot["run_id"]
        budget.authorize(run, 1, "execution")
        assert budget.settle(run, 1, USAGE, "qwen4") is None
        return dict(trial=dict(**slot, valid=True, calls=1, tokens=110, cost=6160), record=dict(run=run))

    def progress(status, done, reason):
        """验证只有完成新试次才通知进度，status、done、reason 与已执行数量一致。"""
        assert (status, done, reason) == ("running", len(calls), None)

    def opened(protocol=NEW):
        """按 protocol 打开同一临时研究，默认使用接续协议，不提供提议模型。"""
        return service.journal.Journal(tmp_path, dict(dev=keys, test=[]), protocol, service.cfg,
                                       service.caps, execute, None, progress)

    def trial(book, key):
        """在 book 重放或执行题号 key 的 A 组基线，返回该槽位的账本条目。"""
        return asyncio.run(book.trial("baseline", "A", 0, key, "A", None))

    old = opened(OLD)
    previous = [trial(old, key) for key in keys[:2]]
    state = service.journal.checked(old.index)
    state.update(protocol=NEW, inherited=[OLD, OLD])
    service.journal.persist(old.index, state)
    return SimpleNamespace(keys=keys, calls=calls, previous=previous, opened=opened, trial=trial, index=old.index)


def test_replay_prefix_and_sign_next(service, inherited):
    """检查 inherited 只沿用前两题原身份，第三题由 service 新协议签发，再次重放不计费。"""
    s = inherited
    book = s.opened()
    assert [s.trial(book, key) for key in s.keys[:2]] == s.previous
    assert s.calls == s.keys[:2]
    last = s.trial(book, s.keys[2])
    assert s.calls == s.keys
    for i, entry in enumerate(book.entries):
        protocol = OLD if i < 2 else NEW
        identity = fingerprint([protocol, "baseline", "A", 0, s.keys[i], "A", None])
        assert entry["identity"] == identity and entry["slot"]["run_id"] == str(uuid5(NAMESPACE_URL, identity))
    replay = s.opened()
    assert [s.trial(replay, key) for key in s.keys] == [*s.previous, last]
    totals = service.journal.usage(book.root, replay.state)
    assert s.calls == s.keys and (totals["calls"], totals["tokens"], totals["microcredits"]) == (3, 330, 18480)


def test_reject_overlong_prefix(service, inherited):
    """将 inherited 的接续数量篡改至超出两题原账本，service 必须在新签发前停止。"""
    state = service.journal.checked(inherited.index)
    state["inherited"].append(OLD)
    service.journal.persist(inherited.index, state)
    with pytest.raises(ValueError):
        inherited.opened()
    assert inherited.calls == inherited.keys[:2]
