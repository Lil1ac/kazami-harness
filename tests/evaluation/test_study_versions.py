"""用完全独立的合成题号验收工作台，测试不加载真实实验目录、凭据或容器。"""

import asyncio
import csv
from hashlib import sha256
import json

import httpx
import pytest

from agent_harness.evaluation import study_versions as view
from agent_harness.web.api import create_app
from agent_harness.web.config import WebConfig
from tests.helpers.models import configured_run

API = "/api/lab/versions/study"  # 本地工作台的固定发布入口。


def trial(batch, case, arm, repeat=1, *, resolved=False, delivered=False, complete=True, valid=True):
    """为 batch 的 case、arm、repeat 生成独立回执，分开指定评分、交付、计量与质量状态，默认首试失败。"""
    return dict(batch=batch, case=case, arm=arm, repeat=repeat, report=f"{batch}-{case}-{arm}-{repeat}",
                valid=valid, complete=complete, resolved=resolved, delivered=delivered,
                verified=None if arm == "M" or batch == "tickets" else delivered,
                calls=2, tokens=120 if complete else 60, tools=3, seconds=1.5,
                stop="final_answer" if delivered else "max_tool_calls", responses={"example": 2},
                patch="a" * 64)


@pytest.fixture
def experiment(tmp_path, monkeypatch):
    """将 tmp_path 设为模拟源码和运行根，返回公开摘要对象与函数，所有写入在夹具目录中。"""
    monkeypatch.setattr(view, "ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "evals" / view.STUDY
    folder.mkdir(parents=True)
    (tmp_path / ".runtime" / view.STUDY).mkdir(parents=True)
    plan = dict(study=view.STUDY, model="ecnu-plus", base="b" * 64, max_trials=50, max_calls=1000,
                phases=dict(dev1=4, ablation=8, formal=12, tickets=2),
                limits=dict(max_model_turns=20, max_tool_calls=20),
                cases=dict(dev=["d1", "d2"], ablation=["d1", "d2"], formal=["f1", "f2"], stability=["f1"]))
    raw = json.dumps(plan).encode()
    (folder / "protocol.json").write_bytes(raw)
    (tmp_path / ".runtime" / view.STUDY / "plan.json").write_bytes(raw)
    data = dict(protocol=sha256(raw).hexdigest(), requested="ecnu-plus", state="running", unsealed=False,
                active="formal", max_trials=50, max_calls=1000, calls=32, started=16, archives={"H0": plan["base"]},
                batches=[
                    dict(id="dev1", kind="development", arms=["H0", "H1"], planned=2, eligible=2,
                         repeats=1, started=4, finished=4),
                    dict(id="formal", kind="formal", arms=["H0", "Hstar", "M"], planned=3, eligible=2,
                         repeats=3, stable=1, started=12, finished=12),
                ],
                trials=[
                    trial("dev1", "d1", "H0", resolved=True), trial("dev1", "d1", "H1", delivered=True, resolved=True),
                    trial("dev1", "d2", "H0", valid=False), trial("dev1", "d2", "H1", complete=False),
                ])

    def save():
        """以当前夹具内存数据重建发布副本，不访问其他文件。"""
        (folder / "published.json").write_text(json.dumps(data), encoding="utf8")

    save()
    return data, save


def unseal(data):
    """把 data 置为已完成并加入全部正式试次，一条可判质量缺用量，一条质量无效。"""
    data.update(state="complete", unsealed=True, active=None)
    for arm in ("H0", "Hstar", "M"):
        delivered = arm == "Hstar"
        data["trials"].append(trial("formal", "f2", arm, valid=arm != "M"))
        for repeat in (1, 2, 3):
            data["trials"].append(trial("formal", "f1", arm, repeat, resolved=delivered, delivered=delivered,
                                        complete=not (arm == "Hstar" and repeat == 1)))


def test_official_release_counts_and_exports(tmp_path, experiment):
    """在临时工程 tmp_path 的 experiment 中对照解封前后的每个出口与统计分母。"""
    data, save = experiment
    sealed = view.read_study(tmp_path, "127.0.0.1")
    formal = sealed["batches"][1]
    assert formal["sealed"] and formal["finished"] == 12 and not formal["groups"] and not formal["comparisons"]
    for fmt in ("md", "json", "csv"):
        text = view.render_study(sealed, fmt)
        assert "formal-f1" not in text and "dev1-d2-H0" in text and "manual.pause" not in text
    unseal(data)
    save()
    public = view.read_study(tmp_path, "::1")
    first, second = public["batches"]
    assert first["groups"][0]["valid"] == 1 and first["comparisons"][0]["matched"] == 1
    baseline, candidate, mini = second["groups"]
    assert baseline["observed"] == candidate["observed"] == 2
    assert candidate["delivered"] == candidate["verified_delivery"] == 1
    assert candidate["complete"] == 1 and candidate["valid"] == 2
    assert candidate["stable"] == candidate["any3"] == candidate["all3"] == 1
    assert mini["verified"] is None and mini["observed"] == 2 and mini["valid"] == 1
    first_pair, mini_pair = second["comparisons"]
    assert first_pair["matched"] == 2 and first_pair["cost_matched"] == 1
    assert first_pair["delivered"]["wins"] == [dict(case="f1", repeat=1)]
    assert first_pair["delivered"]["delta_pp"] == 50 and mini_pair["matched"] == 1
    assert mini_pair["tokens"] is None and mini_pair["cost_matched"] == 0
    structured = json.loads(view.render_study(public, "json"))
    rows = list(csv.DictReader(view.render_study(public, "csv").lstrip("\ufeff").splitlines()))
    assert len(rows) == len(structured["trials"]) == 16
    assert "control" not in structured and json.loads(rows[0]["responses"]) == {"example": 2}
    assert "Hstar 对 H0" in view.render_study(public, "md")


def test_ablation_and_tickets_are_not_official_attempts(tmp_path, experiment):
    """在 tmp_path 的 experiment 中按轮比较消融，确保工单的交付与正式题及复验指标独立。"""
    data, save = experiment
    unseal(data)
    data["batches"].extend([
        dict(id="ablation", kind="ablation", arms=["Full", "Drop1"], planned=2, eligible=2,
             started=4, finished=4, repeats=2),
        dict(id="tickets", kind="tickets", arms=["H0", "Hstar"], planned=1, eligible=1,
             started=2, finished=2, repeats=1),
    ])
    data["started"] += 6
    data["calls"] += 12
    for arm in ("Full", "Drop1"):
        for repeat in (1, 2):
            passed = (arm == "Full") == (repeat == 2)
            data["trials"].append(trial("ablation", "d1", arm, repeat, resolved=passed, delivered=passed))
    data["trials"].extend([trial("tickets", "T01", arm) for arm in ("H0", "Hstar")])
    save()
    _, formal, drop, tickets = view.read_study(tmp_path, "127.0.0.1")["batches"]
    assert formal["groups"][0]["observed"] == 2
    assert drop["comparisons"][0]["delivered"]["wins"] == [dict(case="d1", repeat=2)]
    assert drop["comparisons"][0]["delivered"]["losses"] == [dict(case="d1", repeat=1)]
    assert tickets["groups"][0]["verified"] is None and tickets["comparisons"][0]["matched"] == 1


@pytest.mark.parametrize("change", [
    "extra", "duplicate", "wrong_case", "false_pass", "calls", "unknown_arms", "digest", "attempted_unseal",
    "premature_rows", "wrong_repetition", "formula", "negative_tools", "invalid_kind",
])
def test_reject_spoofed_results(tmp_path, experiment, change):
    """对 tmp_path 中 experiment 应用变造 change，严格拒绝所有越界输出。"""
    data, save = experiment
    row = data["trials"][0]
    if change == "extra":
        row["notes"] = "禁止发布正文"
    elif change == "duplicate":
        data["trials"][1] = row
    elif change == "wrong_case":
        row["case"] = "f1"
    elif change == "false_pass":
        row.update(delivered=True, resolved=False)
    elif change == "calls":
        row["responses"] = {"extra": 3}
    elif change == "unknown_arms":
        data["batches"][1]["arms"] = ["H0", "H1", "M"]
    elif change == "digest":
        data["protocol"] = "d" * 64
    elif change == "attempted_unseal":
        unseal(data)
        data["state"] = "running"
    elif change == "premature_rows":
        data["trials"].append(trial("formal", "f1", "H0"))
    elif change == "wrong_repetition":
        unseal(data)
        data["trials"][-1]["case"] = "f2"
    elif change == "formula":
        row["stop"] = "=FORMULA()"
    elif change == "invalid_kind":
        data["batches"][1]["kind"] = "development"
    else:
        row["tools"] = -1
    save()
    with pytest.raises(ValueError):
        view.read_study(tmp_path, "127.0.0.1")


def test_control_is_local_and_scoped(tmp_path, experiment, monkeypatch):
    """在 tmp_path 的 experiment 中检验目录、客户端、打包与标记所有权，以 monkeypatch 模拟桌面版。"""
    data, _ = experiment
    pause = view.StudyAction(protocol=data["protocol"], action="pause")
    resume = view.StudyAction(protocol=data["protocol"], action="resume")
    for project, ip in ((tmp_path, "203.0.113.9"), (tmp_path / "unrelated", "127.0.0.1")):
        assert not view.read_study(project, ip)["control"]["enabled"]
        with pytest.raises(ValueError):
            view.control_study(project, ip, pause)
    with monkeypatch.context() as patch:
        patch.setattr(view.sys, "frozen", True, raising=False)
        assert not view.read_study(tmp_path, "127.0.0.1")["control"]["enabled"]
        with pytest.raises(ValueError):
            view.control_study(tmp_path, "127.0.0.1", pause)
    marker = tmp_path / ".runtime" / view.STUDY / "manual.pause"
    marker.write_bytes(view.marker("0" * 64))
    with pytest.raises(ValueError):
        view.control_study(tmp_path, "127.0.0.1", resume)
    assert marker.read_bytes() == view.marker("0" * 64)
    marker.write_bytes(view.marker(data["protocol"]))
    (marker.parent / "plan.json").write_bytes(b"{}")
    with pytest.raises(ValueError):
        view.control_study(tmp_path, "127.0.0.1", resume)
    assert marker.exists()


def test_http_control_and_exports(tmp_path, experiment):
    """以 tmp_path 的 experiment 驱动真实 HTTP 路由与防跨源中间件，禁止任意模型流量。"""
    data, save = experiment

    def forbidden(request):
        """拦截任何发往模型的 request；测试中调用即失败。"""
        raise AssertionError("版本工作台不得发起模型调用")

    async def scenario():
        """只访问临时工程的控制与下载，验证安全暂停优先、无越界副作用和受控错误。"""
        config = WebConfig(project_dir=tmp_path, frontend_dist=tmp_path / "dist", worktrees_root=tmp_path / "trees")
        app = create_app(config, configured_run(), tmp_path / "runs", transport=httpx.MockTransport(forbidden))
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            before = (await client.get("/api/jobs")).json()
            get = (await client.get(API)).raise_for_status().json()
            assert get["control"]["enabled"] and get["batches"][1]["sealed"]
            for fmt in ("csv", "json", "md"):
                response = (await client.get(API + "/download/" + fmt)).raise_for_status()
                assert response.text == view.render_study(get, fmt)
            url = API + "/control"
            body = dict(action="pause", protocol=data["protocol"])
            assert (await client.post(url, json=body, headers={"origin": "https://outside.example"})).status_code == 403
            assert (await client.post(url, json=dict(body, action="start"))).status_code == 422
            assert (await client.post(url, json=dict(body, protocol="d" * 64))).status_code == 409
            assert (await client.post(url, json=body)).raise_for_status().json()["manual"]
            folder = tmp_path / ".runtime" / view.STUDY
            assert json.loads((folder / "manual.pause").read_bytes()) == dict(study=view.STUDY, protocol=data["protocol"])
            safety = folder / "safety.pause"
            safety.write_bytes(b"private")
            body["action"] = "resume"
            assert (await client.post(url, json=body)).status_code == 409
            assert (folder / "manual.pause").exists() and safety.read_bytes() == b"private"
            # 仅测试夹具模拟外部解除安全暂停；页面没有此接口。
            safety.unlink()
            assert not (await client.post(url, json=body)).raise_for_status().json()["manual"]
            assert not (folder / "manual.pause").exists()
            assert before == (await client.get("/api/jobs")).json()
            data["trials"][0]["secret"] = "private"
            save()
            for path in (API, API + "/download/csv", API + "/download/md", API + "/download/json"):
                response = await client.get(path)
                assert response.status_code == 409 and "private" not in response.text

    asyncio.run(scenario())
