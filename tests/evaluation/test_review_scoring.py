"""以真实题库与固定模型响应验证独立审阅、定位配对和不可判定项。"""

import asyncio
import json
from uuid import uuid4

import httpx

from agent_harness.providers.base import ModelResponse
from tests.web.test_issue_api import issue_app


def span(text="根因标签不能发给审阅模型", line=3, *, path="calc.py", side="after"):
    """构造 path 在 side 侧第 line 行的标注或意见，text 为判断依据。"""
    return dict(path=path, side=side, start=line, end=line, text=text)


def test_one_to_one_and_unknowns():
    """重复命中只能算一次；不同侧、不同文件和无结论分别计数，避免夸大根因命中。"""
    from agent_harness.evaluation.review_scoring import score

    labels = [span(), span(line=2), span(line=1), span(line=3, side="before")]
    findings = [span("部分覆盖"), span("重复报告"), span("不确定", 2), span("同文件错因", 1),
                span("别的文件", path="other.py")]
    report = score(labels, findings, {(0, 0): "same", (1, 0): "same", (2, 1): "unknown", (3, 2): "different"})
    assert report["metrics"] == {
        "defects": 4, "findings": 5, "location_hits": 3, "root_hits": 1,
        "false_positives": 3, "false_negatives": 2, "pending_findings": 1, "pending_defects": 1,
    }
    assert score([], findings, {})["metrics"]["false_positives"] == 5
    # 一条范围较大的意见同时覆盖两个根因，优先为第二条只覆盖一个根因的意见留出对应关系。
    result = score(labels[:2], [dict(span(line=2), end=3), span()], {(0, 0): "same", (0, 1): "same", (1, 0): "same"})
    assert result["metrics"]["root_hits"] == 2
    # 复核前，若宽意见可改配第二个缺陷，窄意见就能接替第一个。不能抢先宣判误报和漏报。
    candidate = [dict(span(line=2), end=3), span()]
    unsure = score(labels[:2], candidate, {(0, 0): "same", (0, 1): "unknown", (1, 0): "same"})
    assert unsure["metrics"]["pending_defects"] == unsure["metrics"]["pending_findings"] == 1
    assert unsure["metrics"]["false_positives"] == unsure["metrics"]["false_negatives"] == 0
    rejected = score(labels[:2], candidate, {(0, 0): "same", (0, 1): "different", (1, 0): "same"})
    assert rejected["metrics"]["false_positives"] == rejected["metrics"]["false_negatives"] == 1
    assert rejected["metrics"]["pending_findings"] == rejected["metrics"]["pending_defects"] == 0


class Reviewer:
    """记录独立请求的离线模型。可以模拟非法 Judge 回应，不接入任何付费服务。"""

    def __init__(self):
        """初始化请求记录，默认给出明确根因结论。"""
        self.calls = []  # 单次对话输入，便于核对标签隔离。
        self.broken = False  # 为真时模拟判定编号越界。

    async def complete(self, messages, tools):
        """根据两条独立 messages 和空工具清单 tools 返回受控的审阅或复核结果。"""
        assert len(messages) == 2 and not tools
        self.calls.append(messages)
        facts = json.loads(messages[1]["content"])
        if "pairs" in facts:
            data = {"verdicts": [{"pair": 90 if self.broken else 0, "verdict": "same", "reason": "都指出边界漏判"}]}
        else:
            data = {"findings": [span("漏掉边界"), span("无关意见", 1, side="before")]}
        return ModelResponse(message={"role": "assistant", "content": json.dumps(data)}, tool_calls=[],
                             finish_reason="stop", response_model="offline-review")


def test_review_protocol(tmp_path):
    """在 tmp_path 运行两个独立模型阶段和异常恢复，检查隐私、确认与幂等。"""
    asyncio.run(review_protocol(tmp_path))


async def review_protocol(root):
    """在 root 的本地工单应用冻结标签后调用 HTTP 接口，确认失败结果不会冒充命中。"""
    app = issue_app(root)
    model = Reviewer()
    app.state.manager._model_client = model
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
    ) as client:
        cases = (await client.post("/api/lab/examples/validation")).json()
        case = cases[0]
        base = "/api/lab/review-samples"
        detail = (await client.get("/api/lab/review-cases/" + case["id"])).json()
        assert detail["diff"][0]["file"] == "calc.py"
        assert "private.py" not in str(detail)
        body = dict(case_id=case["id"], revision=case["revision"], defects=[span()], reviewed=True)
        for changes in (dict(reviewed=False), dict(revision="changed"), dict(defects=[span(line=100)])):
            assert (await client.post(base, json={**body, **changes})).status_code == 409
        sample = await client.post(base, json=body)
        assert sample.status_code == 200, sample.text
        path = base + "/" + sample.json()["id"] + "/score"
        data = {"request_id": str(uuid4()), "judge": True, "confirmed": True}
        assert (await client.post(path, json={**data, "confirmed": False})).status_code == 409
        assert not model.calls
        scored = await client.post(path, json=data)
        assert scored.status_code == 200, scored.text
        report = scored.json()
        assert report["metrics"]["root_hits"] == 1 and report["metrics"]["false_positives"] == 1
        assert "根因标签不能发给审阅模型" not in str(model.calls[0])
        assert "根因标签不能发给审阅模型" in str(model.calls[1])
        assert "private.py" not in str(model.calls)
        assert (await client.post(path, json=data)).json() == report
        assert (await client.post(path, json={**data, "findings": []})).status_code == 409
        assert len(model.calls) == 2
        model.broken = True
        second = (await client.post(path, json={**data, "request_id": str(uuid4()), "findings": [span("边界")]})).json()
        assert second["metrics"]["pending_defects"] == 1
        assert second["metrics"]["false_negatives"] == 0 and second["judge_error"]
        clean = (await client.post(path, json={"request_id": str(uuid4()), "findings": []})).json()
        assert clean["metrics"]["false_negatives"] == 1 and len(model.calls) == 3
        assert (await client.get("/api/lab/review-reports/" + report["id"])).json() == report
        assert len((await client.get(base)).json()["reports"]) == 3

        # 覆盖到真实根因，但区间超出文件的意见必须标为误报，不能送给 Judge。
        invalid = (await client.post(path, json={**data, "request_id": str(uuid4()),
                                                "findings": [dict(span("跨出文件", 1), end=80)]})).json()
        assert invalid["metrics"]["location_hits"] == 0
        assert invalid["metrics"]["false_positives"] == invalid["metrics"]["false_negatives"] == 1
        assert not invalid["findings"][0]["valid_position"] and len(model.calls) == 3
        await verify_desktop_export(root, app.state.manager, report)


async def verify_desktop_export(root, manager, report):
    """在 root 下读取 manager 已确认的 report，桌面导出与网页同源且不接受自定义路径。"""
    from types import SimpleNamespace

    import pytest
    from agent_harness.desktop.host import DesktopHost
    from agent_harness.desktop.storage import PreferenceStore
    from agent_harness.web.service import WebServiceError

    host = DesktopHost(PreferenceStore(root / "desktop"), SimpleNamespace(), "offline")
    host.manager = manager
    url = "/api/lab/review-reports/" + report["id"]
    source = await host.artifact(url)
    assert source.is_relative_to(manager.runs_root / ".evaluation-exports")
    assert json.loads(source.read_text("utf-8")) == report
    for invalid in [url + "?file=x", url + "#x", "https://example.org" + url, url + "/extra"]:
        with pytest.raises(WebServiceError):
            await host.artifact(invalid)


def test_pending_matches_small_exhaustive_oracle():
    """穷举三条意见和三个缺陷的 3⁹ 种关联，用所有合法配对核对最大命中和待决端点。"""
    from itertools import combinations, product
    from agent_harness.evaluation.review_scoring import matching, unresolved

    size = 3  # 覆盖连续两次重新指派后才能命中的情况，空边也能模拟更小的图。
    edges = list(product(range(size), repeat=2))
    # 独立枚举全部合法配对，不复用被测的增广路径算法。
    options = [set(pairs) for count in range(size + 1) for pairs in combinations(edges, count)
               if len({i for i, _ in pairs}) == len({j for _, j in pairs}) == count]
    for cases in product(["absent", "unknown", "same"], repeat=len(edges)):
        table = dict(zip(edges, cases, strict=True))
        known = [pair for pair in edges if table[pair] == "same"]
        possible = [pair for pair in edges if table[pair] != "absent"]
        certain = matching(known)
        assert len(certain) == max(len(pairs) for pairs in options if pairs.issubset(known))
        used_f, used_d = set(certain.values()), set(certain)
        expected_f, expected_d = set(), set()
        for option in options:
            if len(option) <= len(certain) or not option.issubset(possible):
                continue
            findings, defects = {i for i, _ in option}, {j for _, j in option}
            if used_f <= findings and used_d <= defects:
                expected_f.update(findings - used_f)
                expected_d.update(defects - used_d)
        assert unresolved(possible, certain) == (expected_f, expected_d), table
