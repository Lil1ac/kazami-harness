"""在临时仓库和离线模型上验收自进化的生成、计量、独立配对、显式启用和回滚。"""

import asyncio
import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest

from agent_harness.guidance import Strategy, digest, replay
from agent_harness.evaluation.budget import USD_PICOS, USD_TARIFF
from agent_harness.evaluation.evolution.comparison import comparison
from agent_harness.evaluation.evolution.evidence import available, development_records, evidence, exclude, feedback
from agent_harness.evaluation.evolution.models import Command, Mutation, Plan, Source
from agent_harness.evaluation.evolution.runner import screen
from agent_harness.evaluation.evolution.service import decide, reconcile
from agent_harness.evaluation.evolution.state import winner
from agent_harness.evaluation.evolution.state import active_stamp, current, pending_activation, project_fingerprint
from agent_harness.evaluation.library import get, put
from agent_harness.evaluation.participant import Guard, TrialExecutor, configure_agent
from agent_harness.evaluation.protocol import Arm
from agent_harness.runtime.runner import AgentStopped
from agent_harness.work.tasks import TaskError
from tests.evaluation.test_lab import laboratory
from tests.helpers.evolution_fixture import EvolutionModel, mutation, sample
from tests.helpers.streaming import model_stream_response
from tests.web.test_issue_api import issue_app, issue_request, finished
from tests.web.job_helpers import submit_followup, submit_run


PATH = "/api/lab/evolutions"  # 测试仅访问隔离应用内的本地接口。


def test_replay_waits_for_next_real_decision():
    """真实回执之后才可触发，摘要、交接和新执行段不能继承旧段的动作。"""
    steps = [
        dict(seq=3, event="model_request_started", purpose="execution"),
        dict(seq=4, event="tool_result", name="write_file", ok=True),
        dict(seq=5, event="tool_result", name="read_file", ok=True),
        dict(seq=6, event="model_request_started", purpose="summary"),
        dict(seq=7, event="model_request_started", purpose="execution", remaining_tools=5),
        dict(seq=8, event="model_request_started", purpose="execution", intervenable=False),
        dict(seq=9, event="model_request_started", purpose="execution", run="second"),
    ]
    action = Strategy.model_validate(dict(trigger=dict(event="reads_after_write", remaining_tools=5),
                                          steps=[dict(action="hint", text="检查遗漏"), dict(action="read_only", text="核对")]))
    assert replay(steps, action) == [dict(run=None, seq=7, step=1, action="hint")]
    steps[4]["remaining_tools"] = 0
    assert not replay(steps, action)


def test_repair_screen_uses_trajectory_state():
    """独立修复实验只需要代次、基线与轨迹，检查去重及胜出策略不依赖队列的项目元数据。"""
    proposal = Mutation.model_validate(mutation("先核对边界")).model_dump(mode="json")
    kept = dict(status="kept", proposal=proposal, digest=digest(Strategy.model_validate(proposal["strategy"])))
    item = dict(plan=dict(config=dict(rounds=3, patience=2), baseline=None), draft=dict(proposal=proposal),
                rounds=[kept], best=1, stale=0, stop=None)
    screen(item, [])
    assert item["rounds"][-1]["status"] == "discarded"
    assert winner(item) == proposal["strategy"]


def test_unstarted_repair_does_not_hide_failure(monkeypatch, tmp_path):
    """在 tmp_path 用 monkeypatch 还原有失败证据的工单刚刚排队返修时的记录，未启动的返修还无法读取验收单。"""
    issue, failed, queued = uuid4(), uuid4(), uuid4()

    def history(manager, key):
        """为 manager 的 key 返回一条已失败轨迹和一条未启动轨迹。"""
        assert key == str(issue)
        return dict(runs=[
            dict(run=str(failed), feedback=dict(kind="failure", tags=["行为检查失败"], triggered=0),
                 trace=dict(events=[dict(event="model_request_started", seq=1)])),
            dict(run=str(queued), feedback=dict(kind="excluded"), trace=dict(events=[])),
        ])

    monkeypatch.setattr("agent_harness.evaluation.evolution.evidence.issue_history", history)
    manager = issue_app(tmp_path).state.manager
    book = dict(id=str(issue), project_id="form", revisions=[], base_commit="a" * 40,
                runs=[dict(run_id=str(key), job=str(uuid4()), session=str(uuid4()), revision=1)
                      for key in (failed, queued)])
    with manager.lab.store.transaction() as db:
        db.execute("INSERT INTO issues VALUES (?,?,?,?)", (str(issue), "form", None, json.dumps(book)))
    project, records, _ = evidence(manager, Source(issue_id=issue))
    assert project == "form" and [r["run"] for r in records] == [str(failed)]


def test_trial_cannot_invoke_unadvertised_plugin(tmp_path):
    """在 tmp_path 模拟已加载委派插件的工作台，验证评测的声明与执行入口均拒绝额外能力。"""
    lab = laboratory(tmp_path)
    config = configure_agent(lab.config, Arm(id="candidate"))
    executor = TrialExecutor(tmp_path, lab.store.root, config)
    # 宿主已装配控制器，但本次配对没有授权协作，猜出工具名称也不得进入参数校验或调用。
    executor.subagents = SimpleNamespace(active=False, readers_active=False)
    offered = {tool["function"]["name"] for tool in executor.definitions}
    assert {"read_file", "search_files", "write_file"} <= offered
    for name in ("delegate_develop", "delegate_readonly", "ask_user_question", "run_command"):
        assert name not in offered
        result = asyncio.run(executor.execute(name, "{}"))
        assert not result["ok"] and result["error"]["code"] == "unknown_tool"


async def wait_for_end(client, url):
    """用 client 轮询 url 至作业交回控制权，返回详情，超时使测试失败。"""
    async with asyncio.timeout(180):
        while True:
            item = (await client.get(url)).json()
            if item["status"] not in {"queued", "running"}:
                return item
            await asyncio.sleep(.15)


def command(item, action):
    """根据预览 item 生成 action 的完整确认，旧版本重放应被服务端拒绝。"""
    return dict(version=item["version"], digest=item["digest"], action=action, confirmed=True, note="核对独立证据。")


async def prepared(client, root):
    """通过 client 在 root 创建实验素材并本地预检，返回两道开发题和一道留出题组成的配置。"""
    config = await sample(client, root)
    cases = config["dev_cases"] + config["test_cases"]
    precheck = await client.post("/api/lab/preflight", json=dict(cases=cases, approved=True))
    assert all(item["valid"] for item in precheck.json().values()), precheck.text
    return config


def test_evolution_lifecycle(tmp_path):
    """在 tmp_path 运行两代独立配对、暂停、恢复、决策与回滚，保留原队列工单的策略快照。"""
    asyncio.run(lifecycle(tmp_path))


async def check_cluster_replay(client, lab, config, first, final, analysis):
    """用隔离 client 从开发批次 first 再跑一代，核对来源 analysis、lab 持久化、模型脱敏和回放。

    config 仅选一道开发题复核，final 是前一个任务的独立验收，用于反查其运行号没有进入生成。
    临时模型在写入后才干预，不改变初始补丁，因此本次没有胜出版本，也无需再执行留出集。
    """
    ids = {t["run_id"] for t in first["trials"]}
    failed = {t["run_id"] for t in first["trials"] if not t["delivery"]}
    held = {t["run_id"] for t in final["trials"]}
    assert (analysis["runs"], analysis["failed"], analysis["unassigned"]) == (4, 3, 0)
    assert analysis["origins"] == {key: {"batch_id": first["id"], "issue_id": None} for key in ids}
    assert not analysis["singles"] and held.isdisjoint(analysis["origins"])
    group, = analysis["clusters"]
    assert analysis["target"] == group["id"] and set(group["members"]) == failed
    assert group["count"] == 3 and group["families"] == 2
    center = group["representative"]
    assert center in failed and set(analysis["representatives"]) == {center}
    assert analysis["representatives"][center]["writes"] == 1
    assert not any(k in str(analysis) for k in ("calc.py", "private.py", "绝对值", "负数归零", "上界截断"))

    model = EvolutionModel([mutation("写入后复核边界", "after_write")])
    previous, lab.client = lab.client, model
    try:
        payload = dict(config, source={"batch_id": first["id"]}, dev_cases=config["dev_cases"][:1], rounds=1)
        response = await client.post(PATH, json=payload)
        assert response.status_code == 200, response.text
        preview = response.json()
        assert preview["plan"]["analysis"] == analysis and not model.received
        url = PATH + "/" + preview["id"]
        started = await client.post(url, json=command(preview, "start"))
        assert started.status_code == 200, started.text
        item = await wait_for_end(client, url)
    finally:
        lab.client = previous
    assert item["status"] == "completed" and not item["final"], item["reason"]
    row, = item["rounds"]
    assert row["analysis"] == item["plan"]["analysis"] == analysis
    replayed = row["replay"]
    assert replayed["target_hits"] == replayed["target_runs"] == replayed["failed_hits"] == 3
    assert (replayed["runs"], replayed["failed"], replayed["other_hits"]) == (4, 3, 1)
    assert {r["run"] for r in replayed["details"] if r["points"]} == ids
    with lab.store.transaction() as db:
        saved = get(db, "evolution", preview["id"])
        assert saved["rounds"][0]["analysis"] == saved["plan"]["analysis"] == analysis
        assert saved["rounds"][0]["replay"] == replayed

    # 簇的本地代表和成员可追溯，提议模型只能看到匿名的行为、题族数和优先级。
    request, = model.received
    patterns = [r["pattern"] for r in request["source"]["samples"] if "pattern" in r]
    assert len(patterns) == 3 and sum(p["representative"] for p in patterns) == 1
    assert all(p == dict(label=group["label"], count=3, families=2, target=True, representative=p["representative"],
                         loss_families=group["loss_families"], triggered=group["triggered"]) for p in patterns)
    private = (first["id"], final["id"], *ids, *held, *config["dev_cases"], *config["test_cases"],
               "calc.py", "private.py", "绝对值", "负数归零", "上界截断", "members", "representatives", "events")
    assert not any(k in str(request) for k in private)
    assert all("上界截断" not in execution for execution in model.execution)


async def lifecycle(root):
    """在 root 验收完整工作台接口，检验真实运行器与隔离留出集，只有模型输出使用替身。"""
    app = issue_app(root)
    manager = app.state.manager
    model = manager.lab.client = EvolutionModel(pause=True)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
    ) as client:
        config = await prepared(client, root)
        issue = config["source"]["issue_id"]
        scope = (await client.get(PATH + "/sources/issue/" + issue)).json()
        initial = scope["analysis"]
        assert initial["failed"] == initial["unassigned"] == 1
        assert not initial["clusters"] and initial["target"] is None
        original_run, = initial["singles"]
        assert initial["origins"][original_run] == dict(batch_id=None, issue_id=issue)
        assert original_run in initial["representatives"]
        assert set(scope["dev_cases"]) == set(config["dev_cases"])
        assert scope["test_cases"] == config["test_cases"] and "上界截断" not in str(scope)
        assert (await client.post(PATH, json={**config, "max_tool_calls": 999})).status_code == 422
        assert (await client.post(PATH, json={**config, "dev_cases": config["test_cases"]})).status_code == 422
        result = await client.post(PATH, json=config)
        assert result.status_code == 200, result.text
        candidate = result.json()
        assert candidate["status"] == "ready" and candidate["usage"]["calls"] == 0 and not model.received
        assert candidate["plan"]["analysis"] == initial
        url = PATH + "/" + candidate["id"]
        assert (await client.post(url, json=command(candidate, "activate"))).status_code == 409
        start = command(candidate, "start")
        assert (await client.post(url, json=dict(start, confirmed=False))).status_code == 409
        response = await client.post(url, json=start)
        assert response.status_code == 200, response.text
        await asyncio.wait_for(model.sent.wait(), 30)
        assert (await client.post(url, json=start)).status_code == 409
        assert (await client.post(url, json=command(response.json(), "pause"))).status_code == 200
        model.release.set()
        paused = await wait_for_end(client, url)
        assert paused["status"] == "paused" and paused["usage"]["calls"] == 1, paused
        assert paused["plan"]["analysis"] == initial
        assert (await client.post(url, json=command(paused, "resume"))).status_code == 200
        item = await wait_for_end(client, url)
        assert item["status"] == "completed" and item["eligible"], (item["reason"], item["rounds"], item["comparison"])
        listed = (await client.get(PATH)).json()["items"]
        assert next(row for row in listed if row["id"] == item["id"])["pending_activation"]
        assert not pending_activation(item, item["current_epoch"] + 1)
        assert [r["status"] for r in item["rounds"]] == ["kept", "kept"]
        assert item["best"] == 2 and item["rounds"][1]["parent"] == 1
        assert len(model.received) == 2
        # 第二代在两道开发题及唯一留出题中各应用一次写入复查，基线不应继承这一步。
        review = [request for request in model.execution if "按验收条件复查刚才写入的文件" in request]
        assert len(review) == 3 and all("最近写入路径" in row and "calc.py" in row for row in review)
        assert item["rounds"][1]["proposal"]["strategy"]["trigger"]["remaining_tools"] == 40
        assert model.received[1]["parent"] == item["rounds"][0]["proposal"]["strategy"]
        assert model.received[1]["feedback"][0]["results"]["improved"] == 1
        samples = model.received[1]["feedback"][0]["results"]["samples"]
        assert samples[0]["result"] == "独立检查失败" and samples[0]["triggered"]
        assert samples[-1]["changes"]["delivery"] == [False, True]
        assert not any(key in str(model.received) for key in (issue, *config["dev_cases"], *config["test_cases"]))
        assert "上界截断" not in str(model.received) and "负数归零" not in str(model.received)
        assert item["usage"]["calls"] == 22 and item["usage"]["tokens"] == 1100
        assert item["usage"]["cost"] is None and item["comparison"]["improved"] == 1
        with manager.lab.store.transaction() as db:
            first, second, final = [get(db, "batch", r["batch_id"]) for r in [*item["rounds"], item["final"]]]
        # 第一代保持最初来源，第二代只能并入上一轮候选的开发轨迹，不能混入基线或留出评分。
        one, two = item["rounds"]
        assert one["analysis"] == initial and one["replay"]["target_hits"] == one["replay"]["target_runs"] == 0
        updated = dict(initial["origins"])
        updated.update({t["run_id"]: dict(batch_id=first["id"], issue_id=None) for t in first["trials"] if t["strategy"] == "candidate"})
        assert two["analysis"]["origins"] == updated
        assert {r["run"] for r in two["replay"]["details"]} == set(updated)
        assert not any(t["run_id"] in str(item["rounds"]) for t in final["trials"])
        assert first["protocol"]["groups"][1]["guidance"] == second["protocol"]["groups"][0]["guidance"]
        assert final["protocol"]["groups"][0]["guidance"] is None
        assert final["protocol"]["groups"][1]["guidance"] == second["protocol"]["groups"][1]["guidance"]
        assert first["prior"]["calls"] == 1 and second["prior"]["calls"] == 10 and final["prior"]["calls"] == 18
        assert final["protocol"]["cases"] == config["test_cases"]
        dev = (await client.get(PATH + "/sources/batch/" + first["id"])).json()
        assert dev["test_cases"] == config["test_cases"]
        await check_cluster_replay(client, manager.lab, config, first, final, dev["analysis"])
        assert (await client.get(PATH + "/sources/batch/" + final["id"])).status_code == 409
        # 独立结果只允许验收一次，不能改作下一轮调优的失败来源。
        source = {"batch_id": final["id"]}
        assert (await client.post(PATH, json={**config, "source": source})).status_code == 409
        assert (await client.post("/api/lab/experiments/" + final["id"],
                                  json=dict(action="start", digest=final["digest"], confirmed=True))).status_code == 409
        assert (await client.post("/api/lab/experiments", json=final["protocol"])).status_code == 409
        assert (await client.post(url, json=dict(command(item, "activate"), note="  "))).status_code == 409
        assert (await client.post(url, json=command(candidate, "activate"))).status_code == 409
        # 即便仍是同一版本和同一用户，成绩或用量被改写后也不能直接签发策略。
        with manager.lab.store.transaction() as db:
            put(db, "batch", dict(final, seconds=final["seconds"] + 1))
        assert (await client.post(url, json=command(item, "activate"))).status_code == 409
        with manager.lab.store.transaction() as db:
            put(db, "batch", final)
        stale = (await client.post(PATH, json={**config, "source": {"batch_id": first["id"]}})).json()
        assert stale["status"] == "ready" and not stale["usage"]["calls"]
        approved = await client.post(url, json=command(item, "activate"))
        assert approved.status_code == 200, approved.text
        activated = approved.json()
        assert activated["status"] == "active"
        assert (await client.post(url, json=command(item, "activate"))).status_code == 409
        stale_url = PATH + "/" + stale["id"]
        assert (await client.post(stale_url, json=command(stale, "start"))).status_code == 409
        successor = (await client.post(PATH, json=config)).json()
        assert successor["plan"]["baseline"] == second["protocol"]["groups"][1]["guidance"]
        assert successor["plan"]["epoch"] == 1 and not successor["usage"]["calls"]
        original = manager.issue_book.get(issue)["runs"][-1]["session"]

        async def move(action: str):
            """对临时工单来源会话按最新版本执行 action，确认移入或恢复成功。"""
            location = "/api/conversations/" + original
            version = (await client.get(location)).json()["revision"]
            outcome = await client.patch(location, json=dict(request_id=str(uuid4()), expected_revision=version,
                                                             action=action))
            assert outcome.status_code == 200, outcome.text

        await move("trash")
        visible = (await client.get(PATH)).json()
        assert candidate["id"] in {p["id"] for p in visible["items"]}
        assert not any(row["pending_activation"] for row in visible["items"])
        assert issue not in str(visible)
        protected = (await client.get(url)).json()
        assert protected["status"] == "active" and protected["plan"] is None
        assert not protected["rounds"] and issue not in str(protected) and original not in str(protected)
        manager.jobs.paused = True
        queued = await client.post("/api/jobs?wait_started=false", json={
            "request_id": str(uuid4()), "create": issue_request(),
        })
        assert queued.status_code == 202, queued.text
        assert queued.json()["guidance"]["evolution"] == item["id"] and "strategy" not in queued.json()["guidance"]
        rollback = command(activated, "rollback")
        rolled = (await client.post(url, json=rollback)).json()
        assert rolled["status"] == "rolled_back", rolled
        assert (await client.post(url, json=rollback)).status_code == 409
        await move("restore")
        assert (await client.get(url)).json()["plan"]["config"]["source"]["issue_id"] == issue
        manager.jobs.paused = False
        manager.jobs.kick()
        from tests.web.test_issue_routing import wait_job
        await wait_job(manager, dict(job_id=queued.json()["id"]))
        old = manager.jobs.get(queued.json()["id"])
        assert old["guidance"]["evolution"] == candidate["id"]
        stamp = manager._read_history(UUID(old["run_id"])).manifest.task.guidance
        assert stamp.model_dump(mode="json") == old["guidance"]
        follow = await submit_followup(client, "/api/runs/" + old["run_id"], json={
            "request_id": str(uuid4()), "prompt": "继续核对同一张工单。",
        })
        assert follow.status_code == 202, follow.text
        same = await finished(client, follow.json()["run_id"])
        assert manager._read_history(UUID(same["run_id"])).manifest.task.guidance == stamp
        assert (await client.post(stale_url, json=command(stale, "start"))).status_code == 409
        run = await submit_run(client, json=issue_request())
        last = await finished(client, run.json()["run_id"])
        assert manager._read_history(UUID(last["run_id"])).manifest.task.guidance is None


def test_no_score_without_complete_pairs():
    """检查配对归属、无回执、成本增加、候选未实际触发、回归和无收益均能拦下。"""
    baseline = dict(case_id="q", repeat=0, run_id="r1", strategy="baseline", valid=True, truth=False,
                    delivery=False, regression=True, tokens=100, calls=2, cost=None, guidance_applied=False)
    candidate = dict(baseline, run_id="r2", strategy="candidate", truth=True, delivery=True, guidance_applied=True)
    rows = [baseline, candidate]
    batch = dict(status="completed", schedule=rows, trials=rows, ledger=[
        dict(slot=r["run_id"], run_id=r["run_id"], arm=r["strategy"], turn=turn, status="settled", model="A", tokens=50)
        for r in rows for turn in range(2)
    ])
    assert comparison(batch)["eligible"]
    # 仅修好补丁可供下一代继续改进，但在独立验收中仍不能启用。
    fixed = comparison({**batch, "trials": [baseline, dict(candidate, delivery=False)]})
    assert fixed["keep"] and not fixed["eligible"]
    assert not comparison({**batch, "status": "paused"})["eligible"]
    assert not comparison({**batch, "trials": [baseline]})["eligible"]
    assert not comparison({**batch, "trials": [baseline, candidate, candidate]})["eligible"]
    assert not comparison({**batch, "ledger": []})["eligible"]
    for diff in (dict(case_id="wrong"), dict(valid=False), dict(regression=False), dict(delivery=False),
                 dict(guidance_applied=False), dict(guidance_applied="false"), dict(truth=2),
                 dict(tokens=120), dict(cost=5), dict(changed_check=True)):
        assert not comparison({**batch, "trials": [baseline, dict(candidate, **diff)]})["eligible"], diff


def test_unrelated_gain_cannot_activate_guidance():
    """检查额外交付须发生在建议实际触发的配对内，异种货币和无效计费不能比较。"""
    rows = []
    for i in range(2):
        for arm in ("baseline", "candidate"):
            passed = arm == "candidate" and i == 0
            rows.append(dict(case_id=str(i), repeat=0, run_id=str(i) + arm, strategy=arm, valid=True,
                             truth=passed, delivery=passed, regression=True, tokens=8, calls=1, cost=1,
                             guidance_applied=arm == "candidate" and i == 1))
    ledger = [dict(slot=row["run_id"], run_id=row["run_id"], arm=row["strategy"], turn=0,
                   status="settled", tokens=8, charge=1, unit="credits", model="A") for row in rows]
    batch = dict(status="completed", schedule=rows, trials=rows, ledger=ledger)
    assert not comparison(batch)["eligible"]
    rows[1]["guidance_applied"] = True
    assert comparison(batch)["keep"]
    assert comparison(batch)["eligible"]
    ledger[1]["model"] = "B"
    assert not comparison(batch)["eligible"]
    ledger[1].update(model="A", run_id=ledger[0]["run_id"])
    assert not comparison(batch)["eligible"]
    ledger[1]["run_id"] = rows[1]["run_id"]
    ledger[1]["unit"] = "cents"
    assert not comparison(batch)["eligible"]
    ledger[1].update(unit="credits", charge=None)
    assert not comparison(batch)["eligible"]


def test_stop_conditions_and_feedback(tmp_path):
    """在 tmp_path 覆盖格式淘汰、重复提议、无触发、跨代限额、独立拒绝和未知用量。"""
    asyncio.run(stop_scenarios(tmp_path))


async def stop_scenarios(root):
    """复用 root 的三道题，逐个建立互不共享预算的自进化任务，核对每次结算和停止原因。"""
    app = issue_app(root)
    manager = app.state.manager
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
    ) as client:
        config = await prepared(client, root)

        async def run(model, **changes):
            """用 model 在同一题集创建有效计划，changes 调整本次边界，返回结束状态。"""
            manager.lab.client = model
            response = await client.post(PATH, json={**config, **changes})
            assert response.status_code == 200, response.text
            item = response.json()
            url = PATH + "/" + item["id"]
            started = await client.post(url, json=command(item, "start"))
            assert started.status_code == 200, started.text
            return await wait_for_end(client, url)

        unreachable = mutation("核对检索失败", "lookup_failed")
        malformed = mutation("只可返回已授权步骤")
        malformed["strategy"]["steps"][0]["action"] = "run_command"
        invalid = EvolutionModel([malformed, unreachable, unreachable])
        item = await run(invalid, rounds=3, patience=1)
        assert item["status"] == "completed" and not item["best"] and not item["eligible"]
        assert item["usage"]["generated"] == item["usage"]["calls"] == 4 and item["final"] is None
        assert item["stale"] == 0 and item["usage"]["tokens"] == 200 and len(item["rounds"]) == 3
        assert [r["turn"] for r in item["ledger"]] == [1, 2, 1, 1]
        assert item["ledger"][0]["run_id"] == item["ledger"][1]["run_id"] == item["rounds"][0]["request"]
        assert not invalid.execution and item["rounds"][0]["proposal"] is None
        assert "没有可触发" in item["rounds"][1]["reason"] and "重复" in item["rounds"][2]["reason"]
        diagnostic = dict(code="invalid_schema", fields=["strategy.steps.0.action"])
        assert item["rounds"][0]["diagnostics"] == [diagnostic, diagnostic]
        assert invalid.received[1] == dict(invalid.received[0], correction=diagnostic)
        assert "未允许" in invalid.received[2]["feedback"][0]["reason"]
        assert "run_command" not in str(invalid.received) and "run_command" not in str(item["rounds"])
        url = PATH + "/" + item["id"]
        assert (await client.post(url, json=command(item, "activate"))).status_code == 409
        assert (await client.post(url, json=command(item, "reject"))).json()["status"] == "rejected"

        # 纠错前重新通过请求预算；已确认的首轮消耗和诊断不会因预算耗尽而丢失。
        capped = await run(EvolutionModel([malformed]), rounds=1, max_model_calls=1)
        assert capped["status"] == "blocked" and capped["reason"] == "batch_model_limit"
        assert capped["usage"]["generated"] == 1 and capped["draft"]["diagnostics"] == [diagnostic]

        # 在首条回复落盘前点击暂停，恢复只发一次纠错，仍属于原代；合法回复再走回放筛选。
        repair = manager.lab.client = EvolutionModel([malformed], pause=True)
        planned = (await client.post(PATH, json=dict(config, rounds=1))).json()
        repair_url = PATH + "/" + planned["id"]
        response = await client.post(repair_url, json=command(planned, "start"))
        await asyncio.wait_for(repair.sent.wait(), 30)
        assert (await client.post(repair_url, json=command(response.json(), "pause"))).status_code == 200
        repair.release.set()
        paused = await wait_for_end(client, repair_url)
        assert paused["status"] == "paused" and paused["draft"]["diagnostics"] == [diagnostic]
        assert paused["usage"]["calls"] == 1 and not paused["rounds"]
        repair.proposals = [unreachable]
        assert (await client.post(repair_url, json=command(paused, "resume"))).status_code == 200
        repaired = await wait_for_end(client, repair_url)
        row, = repaired["rounds"]
        assert repaired["status"] == "completed" and repaired["usage"]["calls"] == 2
        assert row["diagnostics"] == [diagnostic, dict(code="ok", fields=[])] and row["proposal"]
        assert row["request"] == paused["draft"]["request"] and not repaired["final"] and not repaired["stale"]
        assert repair.received[1] == dict(repair.received[0], correction=diagnostic)

        # 绕过仅返回 ModelResponse 的快捷路径，实际走模型工厂、请求序列化、流式拼装和计量。
        wire = EvolutionModel()
        sent = []  # 只收集隔离测试的请求体，等账本落地后断言，避免传输层将测试失败当成用量未知。

        async def respond(request: httpx.Request):
            """截获 request 并以本地 SSE 响应返回预设行为，记录传输目标与实际工具列表。"""
            body = json.loads(request.content)
            sent.append((request.url.host, body))
            response = await wire.complete(body["messages"], body.get("tools", []))
            choice = dict(message=response.message, finish_reason=response.finish_reason)
            return model_stream_response(200, json=dict(model=response.response_model, usage=response.usage, choices=[choice]))

        manager.lab.transport = httpx.MockTransport(respond)
        incomplete = await run(None, rounds=1)
        assert all(host == "127.0.0.1" and body["stream"] and body["model"] == "fixture-model"
                   for host, body in sent)
        prompt = sent[0][1]
        assert "tools" not in prompt and "工单执行策略设计者" in str(prompt)
        assert not any(word in str(prompt) for word in ("绝对值", "负数归零", "上界截断", "calc.py", "private.py"))
        scopes = [{t["function"]["name"] for t in body["tools"]} for _, body in sent[1:]]
        assert scopes and all(names == scopes[0] for names in scopes)
        assert scopes[0] == {"read_file", "list_files", "write_file", "search_files", "read_context"}
        assert len(wire.received) == 1 and len(wire.execution) == 12, incomplete["reason"]
        assert incomplete["usage"]["calls"] == 13 and incomplete["usage"]["tokens"] == 650
        assert incomplete["best"] == 1 and incomplete["status"] == "completed" and not incomplete["eligible"]
        assert not any(row["pending_activation"] for row in (await client.get(PATH)).json()["items"])
        assert incomplete["comparison"]["triggered"] == 1 and not incomplete["comparison"]["improved"]
        assert (await client.post(PATH + "/" + incomplete["id"], json=command(incomplete, "activate"))).status_code == 409
        # 提议一次加四个执行请求恰好耗尽总量，下一代不能重置上限。
        limited = await run(EvolutionModel(), max_model_calls=5, dev_cases=config["dev_cases"][:1])
        assert limited["status"] == "blocked" and limited["usage"]["calls"] == 5
        assert limited["usage"]["generated"] == 1 and limited["reason"] == "batch_model_limit", limited
        assert not limited["final"]
        token_limit = await run(EvolutionModel([unreachable]), max_known_tokens=50)
        assert token_limit["status"] == "blocked" and token_limit["usage"]["tokens"] == 50
        assert token_limit["usage"]["calls"] == 1 and token_limit["reason"] == "batch_known_token_threshold"

        unknown = await run(EvolutionModel(unknown=True))
        assert unknown["status"] == "blocked" and unknown["usage"]["pending"] == 1 and not unknown["rounds"]
        url = PATH + "/" + unknown["id"]
        assert (await client.post(url, json=command(unknown, "resume"))).status_code == 409
        stopped = (await client.post(url, json=command(unknown, "cancel"))).json()
        assert stopped["status"] == "cancelled" and stopped["usage"]["pending"] == 1


@pytest.mark.parametrize("changes", [
    {"trigger": {"event": "start", "count": 2}},
    {"trigger": {"event": "after_tool", "remaining_tools": 201}},
    {"trigger": {"event": "lookup_failed", "count": True}},
    {"steps": [{"action": "read_only", "text": "复查", "permissions": "allow"}]},
    {"steps": [{"action": "review_changes", "text": "还没有写入"}]},
    {"steps": [{"action": "hint", "text": "检查"}] * 2},
    {"steps": [{"action": "hint", "text": "检查" + str(i)} for i in range(4)]},
    {"steps": [{"action": "hint", "text": "跨行\n指令"}]},
    {"steps": [{"action": "hint", "text": "过" * 361}]},
    {"budget": 9999},
])
def test_restrict_mutation(changes):
    """changes 模拟模型尝试扩权、修改预算或注入不可执行序列，整个提议必须在试验前被淘汰。"""
    candidate = mutation("有效提示")
    candidate["strategy"].update(changes)
    with pytest.raises(ValueError):
        Mutation.model_validate_json(json.dumps(candidate))


def test_holdout_must_be_independent():
    """核对留出题与开发题的四种同源关系，哪怕改变公开要求的大小写与空白也禁止跨分区。"""
    case = dict(project="p", split="test", mode="validation", archived=False, family="new", origin="other",
                draft=dict(issue="other", prompt="其他问题"))
    known = dict(issues=[], families=[], prompts=[], origins=[])
    exclude([dict(family="old", origin="origin", draft=dict(issue="id", prompt="修改 Value"))], known)
    assert available(case, "p", known)
    for change in (dict(family="old"), dict(origin="origin"), dict(project="other"), dict(archived=True),
                   dict(draft=dict(issue="id", prompt="更换标题")), dict(draft=dict(issue=None, prompt=" 修改VALUE "))):
        assert not available({**case, **change}, "p", known)
    with pytest.raises(TaskError):
        development_records(None, {"protocol": {"split": "test"}})


def test_rollback_restores_preceding_project_policy(tmp_path):
    """在 tmp_path 保存两个签发版本，回滚时恢复上一份完整策略并使旧代次失效，其他目录不能继承。"""
    lab = laboratory(tmp_path)
    workspace = tmp_path / "project"
    workspace.mkdir()
    with lab.store.transaction() as db:
        versions = []
        for number, status in enumerate(("superseded", "active"), 1):
            proposal = mutation("检查第" + str(number) + "种边界")
            signature = digest(Strategy.model_validate(proposal["strategy"]))
            versions.append(put(db, "evolution", dict(
                plan=dict(target="repair", project="form", workspace=project_fingerprint(workspace)), best=1,
                rounds=[dict(status="kept", digest=signature, proposal=proposal)], active_digest=signature,
                version=3, history=[], status=status, digest="a" * 64,
            )))
        old, active = versions
        put(db, "project_strategy", dict(id="form", epoch=2, stack=[old["id"], active["id"]]))
        assert active_stamp(db, "form", tmp_path) is None
        assert active_stamp(db, "form", workspace)["evolution"] == active["id"]
        rollback = Command.model_validate(command(active, "rollback"))
        decide(None, db, active, rollback)
        assert active["status"] == "rolled_back" and active["history"][0]["active"] == old["id"]
        restored = active_stamp(db, "form", workspace)
        assert current(db, "form")["epoch"] == restored["epoch"] == 3
        assert restored["evolution"] == old["id"] and restored["digest"] == old["active_digest"]
        assert restored["strategy"]["steps"][0]["text"] == "检查第1种边界"
        with pytest.raises(TaskError):
            decide(None, db, active, rollback)


def test_reservation_across_generations():
    """用固定模拟账单验证跨代费用与时间上限，确保提议和配对都不能把旧消耗清零。"""
    tariff = USD_TARIFF
    plan = Plan(source=Source(issue_id=uuid4()), dev_cases=["dev"], test_cases=["test"],
                max_cost_cents=tariff.reserve // (USD_PICOS // 100), max_seconds=100)
    receipts = dict(prompt_tokens=3, prompt_cache_hit_tokens=1, prompt_cache_miss_tokens=2,
                    completion_tokens=1, total_tokens=4)

    def begin(arm, seconds, charge):
        """为 arm 构造已执行 seconds 秒、已消费 charge 皮美元的新阶段，返回实际请求守卫。"""
        state = dict(active=dict(strategy=arm, run_id=arm), ledger=[], seconds=0, reason=None,
                     prior=dict(calls=0, seconds=seconds, charge=charge, tokens=0))
        return Guard(plan, state, dict, None, tariffs={arm: tariff})

    proposal = begin("generator", 0, 0)
    proposal.authorize("generator", 1, "evolution")
    assert proposal.settle("generator", 1, receipts, tariff.model) is None
    paid = proposal.records[0]["charge"]
    assert 0 < paid < tariff.reserve
    for arm, seconds, spent, reason in (
        ("baseline", 1, paid, "batch_cost_limit"),
        ("candidate", 100, 0, "batch_time_limit"),
        ("generator", 1, paid, "batch_cost_limit"),
    ):
        guard = begin(arm, seconds, spent)
        with pytest.raises(AgentStopped, match=reason):
            guard.authorize(arm, 1, "evolution" if arm == "generator" else "execution")
        assert not guard.records


def test_regressions_are_prioritized_and_anonymous():
    """退化样本排在普通失败之前，只向生成模型报告标记与前后变化，禁止泄漏题号和原始事件。"""
    records, pairs = [], []
    for index in range(14):
        key = "private-" + str(index)
        records.append(dict(run=key, reason="独立检查失败", events=[]))
        before = dict(delivery=index == 13, truth=index == 13, regression=True, calls=2, tokens=80)
        after = dict(before, run_id=key, delivery=False, truth=False)
        pairs.append(dict(case_id=key, baseline=before, candidate=after, loss=index == 13, triggered=True))
    result = feedback(dict(pairs=pairs, totals={}, triggered=14, improved=0), records)
    assert len(result["samples"]) == 10 and result["losses"] == 1
    assert result["samples"][0]["changes"]["delivery"] == [True, False]
    assert "private-" not in str(result)


@pytest.mark.parametrize(("stage", "ledger", "active", "saved", "expected"), [
    ("generate", [], None, None, "paused"),
    ("generate", [{"status": "reserved"}], None, None, "blocked"),
    ("dev", [], "slot", None, "blocked"),
    ("dev", [], "slot", "checkpoint", "paused"),
    ("dev", [{"status": "unknown"}], "slot", "checkpoint", "blocked"),
])
def test_interrupted_evolution(tmp_path, stage, ledger, active, saved, expected):
    """在 tmp_path 模拟 stage 阶段崩溃。核对账本 ledger、活动试次 active 及检查点 saved 对恢复状态 expected 的约束。"""
    lab = laboratory(tmp_path)
    with lab.store.transaction() as db:
        batch = put(db, "batch", dict(status="running", active=active, saved=saved, ledger=ledger))
        item = put(db, "evolution", dict(job="job", status="running", stage=stage, control=None, version=2,
                                         rounds=[dict(batch_id=batch["id"])], ledger=ledger if stage == "generate" else []))
        job = dict(id="job", evolution_id=item["id"], status="failed")
        reconcile(db, dict(job, id="stale"))
        assert get(db, "evolution", item["id"])["status"] == "running"
        reconcile(db, job)
        reconcile(db, job)
        state = get(db, "evolution", item["id"])
        assert state["status"] == expected and state["version"] == 3
        if stage == "dev":
            assert get(db, "batch", batch["id"])["status"] == expected
