"""离线验收单项研究从发布文件到 HTTP 的完整读取路径，不读取真实试次或调用模型。"""

import asyncio
import csv
from hashlib import sha256
import io
import json

import httpx
import pytest

from agent_harness.evaluation import single_study as view
from agent_harness.web.api import create_app
from agent_harness.web.config import WebConfig
from tests.helpers.models import configured_run

API = "/api/lab/versions/single"  # 只读的单项研究端点。


def write(folder, name, obj):
    """将合成 obj 写入夹具目录 folder 的 name 文件，返回写入字节的 SHA-256。"""
    raw = json.dumps(obj).encode()
    (folder / name).write_bytes(raw)
    return sha256(raw).hexdigest()


@pytest.fixture
def study(tmp_path, monkeypatch):
    """在 tmp_path 创建可变合成公告，monkeypatch 隔离项目根与签发摘要，返回目录、公告及统计。"""
    monkeypatch.setattr(view, "ROOT", tmp_path)
    folder = tmp_path / "evals" / view.STUDY
    folder.mkdir(parents=True)
    cases = [f"case-{n}" for n in range(12)]
    proto = write(folder, "protocol.json", dict(cases=dict(single=cases)))
    archives = {arm: str(n) * 64 for n, arm in enumerate(view.ARMS)}
    seal = write(folder, "seal.json", dict(archives=archives, protocol=proto))
    monkeypatch.setattr(view, "SEAL", seal)
    batch = dict(id="single", kind="development", arms=view.ARMS, planned=12, eligible=12, repeats=1,
                 started=48, finished=48)
    rows = [dict(arm=arm, batch="single", case=case, report=arm + case, repeat=1, valid=True, verified=True,
                 delivered=arm == "A", resolved=arm in ("A", "B"), complete=arm != "C", calls=1, tools=3,
                 stop="completed", seconds=2.5, responses={"test": 1}, tokens=20, patch="c" * 64)
            for case in cases for arm in view.ARMS]
    data = dict(protocol=proto, archives=archives, requested="ecnu-plus", state="complete", unsealed=True, active=None,
                max_trials=48, started=48, max_calls=2880, calls=48, batches=[batch], trials=rows)
    publication = write(folder, "published.json", data)
    effects = dict(publication=publication, groups=[
        dict(arm=a, reproduced=12, verified_valid=12, false_verified=0 if a in ("A", "B") else 12, budget_exit=0,
             triggered=None if a == "H0" else 6, reviewed=3 if a == "A" else None,
             supplemented=2 if a == "A" else None, offloaded=6 if a == "B" else None,
             reserved=4 if a == "C" else None, rejected=0 if a == "C" else None) for a in view.ARMS],
        pairs=[dict(arm=a, n=12, usage_n=0 if a == "C" else 12, input_delta_pct=None, uncached_delta_pct=None,
                    seconds_delta_pct=None, rereads_delta=None) for a in view.ARMS[1:]])
    write(folder, "mechanisms.json", effects)
    return folder, data, effects


@pytest.mark.parametrize("bad", ["digest", "pair", "slot", "count", "response", "pre_release", "extra", "stale"])
def test_single_refuses_drift(study, bad):
    """用 study 独立构造每种 bad 数据，内容漂移或封存期泄漏时必须整体拒绝展示。"""
    folder, data, effects = study
    if bad == "digest":
        data["archives"]["C"] = "f" * 64
    elif bad == "pair":
        effects["pairs"][0]["usage_n"] = 11
    elif bad == "slot":
        data["trials"][1]["case"] = "case-1"
    elif bad == "count":
        effects["groups"][0]["false_verified"] = 0
    elif bad == "response":
        data["trials"][0]["responses"]["test"] = 2
    elif bad == "pre_release":
        data.update(state="running", unsealed=False)
    elif bad == "extra":
        effects["groups"][0]["notes"] = "不应回显"
    else:
        data["trials"][0]["tokens"] = 60
    new = write(folder, "published.json", data)
    if bad != "stale":
        effects["publication"] = new
    write(folder, "mechanisms.json", effects)
    with pytest.raises(ValueError):
        view.read_single()


def test_single_endpoint(study, tmp_path):
    """用 study 发布封存前后两份数据，确认 tmp_path 的接口能正确导出且不会触发模型请求。"""
    folder, data, _ = study

    def forbidden(request):
        """请求 request 一旦离开本地测试服务便断言失败。"""
        raise AssertionError("只读接口不应外发请求")

    async def scenario():
        """从封存进度、解封、导出到错误文件，验证只读接口和计量分母，异常向测试框架传播。"""
        app = create_app(WebConfig(project_dir=tmp_path, frontend_dist=tmp_path / "dist",
                                   worktrees_root=tmp_path / "trees"), configured_run(), tmp_path / "runs",
                         transport=httpx.MockTransport(forbidden))
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            write(folder, "published.json", dict(data, state="ready", unsealed=False, trials=[]))
            sealed = (await client.get(API)).raise_for_status()
            assert sealed.headers["cache-control"] == "no-store"
            assert not sealed.json()["trials"] and not sealed.json()["effects"] and sealed.json()["batches"][0]["sealed"]
            assert (await client.get(API + "/download/csv")).is_error
            write(folder, "published.json", data)
            full = (await client.get(API)).raise_for_status().json()
            assert full["effects"]["groups"][1]["supplemented"] == 2
            a, b, c = full["batches"][0]["comparisons"]
            assert (a["reference"], b["reference"], c["reference"]) == ("H0",) * 3
            assert len(a["delivered"]["wins"]) == len(b["resolved"]["wins"]) == 12
            assert b["delivered"]["ties"] == c["matched"] == 12 and not c["cost_matched"]
            raw = (await client.get(API + "/download/csv")).raise_for_status().text
            assert len(list(csv.DictReader(io.StringIO(raw.lstrip("\ufeff"))))) == 48
            assert "A 对 H0" in (await client.get(API + "/download/md")).raise_for_status().text
            assert full == (await client.get(API + "/download/json")).raise_for_status().json()
            write(folder, "mechanisms.json", {"secret": "不应回显"})
            failed = await client.get(API)
            assert failed.is_error and "不应回显" not in failed.text

    asyncio.run(scenario())

