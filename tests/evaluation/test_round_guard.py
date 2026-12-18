"""用隔离仓库与合成模型响应验证开发代保护规则，不启动 Docker 或真实模型。"""

import asyncio
from copy import deepcopy
import importlib
import json
import sys
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from agent_harness.evaluation import engine
from agent_harness.guidance import Strategy
from tests.evaluation.test_evolution_workload import OfflineRepository, register, workload as protocol_worker


class ProtectedRepository(OfflineRepository):
    """让离线评分器仍给出通过，但候选碰到已有的官方检查，验证任何分数都不得进入比较器。"""

    async def patch(self, path, output):
        """把 path 对应的合成受保护补丁写入 output，返回实际送评的相同文本。"""
        assert path in self.sessions
        text = ("diff --git a/tests/hidden.py b/tests/hidden.py\nindex 100..200 100644\n"
                "--- a/tests/hidden.py\n+++ b/tests/hidden.py\n@@ -1 +1,2 @@\n existing\n+new_case\n")
        output.write_text(text, encoding="utf-8", newline="\n")
        return text


@pytest.fixture
def guarded(protocol_worker, monkeypatch):
    """复用 protocol_worker 的临时题单与存储，替换模型及镜像边界，返回可按组执行的工厂。"""
    worker = protocol_worker
    prep, r = worker.prep, worker.r
    plan = register(r)
    monkeypatch.delenv("CHATECNU_API_KEY", raising=False)
    monkeypatch.delitem(sys.modules, "service_meter", raising=False)
    meter = importlib.import_module("service_meter")
    # 容量和镜像检查只针对临时目录与内存中的模拟镜像。
    monkeypatch.setattr(prep, "capacity", lambda: None)
    monkeypatch.setattr(prep, "image_id", lambda key: ProtectedRepository.image)
    monkeypatch.setattr(engine, "RepositoryEnvironment", ProtectedRepository)
    task = engine.run_task
    sent = []  # 仅保存模型请求次数与所选模型，用于确认复核没有补发。

    async def respond(request):
        """为 request 返回固定的原始模型名、带缓存计量和合法流式正文，禁止私有评分数据外发。"""
        payload = json.loads(request.content)
        assert "hidden.py" not in str(payload)
        sent.append(payload["model"])
        frame = dict(model="qwen4", choices=[dict(index=0, delta=dict(role="assistant", content="完成"),
                                                finish_reason="stop")],
                     usage=dict(prompt_tokens=20, completion_tokens=3, total_tokens=23,
                                prompt_tokens_details=dict(cached_tokens=4)))
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              text="data: " + json.dumps(frame) + "\n\ndata: [DONE]\n\n")

    async def offline(*args, **kwargs):
        """用内存传输替代 args、kwargs 对应的真实发送，保留计量、策略和报告执行路径。"""
        kwargs["transport"] = httpx.MockTransport(respond)
        return await task(*args, **kwargs)

    monkeypatch.setattr(engine, "run_task", offline)

    def run(split="dev", arm="candidate"):
        """执行 split 的首题和 arm 分组，返回试次、证据位置与内存账本。共享基线和留出违规应抛错。"""
        key = plan[split][0]
        bound = prep.check(key)
        slot = dict(run_id=str(uuid4()), strategy=arm, repeat=0, case_id=key)
        cfg = prep.config()
        caps = SimpleNamespace(max_seconds=300, max_model_calls=3, max_known_tokens=2000,
                               max_cost_credits=1000, max_cost_cents=None)
        # 合成 Guard 只维护隔离测试的内存账本，真实发送已由 MockTransport 接管。
        guard = meter.ServiceGuard(caps, dict(active=slot, ledger=[], seconds=0, reason=None), lambda: None,
                                   cfg, tariffs={arm: meter.tariff(cfg)})
        strategy = None if arm in {"A", "baseline"} else Strategy(
            trigger={"event": "start"}, steps=[{"action": "hint", "text": "核对本轮修改范围"}])
        args = dict(slot=slot, strategy=strategy, config=cfg, secret="offline-only", budget=guard,
                    certificate=bound["certificate"])
        result = asyncio.run(worker.run(**args))
        entry = dict(result, phase="dev", arm="C", slot=slot, ledger=guard.records)
        folder = prep.report_folder(result["report"])
        return SimpleNamespace(worker=worker, entry=entry, folder=folder, result=result, sent=sent, args=args,
                               source=r.read(prep.material(plan, key).with_name("record.json")))

    yield run
    sys.modules.pop("service_meter", None)


@pytest.mark.parametrize("arm", ["baseline", "candidate"])
def test_dev_disqualification_is_separate_from_outcomes(guarded, arm):
    """用 guarded 验证开发两侧 arm 均可淘汰本代，原报告和回执仍复核，且不产生有效试次或模型重发。"""
    s = guarded(arm=arm)
    w, r = s.worker, s.worker.r
    run = s.entry["slot"]["run_id"]
    assert set(s.result) == {"disqualified", "record", "report", "report_sha256", "patch_sha256", "guidance_applied"}
    assert s.result["record"] is None and s.result["disqualified"] == "protected_check"
    assert s.result["guidance_applied"] is (arm == "candidate")
    assert r.read(r.HOME / "executions" / run / "result.json") == s.result
    assert "hidden.py" not in str(s.result)
    report = r.read(s.folder / "report.json")
    row = report["trials"][0]
    assert row["grade"]["status"] == "passed"
    with pytest.raises(ValueError, match="受保护"):
        w.official_grade(s.folder, s.source, row)
    before = list(s.sent)
    assert before and len(before) == len(s.entry["ledger"])
    assert w.verify_disqualification(s.entry) is None
    with pytest.raises(ValueError, match="禁止重发"):
        asyncio.run(w.run(**s.args))
    assert s.sent == before


@pytest.mark.parametrize("split,arm", [("dev", "A"), ("test", "A"), ("test", "C")])
def test_shared_baseline_and_test_remain_strict(guarded, split, arm):
    """跨 split 与 arm 核实共享基线和留出两侧仍严格中断，不能走开发淘汰分支。"""
    with pytest.raises(ValueError, match="受保护"):
        guarded(split, arm)


def test_forged_rejection_blocked(guarded):
    """用 guarded 生成真实结构的模拟账本，验证归属、费用、触发、补丁和官方原件均不可篡改。"""
    s = guarded()
    w = s.worker
    for diff in (dict(arm="A"), dict(phase="test"), dict(trial={}), dict(record=dict(run="fake")),
                 dict(report_sha256="0" * 64), dict(patch_sha256="0" * 64), dict(guidance_applied=False)):
        with pytest.raises(ValueError):
            w.verify_disqualification(dict(s.entry, **diff))
    for diff in (dict(status="unknown"), dict(charge=0), dict(model="other"), dict(tokens=0)):
        altered = deepcopy(s.entry)
        altered["ledger"][0].update(diff)
        with pytest.raises(ValueError):
            w.verify_disqualification(altered)
    report = w.r.read(s.folder / "report.json")
    row = report["trials"][0]
    grades = s.folder / "grades" / row["run_id"]
    (grades / "official.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="评分原件"):
        w.verify_disqualification(s.entry)
    # 即使报告与本地评分摘要都同步改写，矛盾的官方用例集合仍不可冒充整代淘汰。
    row["grade"]["official"]["tests_status"]["PASS_TO_PASS"]["success"] = []
    w.r.put(grades / "official.json", row["grade"]["official"], update=True)
    row["grade_artifacts"] = engine.grading_artifacts(grades)
    s.entry["report_sha256"] = w.r.put(s.folder / "report.json", report, update=True)
    with pytest.raises(ValueError, match="用例集合"):
        w.verify_disqualification(s.entry)
