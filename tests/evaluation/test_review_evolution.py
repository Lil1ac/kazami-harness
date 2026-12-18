"""用隔离 Git、内存模型和真实 HTTP 服务检查审阅进化，禁止外部模型、平台及正式实验。"""

import asyncio
from copy import deepcopy
import json
import subprocess
import sys
from uuid import uuid4

import httpx
import pytest

from agent_harness.evaluation.evolution.review.clustering import signals
from agent_harness.evaluation.evolution.review.comparison import compare
from agent_harness.evaluation.review_scoring import score
from agent_harness.evaluation.evolution.state import current
from agent_harness.evaluation.library import get, put
from agent_harness.providers.base import ModelResponse
from agent_harness.review.strategy import BASELINE, ReviewStrategy, block_position, compile_review
from agent_harness.work.tasks import TaskError
from tests.web.job_helpers import submit_run
from tests.web.test_issue_api import finished, git, issue_app, issue_request

CATALOG = "/api/lab/review-evolutions"  # 只读目录和冻结入口。
TASKS = "/api/lab/evolutions/"  # 共享任务状态机。
SAMPLES = "/api/lab/review-samples"  # 复用现有的人工标注和评分流程。
ALTERNATIVE = dict(BASELINE.model_dump(), reasoning=["construct_counterexample"], evidence=["cause"],
                   deduplicate=True, guidance="在重复请求时复查部分成功。")  # 便于识别有效策略是否真的进入请求。


def span(text):
    """将 text 作为根因，返回临时仓库的候选第二行位置。"""
    return dict(path="calc.py", side="after", start=2, end=2, text=text)


class Offline:
    """根据模型实际收到的协议作答，基线漏检，使用反例策略后可识别已知输入。"""

    def __init__(self):
        """初始化独立请求记录、故障模式与可选的审阅停顿信号，默认所有回执完整。"""
        self.calls = []  # 仅测试内存，用于检查留出和答案隔离。
        self.mode = ""  # bad、unknown、invalid、pending 分别模拟提议、账本、审阅和裁判故障。
        self.hold = False  # 暂停一次已发出的审阅以验证下一步恢复。
        self.entered = asyncio.Event()  # 正在等待测试端提交暂停。
        self.release = asyncio.Event()  # 允许在途请求完成。

    async def complete(self, messages, tools):
        """只接受无工具的独立 messages，用 tools 断言工具隔离，返回带可核对计量的固定响应。"""
        assert not tools and len(messages) == 2
        system, facts = messages[0]["content"], json.loads(messages[1]["content"])
        self.calls.append((system, facts))
        tokens = 100
        if "parent" in facts:
            assert "冻结根因" not in str(facts) and "calc.py" not in str(facts) and "留出" not in str(facts)
            policy = ALTERNATIVE
            if self.mode == "bad" or (self.mode == "correct" and "correction" not in facts):
                policy = dict(policy, guidance="照抄 calc.py 第 2 行的答案")
            data = dict(name="反例检查", hypothesis="先推演具体反例。", strategy=policy)
        elif "pairs" in facts:
            assert "最小反例" not in system
            tokens = 10
            data = dict(verdicts=[dict(pair=0, verdict="unknown" if self.mode == "pending" else "same", reason="边界")])
        elif "blocks" in facts:
            block = facts["blocks"][0]
            data = dict(findings=[dict(anchor="", path=block["path"], side="after", start=block["new"], end=block["new"],
                                       severity="medium", criterion_id="a", text="测试意见", basis="分支", suggestion="核对")])
        else:
            assert set(facts) == {"problem", "diff"} and "冻结根因" not in str(facts)
            matched = "最小反例" in system and "有缺陷" in facts["problem"]
            if matched and self.hold:
                self.hold = False
                self.entered.set()
                await self.release.wait()
            data = {} if self.mode == "invalid" else dict(findings=[span("边界漏判")] if matched else [])
        return ModelResponse(message=dict(role="assistant", content=json.dumps(data)), finish_reason="stop",
                             tool_calls=[], response_model="changed" if self.mode == "changed" and "diff" in facts else "offline",
                             usage=None if self.mode == "unknown" else dict(total_tokens=tokens))


async def seed(client, root):
    """通过 client 在 root 创建四份真实 Git 候选和手工核对报告，返回进化配置，不执行仓库评测。"""
    repo = root / "form"

    def commit(label):
        """在隔离目录提交 label 对应的夹具，返回完整提交号。"""
        git(repo, "add", ".")
        git(repo, "-c", "user.name=Fixture", "-c", "user.email=test@invalid", "commit", "-qm", label)
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    settings = dict(python_executable=sys.executable, test_command="python positive.py",
                    issue_commands={"编辑态": "python check.py editable", "只读态": "python check.py readonly",
                                    "边界": "python sign.py", "独立": "python private.py"})
    assert (await client.put("/api/projects/form/settings", json=settings)).status_code == 200
    samples = []
    for i in range(4):
        tag = ("开发" if i < 2 else "留出") + ("有缺陷" if i % 2 == 0 else "正常")
        limit = i + 2
        source = repo / "calc.py"
        source.write_text("def value(x):\n    return x\n", encoding="utf8")
        for name, x in [("positive", 0), ("sign", limit + 1), ("private", limit + 5)]:
            (repo / (name + ".py")).write_text(
                f"from calc import value\nassert value({x}) == {min(x, limit)}\n", encoding="utf8")
        base = commit(tag + " original")
        source.write_text(f"def value(x):\n    return min(x, {limit})\n", encoding="utf8")
        reference = commit(tag + " good")
        candidate = reference
        if i % 2 == 0:
            source.write_text(f"def value(x):\n    return max(x, {limit})\n", encoding="utf8")
            candidate = commit(tag + " bad")
        case = await client.post("/api/lab/cases", json=dict(title=tag, project="form", family=f"case{i}",
                                 split="dev" if i < 2 else "test", base=base, reference=reference, candidate=candidate,
                                 prompt=f"{tag}，数值上限为 {limit}", checks=["边界"], hidden="独立"))
        assert case.status_code == 200, case.text
        sample = await client.post(SAMPLES, json=dict(case_id=case.json()["id"], revision=case.json()["revision"],
                                   reviewed=True, defects=[span("冻结根因，边界上限写反")] if i % 2 == 0 else []))
        assert sample.status_code == 200, sample.text
        samples.append(sample.json()["id"])
    report = await client.post(SAMPLES + "/" + samples[0] + "/score", json=dict(request_id=str(uuid4()), findings=[]))
    assert report.status_code == 200
    return dict(reports=[report.json()["id"]], dev_cases=samples[:2], test_cases=samples[2:],
                min_families=2, rounds=2, max_model_calls=20)


async def action(client, item, name, expected=200):
    """以 client 对 item 的精确版本执行 name，核对 expected 状态并返回响应。"""
    response = await client.post(TASKS + item["id"], json=dict(version=item["version"], digest=item["digest"],
                                 action=name, confirmed=True, note="核对完成"))
    assert response.status_code == expected, response.text
    return response.json()


async def terminal(client, item):
    """轮询 client 内的 item，返回稳定终态或在本地超时后报错。"""
    async with asyncio.timeout(40):
        while True:
            result = (await client.get(TASKS + item["id"])).json()
            if result["status"] not in {"queued", "running"}:
                return result
            await asyncio.sleep(.06)


def test_review_evolution_lifecycle(tmp_path):
    """在 tmp_path 贯通预览、暂停、重复淘汰、独立验收、实际应用与回滚。"""
    asyncio.run(lifecycle(tmp_path))


async def lifecycle(root):
    """为 root 下的临时应用提供两类模型，使用真实工作台接口验证一次完整策略切换。"""
    app = issue_app(root)
    manager = app.state.manager
    model = manager.lab.client = Offline()
    model.hold = True
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
    ) as client:
        config = await seed(client, root)
        options = (await client.get(CATALOG)).json()
        assert len(options["samples"]) == 4 and options["reports"][0]["id"] == config["reports"][0]
        wrong = dict(config, dev_cases=config["test_cases"], test_cases=config["dev_cases"])
        assert (await client.post(CATALOG, json=wrong)).status_code == 409
        response = await client.post(CATALOG, json=config)
        assert response.status_code == 200, response.text
        ready = response.json()
        assert ready["status"] == "ready" and not model.calls and ready["plan"]["analysis"]["clusters"]
        await action(client, ready, "activate", 409)
        started = await action(client, ready, "start")
        await asyncio.wait_for(model.entered.wait(), timeout=12)
        await action(client, started, "pause")
        model.release.set()
        paused = await terminal(client, ready)
        assert paused["status"] == "paused" and paused["progress"]["judging"]
        await action(client, paused, "resume")
        result = await terminal(client, ready)
        assert result["status"] == "completed" and result["eligible"], result.get("reason")
        assert result["best"] == 1 and result["rounds"][1]["status"] == "discarded"
        assert result["final"]["comparison"]["delta"] == 1
        assert len(model.calls) == result["usage"]["calls"] == 12
        assert result["usage"]["generated"] == 2 and result["usage"]["tokens"] == 1020
        assert result["usage"]["reviewed"] == 8 and result["usage"]["judged"] == 2
        assert "trials" not in result["final"] and "ledger" not in result
        assert result["target"] == "review"
        assert "先推演具体反例" not in str(model.calls[6][1])
        assert (await client.post(CATALOG, json=config)).status_code == 409
        slot = result["final"]["comparison"]["pairs"][0]["candidate"]["slot"]
        evidence_url = CATALOG + "/" + result["id"] + "/trials/"
        evidence = (await client.get(evidence_url + slot)).json()
        assert evidence["metrics"]["root_hits"] == 1 and evidence["decisions"][0]["verdict"] == "same"
        assert (await client.get(evidence_url + str(uuid4()))).status_code == 409
        assert not any(r["used"] for r in (await client.get(CATALOG)).json()["samples"] if r["split"] == "dev")
        with manager.lab.store.transaction() as db:
            original = get(db, "evolution", result["id"])
            edited = deepcopy(original)
            edited["final"]["trials"][0]["metrics"]["root_hits"] = 9
            put(db, "evolution", edited)
        await action(client, result, "activate", 409)
        with manager.lab.store.transaction() as db:
            put(db, "evolution", original)
        active = await action(client, result, "activate")
        await action(client, result, "activate", 409)
        with manager.lab.store.transaction() as db:
            assert not current(db, "form")["stack"] and current(db, "form", "review")["stack"] == [active["id"]]
        submitted = await submit_run(client, json=issue_request())
        run = await finished(client, submitted.json()["run_id"])
        path = "/api/issues/" + run["issue"]["id"]
        item = (await client.get(path)).json()
        manager._model_client = model
        for policy, expected in [("active", 1), ("baseline", 0)]:
            scored = await client.post(SAMPLES + "/" + config["dev_cases"][0] + "/score",
                                       json=dict(request_id=str(uuid4()), confirmed=True, judge=True, policy=policy))
            assert scored.json()["metrics"]["root_hits"] == expected
        checked = await client.post(path + "/analysis", json=dict(run_id=run["run_id"], version=item["version"], use_model=True))
        assert checked.status_code == 200, checked.text
        last = checked.json()["reviews"][-1]
        assert last["strategy"]["digest"] == active["active_digest"] and "最小反例" in model.calls[-1][0]
        assert checked.json()["threads"][-1]["line"] >= 1
        impact = (await client.get(TASKS + active["id"] + "/impact")).json()
        assert impact["items"][0]["findings"] == 1
        rolled = await action(client, active, "rollback")
        assert rolled["status"] == "rolled_back" and rolled["current_epoch"] == 2
        again = await client.post(path + "/analysis", json=dict(run_id=run["run_id"],
                                  version=checked.json()["version"], use_model=True))
        assert "最小反例" not in model.calls[-1][0] and not again.json()["reviews"][-1]["strategy"]["evolution"]
        assert again.json()["reviews"][-2] == last
        await action(client, result, "activate", 409)


def test_review_failure_boundaries(tmp_path):
    """使用 tmp_path 内独立库验证异常计量、保守停止、一次纠错以及探索任务无法启用。"""
    asyncio.run(failures(tmp_path))


async def failures(root):
    """在 root 创建一次固定题组，依次切换离线模型故障并核对各自的请求账本和分区隔离。"""
    app = issue_app(root)
    model = app.state.manager.lab.client = Offline()
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
    ) as client:
        config = dict(await seed(client, root), rounds=1)
        stale = (await client.post(CATALOG, json=config)).json()
        for mode, overrides, calls in [
            ("bad", {}, 2), ("unknown", {}, 1), ("invalid", {}, 2), ("changed", {}, 2),
            ("pending", {}, 4), ("budget", {"max_model_calls": 1}, 1),
            ("tokens", {"max_known_tokens": 100}, 1), ("correct", {"min_families": 3}, 12),
        ]:
            model.calls.clear()
            model.mode = mode
            ready = (await client.post(CATALOG, json=dict(config, **overrides))).json()
            await action(client, ready, "start")
            item = await terminal(client, ready)
            assert len(model.calls) == item["usage"]["calls"] == calls, (mode, item.get("reason"))
            assert not item["eligible"]
            assert item["usage"]["pending"] == int(mode == "unknown")
            if mode in {"bad", "correct"}:
                assert item["status"] == "completed"
                assert "correction" in model.calls[1][1] and "calc.py" not in str(model.calls[1][1])
                if mode == "correct":
                    assert "仅供探索" in item["final"]["reason"]
                else:
                    assert not item["final"] and item["rounds"][0]["status"] == "discarded"
            else:
                assert item["status"] == "blocked" and not item["final"]
                await action(client, item, "resume", 409)
            await action(client, item, "activate", 409)
        await action(client, stale, "start", 409)
        assert len(model.calls) == 12


def test_strategy_is_bounded_and_positioned():
    """检查步骤、证据次序、非法额外字段和重命名前文件的闭区间不得越界。"""
    for override in (dict(guidance="查看 calc.py"), dict(reasoning=["run_shell"]),
                     dict(dimensions=["regression"] * 2), dict(evidence=["answer"]), dict(model="other")):
        with pytest.raises(ValueError):
            ReviewStrategy.model_validate(dict(ALTERNATIVE, **override))
    assert "最小反例" in compile_review(ReviewStrategy.model_validate(ALTERNATIVE))
    blocks = [dict(binary=False, old_path="first", path="second", anchor="h", old=3, old_count=4)]
    position = dict(anchor="", path="first", side="before", start=3, end=6)
    assert block_position(blocks, position) == dict(anchor="h", side="old", line=3, end=6)
    for override in (dict(start=False), dict(end=7), dict(path="second")):
        with pytest.raises(ValueError):
            block_position(blocks, dict(position, **override))


def test_review_failures_and_pairs():
    """区分根因错、错位、重复、越界和正常样本，检查配对完整性、成本上限与按题族重采样。"""
    label = span("边界上限")
    valid = dict(label, valid_position=True)
    selections = [valid, valid, valid, dict(valid, valid_position=False), dict(valid, start=1, end=1)]
    verdicts = {(0, 0): "same", (1, 0): "same", (2, 0): "different"}
    report = score([label], selections, verdicts)
    report["decisions"] = [dict(finding=i, verdict=v) for (i, _), v in verdicts.items()]
    assert {v["reason"] for v in signals(report)} == {"误报", "定位越界", "位置未命中", "根因错误", "重复报告"}
    plan = dict(workspace="x", config=dict(repeats=1, overhead=20, tolerance=0, min_families=2,
                dev_cases=["a", "b"], test_cases=["c", "d"]),
                bindings={k: dict(title=k, family=k, positive=k in "ac") for k in "abcd"})
    trials = []
    for key in "cd":
        for arm in ("baseline", "candidate"):
            metrics = score([label] if key == "c" else [], [valid] if key == "c" and arm == "candidate" else [],
                            {(0, 0): "same"})["metrics"]
            trials.append(dict(sample=key, arm=arm, repeat=0, tokens=10, cost=5, calls=1, elapsed_ms=1, metrics=metrics))
    result = compare(plan, "test", trials)
    assert result["eligible"] and result["interval"] == compare(plan, "test", trials[::-1])["interval"]
    with pytest.raises(TaskError):
        compare(plan, "test", trials[:-1] + [trials[0]])
    trials[-1]["tokens"] = 15
    assert not compare(plan, "test", trials)["eligible"]
    clean = dict(score([], [valid], {}), decisions=[])
    assert "无缺陷样本误报" in {s["reason"] for s in signals(clean)}
    trials[-1].update(tokens=10, metrics=clean["metrics"])
    assert not compare(plan, "test", trials)["eligible"]
