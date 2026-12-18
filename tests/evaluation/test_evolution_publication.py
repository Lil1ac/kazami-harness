"""自进化公告只读验收，全部使用临时合成快照，禁止模型请求。"""

import asyncio
import csv
import io
import json
from types import SimpleNamespace

import httpx
import pytest

from agent_harness.desktop.host import DesktopHost
from agent_harness.desktop.storage import PreferenceStore
from agent_harness.evaluation.evolution import publication
from agent_harness.web.api import create_app
from agent_harness.web.config import WebConfig
from agent_harness.web.service import WebServiceError
from tests.helpers.models import configured_run

INDEX = "/api/lab/evolutions"  # 研究随普通自进化任务目录读取。
DOWNLOAD = INDEX + "/study/download/"  # 仅允许三个固定格式，不接受文件路径。


@pytest.fixture
def study(tmp_path, monkeypatch):
    """用 monkeypatch 将公告隔离到 tmp_path，返回完成两轮开发与 24 道留出题的合成对照。"""
    monkeypatch.setattr(publication, "PUBLIC", tmp_path / "published.json")
    groups = []
    for arm, total, cost in (("A", 6, 8_400_000), ("C", 18, 3_600_000)):
        groups.append(dict(id=arm, n=24, delivered=total, correct=total + 1, undelivered=1,
                           losses=0, triggered=0 if arm == "A" else 18,
                           calls=60, tokens=720, seconds=123.0, cost=cost,
                           development_calls=12, development_tokens=240, development_cost=None,
                           policy=None if arm == "A" else arm.lower() * 64,
                           eligible=arm == "C", reasons=[]))
    return dict(
        title="配对对照", protocol="1" * 64, simulated=True, dev=12, holdout=24, done=108, max_trials=132,
        status="completed", reason=None, groups=groups,
        cases=[dict(id=f"case-{i}", A=i < 6, C=i < 18) for i in range(24)],
        patterns=[dict(label="未验证", before=2, after=1)],
        contrasts=[dict(name="C-A", wins=12, losses=0, delta=50, low=25, high=75, p=2 / 2**12)],
    )


@pytest.mark.parametrize("status", ["prepared", "running", "paused", "blocked"])
def test_progress_is_sealed(study, status):
    """检查每个非完成 status 下 study 仅发布进度，残余任意一类明细或直接导出均被拒绝。"""
    progress = dict(study, status=status, done=0 if status == "prepared" else 2,
                    cases=[], groups=[], contrasts=[], patterns=[])
    publication.PUBLIC.write_bytes(publication.snapshot(progress))
    assert publication.read_public() == progress
    with pytest.raises(ValueError):
        publication.snapshot(dict(progress, max_trials=228))
    for key in ("cases", "groups", "contrasts", "patterns"):
        with pytest.raises(ValueError):
            publication.snapshot({**progress, key: study[key]})
    for fmt in ("md", "json", "csv"):
        with pytest.raises(ValueError):
            publication.render(progress, fmt)


@pytest.mark.parametrize("field, wrong", [
    ("groups.0.tokens", -1), ("groups.0.seconds", float("nan")), ("groups.1.n", 3),
    ("groups.1.id", "B"), ("groups.1.losses", 1), ("groups.1.reasons", ["有退化"]), ("groups.1.cost", None),
    ("groups.1.tokens", 721), ("groups.1.undelivered", 0), ("groups.1.policy", "bad"),
    ("cases.1.id", "case-0"), ("cases.1.id", "=cmd"), ("cases.1.A", 0), ("cases.2.B", True),
    ("cases.1.patch", "私有答案"), ("done", 133), ("done", 59), ("holdout", 3), ("protocol", "abc"),
    ("title", "一行\n另一行"), ("contrasts.0.name", "B-A"), ("contrasts.0.name", "C-B"),
    ("contrasts.0.delta", -1), ("contrasts.0.wins", 1), ("contrasts.0.p", 0.05),
    ("contrasts.0.high", 49), ("patterns.0.before", 13), ("max_trials", 228),
])
def test_snapshot_rejects_drift(study, field, wrong):
    """将 study 中路径 field 的单一值改成 wrong，制作公告和直接导出均应拒绝漂移。"""
    item = study
    *parts, key = field.split(".")
    for part in parts:
        item = item[int(part) if isinstance(item, list) else part]
    item[key] = wrong
    with pytest.raises(ValueError):
        publication.snapshot(study)
    with pytest.raises(ValueError):
        publication.render(study, "json")


def test_only_one_pair(study):
    """核对 study 必须按 A、C 顺序发布，不能增加 B、重复比较或省略配对统计。"""
    a, c = study["groups"]
    for bad in (dict(study, groups=[c, a]), dict(study, groups=[a, dict(c, id="B"), c]),
                dict(study, contrasts=[]), dict(study, contrasts=study["contrasts"] * 2)):
        with pytest.raises(ValueError):
            publication.snapshot(bad)
        for fmt in ("md", "csv", "json"):
            with pytest.raises(ValueError):
                publication.render(bad, fmt)


def test_snapshot_and_exports(study):
    """核对 study 的校验和、封装、中文表格、费用分母和逐题导出，拒绝重复键与附件名注入。"""
    assert publication.read_public() is None
    raw = publication.snapshot(study)
    publication.PUBLIC.write_bytes(raw)
    assert publication.read_public() == study
    assert json.loads(publication.render(study, "json")) == study
    rows = list(csv.DictReader(io.StringIO(publication.render(study, "csv").decode("utf-8-sig"))))
    assert len(rows) == 24 and rows[6]["A"] == "False" and rows[6]["C"] == "True"
    assert list(rows[0]) == ["id", "A", "C", "simulated", "protocol", "A_interrupted_before_revision",
                             "study_spent_microcredits", "study_protected_test_disqualifications_json"]
    assert rows[0]["study_spent_microcredits"] == "" and rows[0]["study_protected_test_disqualifications_json"] == "[]"
    assert all(row["A_interrupted_before_revision"] == "False" for row in rows)
    assert all(row["simulated"] == "True" and row["protocol"] == study["protocol"] for row in rows)
    report = publication.render(study, "md").decode()
    assert "离线模拟" in report and "未计价" in report and "McNemar" in report
    assert "|0.150000|40.00|0.200000|" in report  # C 的平均费用、每次交付 Token 和费用。
    assert "|C-A|12|0|+50.00|" in report and "|未验证|2|1|" in report
    assert "共完成 108 次试验，上限 132 次" in report and "|题号|A|C|" in report
    assert "无法单独估计聚类的贡献" in report
    assert "敏感性分析" not in report and "修订前中断" not in report
    assert all(text not in report for text in ("普通进化", "|B|", "B-A", "C-B"))
    for bad in (raw.replace(b'"done":108', b'"done":132'), raw.replace(b'"done":108', b'"done":108,"done":108'),
                b'{"secret":true,' + raw[1:], b"[]", b"\x80", b"[" * 2000):
        publication.PUBLIC.write_bytes(bad)
        with pytest.raises(ValueError):
            publication.read_public()
    with pytest.raises(ValueError):
        publication.render(study, "md/../../secret")


def test_disqualified_round_progress(study):
    """合成 study 的淘汰代只公开计量，检查数据类型、进度上限、排序及公开字段白名单。"""
    item = dict(number=1, arm="candidate", trials=10, microcredits=42_000_001)
    progress = dict(study, status="paused", done=22, groups=[], contrasts=[], cases=[], patterns=[],
                    spent_microcredits=77_000_001, disqualified_rounds=[item])
    publication.PUBLIC.write_bytes(publication.snapshot(progress))
    assert publication.read_public() == progress
    with pytest.raises(ValueError, match="留出验收"):
        publication.render(progress, "json")
    for fields in (dict(done=21), dict(spent_microcredits=42_000_000), dict(spent_microcredits=None),
                   dict(spent_microcredits=True), dict(disqualified_rounds=[item, item], done=36,
                                                      spent_microcredits=99_000_000),
                   dict(disqualified_rounds=[dict(item, number=2), item], done=36, spent_microcredits=99_000_000)):
        with pytest.raises(ValueError):
            publication.snapshot({**progress, **fields})
    for invalid in (dict(number=0), dict(number=4), dict(number=True), dict(arm="C"), dict(microcredits=-1),
                    dict(trials=0), dict(trials=25), dict(path="private"), dict(delivery=True)):
        with pytest.raises(ValueError):
            publication.snapshot(dict(progress, done=48, disqualified_rounds=[{**item, **invalid}]))


def test_disqualified_round_exports(study):
    """合成 study 的两代淘汰开销已计入 C 组，报告与逐题文件均保留独立的 24 个留出题位。"""
    rounds = [dict(number=1, arm="candidate", trials=10, microcredits=1_250_001),
              dict(number=2, arm="baseline", trials=3, microcredits=1_000_000)]
    study.update(done=97, spent_microcredits=17_000_000, disqualified_rounds=rounds)
    study["groups"][0]["development_cost"] = 1_000_000
    study["groups"][1]["development_cost"] = 4_000_000
    assert json.loads(publication.render(study, "json")) == study
    report = publication.render(study, "md").decode()
    assert "累计已结算 17.000000 点" in report and "修改受保护的测试" in report
    assert "|1|候选策略|10|1.250001|" in report and "|2|父策略|3|1.000000|" in report
    rows = list(csv.DictReader(io.StringIO(publication.render(study, "csv").decode("utf-8-sig"))))
    assert len(rows) == 24 and all(row["study_spent_microcredits"] == "17000000" for row in rows)
    assert all(json.loads(row["study_protected_test_disqualifications_json"]) == rounds for row in rows)
    for fields in (dict(spent_microcredits=18_000_000), dict(done=72),
                   dict(disqualified_rounds=[dict(rounds[0], microcredits=4_000_001)])):
        with pytest.raises(ValueError):
            publication.snapshot({**study, **fields})


def test_recovered_first_a(study):
    """将合成 study 中 C 独有交付移到首题，核对主分析和排除该对后的差值分别使用正确分母。"""
    study.update(simulated=False, recovered_first_a=True, reason="提议字段校验失败，纠错通过。")
    with pytest.raises(ValueError):
        publication.snapshot(study)  # 中断的 A 不能记录为已交付。
    cases = study["cases"]
    cases[0], cases[6] = cases[6], cases[0]
    with pytest.raises(ValueError):
        publication.snapshot(dict(study, simulated=True))
    with pytest.raises(ValueError):
        publication.snapshot(dict(study, status="paused", cases=[], groups=[], patterns=[], contrasts=[]))
    publication.PUBLIC.write_bytes(publication.snapshot(study))
    assert publication.read_public() == study
    assert json.loads(publication.render(study, "json"))["recovered_first_a"] is True
    report = publication.render(study, "md").decode()
    assert "提议字段校验失败，纠错通过。" in report and "无法确认完整交付" in report
    assert "|case-6|未交付（修订前中断）|已交付|" in report and "|C-A|12|0|+50.00|" in report
    assert "剩余 23 对的完整交付率差值（C-A）为 +47.83 个百分点" in report
    rows = list(csv.DictReader(io.StringIO(publication.render(study, "csv").decode("utf-8-sig"))))
    assert rows[0]["A"] == "False" and rows[0]["A_interrupted_before_revision"] == "True"
    assert all(row["A_interrupted_before_revision"] == "False" for row in rows[1:])


def test_identical_winners(study):
    """C 未保留候选时即使与 A 独立采样得到不同分数，也不能归因于 study 的自进化。"""
    study["groups"][1].update(policy=None, triggered=0, eligible=False, reasons=["候选策略未触发。"])
    report = publication.render(study, "md").decode()
    assert "A 与 C 的最终策略相同" in report and "差异无法归因于自进化" in report


def test_no_delivery_or_pricing(study):
    """让 study 各组均未交付且没有计价，导出不应产生除零或把未知费用视作免费。"""
    for group in study["groups"]:
        group.update(delivered=0, correct=0, undelivered=0, cost=None, eligible=False, losses=0)
        if group["id"] != "A":
            group["reasons"] = ["完整交付数没有增加。"]
    for row in study["cases"]:
        row.update(A=False, C=False)
    for c in study["contrasts"]:
        c.update(wins=0, losses=0, delta=0, low=0, high=0, p=1)
    report = publication.render(study, "md").decode()
    assert "|未计价|—|未计价|" in report and "0.000000" not in report


def test_publication_http_and_desktop(study, tmp_path):
    """在 tmp_path 测试目录和桌面下载使用同一份 study，损坏公告不影响普通任务，下载不能越界。"""
    def forbidden(request):
        """若本地公告触发出站 request，立即终止测试，不发送任何请求。"""
        raise AssertionError("读取公告不得访问模型")

    async def scenario():
        """用临时 HTTP 服务与桌面宿主测试无公告、进行中、损坏和完成四种状态，结束后关闭服务。"""
        app = create_app(WebConfig(project_dir=tmp_path, frontend_dist=tmp_path / "dist",
                                   worktrees_root=tmp_path / "trees"), configured_run(), tmp_path / "runs",
                         transport=httpx.MockTransport(forbidden))
        host = DesktopHost(PreferenceStore(tmp_path / "desktop"), SimpleNamespace(), "offline")
        host.manager = app.state.manager
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            assert (await client.get(INDEX)).raise_for_status().json()["study"] is None
            progress = dict(study, status="running", groups=[], contrasts=[], cases=[], patterns=[],
                            spent_microcredits=21_000_000,
                            disqualified_rounds=[dict(number=1, arm="candidate", trials=2, microcredits=2_000_000)])
            for raw, expected in ((publication.snapshot(progress), progress), (b'{"secret":"private"}', None)):
                publication.PUBLIC.write_bytes(raw)
                result = (await client.get(INDEX)).raise_for_status()
                assert result.json()["study"] == expected and result.json()["items"] == []
                assert "private" not in result.text and result.headers["cache-control"] == "no-store"
                assert (await client.get(DOWNLOAD + "json")).is_error
                with pytest.raises(WebServiceError):
                    await host.artifact(DOWNLOAD + "json")
            publication.PUBLIC.write_bytes(publication.snapshot(study))
            assert (await client.get(INDEX)).raise_for_status().json()["study"] == study
            for fmt in ("md", "json", "csv"):
                url = DOWNLOAD + fmt
                response = (await client.get(url)).raise_for_status()
                assert response.headers["content-disposition"] == f'attachment; filename="evolution-v1.{fmt}"'
                assert response.headers["cache-control"] == "no-store"
                path = await host.artifact(url)
                assert path.is_relative_to(host.manager.runs_root / ".evaluation-exports")
                assert path.read_bytes() == response.content == publication.render(study, fmt)
            for suffix in ("csv?path=x", "%6dd", "md%23x", "json/extra", "md%2F..%2Fsecret", "zip"):
                assert (await client.get(DOWNLOAD + suffix)).is_error
                with pytest.raises(WebServiceError):
                    await host.artifact(DOWNLOAD + suffix)
            # 浏览器不会把片段发送给 HTTP 服务，桌面原始地址则可以直接拒绝。
            for bad in (DOWNLOAD + "json#x", DOWNLOAD + "md?", "https://example.com" + DOWNLOAD + "md"):
                with pytest.raises(WebServiceError):
                    await host.artifact(bad)

    asyncio.run(scenario())
