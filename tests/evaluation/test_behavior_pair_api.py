"""使用本地合成报告核对行为对照的列表、详情、刷新及网页和桌面脱敏导出。"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from agent_harness.desktop.host import DesktopHost
from agent_harness.desktop.storage import PreferenceStore
from agent_harness.web.evaluations import install_evaluation_routes
from agent_harness.web.service import WebServiceError


PRIVATE = "PRIVATE-OBSERVATION-<script>"  # 只允许保留在合成的磁盘原件中。
PAIR = {  # 合规的七个状态字段，额外字段不能改变投影。
    "primary": "passed", "neighbor": "failed", "kind": "preserve", "timing": "before",
    "reason": "none", "version": 1, "feedback": True,
}


def trial(pair: object) -> dict:
    """把任意 pair 嵌入试次，返回带多处隐私诱饵的冻结记录；每次分配一个独立运行编号。"""
    fact = {"status": "failed", "command": PRIVATE, "output": PRIVATE, "observations": {"name": PRIVATE}}
    return {
        "run_id": str(uuid4()), "success": False, "grade": {"status": "failed", "stdout": PRIVATE},
        "host_entry": {"status": "error", "output": PRIVATE},
        "entry": {
            "status": "unverified", "entry_kind": "self", "baseline": fact, "candidate": fact,
            "behavior_pair": pair, "comparison": {"output": PRIVATE}, "next_action": PRIVATE,
            "preview": PRIVATE, "repro_paths": [PRIVATE], "files": [PRIVATE], "baseline_reuses": 1,
            "execution_requests": {"before_baseline": 1, "before_verification": 2, "after_verification": 0,
                                   "injected": PRIVATE},
        },
    }


def prepare(root: Path, trials: list[dict], *, internal: bool = False) -> tuple[TestClient, Path, str]:
    """在隔离 root 下写入 trials 并安装真实只读路由，返回客户端、报告路径与详情 URL。

    internal 默认为可见，设为真时测试内部报告不能从列表或新导出通道取得。
    """
    identifier = str(uuid4())
    path = root / ".evaluations" / identifier / "report.json"
    path.parent.mkdir(parents=True)
    data = {
        "id": identifier, "name": "离线观察", "created_at": "2026-01-01", "state": "completed",
        "mode": "fixture", "model": "local", "summary": {}, "experiment": {}, "trials": trials,
        "internal": internal,
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    app = FastAPI()
    install_evaluation_routes(app, SimpleNamespace(runs_root=root))
    return TestClient(app), path, "/api/evaluations/" + identifier


def test_list_refresh_and_export_only_public_pair(tmp_path: Path) -> None:
    """在 tmp_path 刷新同一份报告，验证界面与附件读到同一版本且原件字节不因读取而变化。"""
    record = trial({**PAIR, "source": PRIVATE, "patch": PRIVATE, "observations": [PRIVATE]})
    client, path, url = prepare(tmp_path, [record])
    with client:
        index = client.get("/api/evaluations")
        assert index.json()["items"][0]["id"] == path.parent.name
        assert "trials" not in index.json()["items"][0] and PRIVATE not in index.text
        assert index.headers.get("cache-control") == "no-store"
        for version, state in enumerate(("failed", "passed", "missing", "stale", "pending", "error"), 1):
            pair = dict(PAIR, version=version, neighbor=state, feedback=version == 1)
            data = json.loads(path.read_bytes())
            data["trials"][0]["entry"]["behavior_pair"].update(pair)
            path.write_text(json.dumps(data), encoding="utf-8")
            before = path.read_bytes()
            detail = client.get(url)
            assert detail.status_code == 200 and PRIVATE not in detail.text
            assert detail.headers["cache-control"] == "no-store"
            row = detail.json()["trials"][0]
            assert row["entry"]["behavior_pair"] == pair and row["entry"]["baseline_reuses"] == 1
            assert row["entry"]["execution_requests"]["after_verification"] == 0
            assert row["entry"]["baseline"] == row["entry"]["candidate"] == {"status": "failed"}
            assert row["host_entry"] == {"status": "error"} and row["grade"] == {"status": "failed"}
            download = client.get(url + "/behavior-pairs.json")
            assert download.status_code == 200 and download.headers["cache-control"] == "no-store"
            assert download.headers["content-disposition"] == f'attachment; filename="behavior-pairs-{path.parent.name}.json"'
            assert download.json() == {"id": path.parent.name, "trials": [
                {"run_id": record["run_id"], "entry": {"behavior_pair": pair}},
            ]}
            assert path.read_bytes() == before


def test_injected_and_malformed_pairs_do_not_leak_or_create_coverage(tmp_path: Path) -> None:
    """在 tmp_path 构造错类型和注入数据，拒绝整项伪造记录且不得回退到原始入口序列化。"""
    bad = [None, [], PRIVATE, {}, {"primary": "passed"}]
    bad.extend({**PAIR, key: value} for key, value in [
        ("primary", PRIVATE), ("neighbor", [PRIVATE]), ("kind", {}), ("timing", "before\n" + PRIVATE),
        ("reason", PRIVATE), ("version", True), ("version", 0), ("version", -1), ("version", 1.5),
        ("version", "1"), ("version", 2**53), ("feedback", 1), ("feedback", "false"),
    ])
    records = [trial(value) for value in bad]
    records[0]["entry"].update(status=PRIVATE, entry_kind=[PRIVATE], baseline_reuses=PRIVATE,
                               execution_requests={"before_baseline": PRIVATE}, baseline={"status": [PRIVATE]})
    client, _, url = prepare(tmp_path, records)
    with client:
        detail = client.get(url)
        assert detail.status_code == 200 and PRIVATE not in detail.text
        assert all("behavior_pair" not in row["entry"] for row in detail.json()["trials"])
        assert client.get(url + "/behavior-pairs.json").status_code == 404


def test_old_and_internal_reports_have_no_new_export(tmp_path: Path) -> None:
    """在 tmp_path 验证未启用机制的原始详情仍可读取，内部报告和未知编号不开放新下载。"""
    old = trial(None)
    del old["entry"]["behavior_pair"]
    client, _, url = prepare(tmp_path, [old])
    with client:
        assert client.get(url).json()["trials"] == [old]
        assert client.get(url + "/behavior-pairs.json").status_code == 404
        assert client.get(f"/api/evaluations/{uuid4()}/behavior-pairs.json").status_code == 404
    client, _, url = prepare(tmp_path / "private", [trial(PAIR)], internal=True)
    with client:
        assert client.get("/api/evaluations").json()["items"] == []
        assert "behavior_pair" not in client.get(url).json()["trials"][0]["entry"]
        assert client.get(url + "/behavior-pairs.json").status_code == 404


def test_mixed_report_export_rejects_untrusted_identifiers(tmp_path: Path) -> None:
    """用 tmp_path 混排有效、未登记和无效试次，只导出合规记录，运行编号注入须安全报错。"""
    good = trial(PAIR)
    legacy = trial(None)
    del legacy["entry"]["behavior_pair"]
    other = trial(PAIR)
    other["entry"]["entry_kind"] = "api"
    client, path, url = prepare(tmp_path, [legacy, good, trial({**PAIR, "reason": PRIVATE}), other])
    with client:
        assert client.get(url).json()["trials"][0] == legacy
        download = client.get(url + "/behavior-pairs.json")
        assert download.json()["trials"] == [{"run_id": good["run_id"], "entry": {"behavior_pair": PAIR}}]
        data = json.loads(path.read_bytes())
        data["trials"][1]["run_id"] = PRIVATE
        path.write_text(json.dumps(data), encoding="utf-8")
        invalid = client.get(url + "/behavior-pairs.json")
        assert invalid.status_code == 503 and PRIVATE not in invalid.text


def test_desktop_uses_same_bytes_and_denies_unregistered_urls(tmp_path: Path) -> None:
    """在 tmp_path 比较桌面受控缓存与网页附件的字节，拒绝站外 URL、附加参数和伪路径。"""
    root = tmp_path / "records"
    client, path, url = prepare(root, [trial(PAIR)])
    target = url + "/behavior-pairs.json"
    host = DesktopHost(PreferenceStore(tmp_path / "desktop"), SimpleNamespace(), "offline")
    host.manager = SimpleNamespace(runs_root=root)
    with client:
        source = asyncio.run(host.artifact(target))
        assert source.is_relative_to(root / ".evaluation-exports")
        assert source.read_bytes() == client.get(target).content
        assert sorted(path.parent.iterdir()) == [path]
        for address in [target + "?file=x", target + "#x", "https://example.org" + target, target + "/extra"]:
            with pytest.raises(WebServiceError):
                asyncio.run(host.artifact(address))
        source.write_text("tampered", encoding="utf-8")
        with pytest.raises(WebServiceError):
            asyncio.run(host.artifact(target))
        assert client.get(target).json()["trials"][0]["entry"]["behavior_pair"] == PAIR
