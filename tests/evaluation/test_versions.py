"""版本评测覆盖题单身份、分母、离线网页和评分桥的实际启动参数。"""

import asyncio
import json
from pathlib import Path
import runpy

import httpx
import pytest

from agent_harness.evaluation.versions import PUBLIC, comparison, read_report, validate_plan
from agent_harness.evaluation.repository import RepositoryEnvironment
from agent_harness.evaluation.grading import evaluate_candidate
from agent_harness.evaluation.protocol import Arm, Protocol
from agent_harness.evaluation.metrics import summarize
from tests.helpers.models import configured_run
from tests.web.test_issue_api import issue_app


def plan():
    """每次读取测试用协议副本，不修改冻结原件。"""
    return json.loads((PUBLIC / "protocol.json").read_bytes())


def test_versions_require_an_exact_schedule():
    """缺一题、重复占位或污染留出集都必须使协议无效。"""
    actual = plan()
    validate_plan(actual)
    assert len(actual["schedule"]) == 138
    assert len(actual["excluded"]) + actual["eligible"] == 500
    actual["schedule"][0] = actual["schedule"][1]
    with pytest.raises(ValueError):
        validate_plan(actual)
    actual = plan()
    actual["excluded"].append(actual["cases"][0]["instance_id"])
    with pytest.raises(ValueError):
        validate_plan(actual)
    actual = plan()
    slots = actual["schedule"]
    slots[:3], slots[12:15] = slots[12:15], slots[:3]
    with pytest.raises(ValueError, match="阶段"):
        validate_plan(actual)


def test_publication_requires_complete_evidence(tmp_path):
    """在 tmp_path 伪造一条没有证书的通过记录和一份错位协议，均须拦截。"""
    (tmp_path / "protocol.json").write_bytes((PUBLIC / "protocol.json").read_bytes())
    empty = read_report(tmp_path)
    assert empty["model_requests"] == 0 and all(r["pending"] == 30 for r in empty["summary"]["groups"])
    assert empty["readiness"] == dict(dev=0, formal=0, stability=0, slots=0)
    path = tmp_path / "offline.json"
    cases = {r["instance_id"]: {} for r in empty["cases"]}
    cases[empty["cases"][0]["instance_id"]]["status"] = "passed"
    path.write_text(json.dumps(dict(digest=empty["digest"], cases=cases)), encoding="utf8")
    with pytest.raises(ValueError, match="凭证"):
        read_report(tmp_path)
    path.write_text(json.dumps(dict(digest="unrelated", cases=cases)), encoding="utf8")
    with pytest.raises(ValueError, match="题单"):
        read_report(tmp_path)


@pytest.mark.parametrize("initial,current,removed", [
    ("existing", "existing", False), (None, "downloaded", True), (None, "replaced", False),
])
def test_image_ownership_on_failure(monkeypatch, initial, current, removed):
    """使用 monkeypatch 隔离 Docker，验证失败后仅回收初始 initial 缺失且当前 current 身份匹配的标签。"""
    driver = runpy.run_path(str(PUBLIC / "containers.py"))["process"]
    key = plan()["cases"][0]["instance_id"]
    tag = "swebench/sweb.eval.x86_64." + key.lower().replace("__", "_1776_") + ":latest"
    states, commands = iter([initial, current]), []

    def identity(image):
        """核对 image 属于本题，依次返回初始和结束时的镜像 ID。"""
        assert image == tag
        return next(states)

    async def failing(item, fact):
        """检查题目 item 和规格 fact 匹配，模拟评分时的环境异常。"""
        assert item["instance_id"] == key and fact["image"] == tag
        raise ValueError("模拟预检异常")

    def acquire(image, case):
        """在本地模拟下载题号 case 对应的 image，返回本轮新增身份和日志名。"""
        assert image == tag and case == key and initial is None
        return "downloaded", "fixture.log"

    def record(command, **options):
        """记录清理命令 command，检查选项 options 保留失败即停约束，不触碰真实镜像。"""
        assert options["check"]
        commands.append(command)

    monkeypatch.setitem(driver.__globals__, "identity", identity)
    monkeypatch.setitem(driver.__globals__, "acquire", acquire)
    monkeypatch.setitem(driver.__globals__, "precheck", failing)
    monkeypatch.setattr(driver.__globals__["subprocess"], "run", record)
    with pytest.raises(ValueError, match="模拟预检异常"):
        driver({"instance_id": key}, {"image": tag})
    assert commands == ([["docker", "image", "rm", "--no-prune", tag]] if removed else [])


def test_missing_arm_and_stability():
    """校准成绩独立，比较区分三次任一通过、三次全通过、未执行、环境故障和正常失败。"""
    cfg = plan()
    stable = next(r["instance_id"] for r in cfg["cases"] if r["stability"])
    dev = next(r["instance_id"] for r in cfg["cases"] if r["split"] == "dev")
    other = next(r["instance_id"] for r in cfg["cases"] if r["split"] == "test" and not r["stability"])

    def trial(key, arm, repeat, passed=True):
        """为题号 key、组 arm 和零起编号 repeat 创建是否通过 passed 的模拟评分。"""
        return dict(case_id=key, strategy=arm, repeat=repeat, success=False, execution_status="completed",
                    grade=dict(status="passed" if passed else "failed"), comparison_valid=True, needs_input=False,
                    known_tokens=40, usage_complete=True, duration_seconds=1, model_calls=1)

    trials = [trial(stable, arm, n, arm == "B" or n > 0) for arm in "BC" for n in range(3)]
    trials += [trial(dev, "C", 0), dict(trial(other, "C", 0), comparison_valid=False)]
    summary = comparison(cfg, trials)
    a, b, c = summary["groups"]
    assert a["pending"] == 30 and a["patch_pass_rate"] is None and a["all3"] is None
    assert b["all3"] == b["any3"] == b["successes"] == 1
    assert c["any3"] == 1 and c["all3"] == 0
    assert c["finished"] == 1 and c["patch_passes"] == 0 and c["pending"] == 28 and c["invalid"] == 1
    assert summary["patch_pairs"][-1]["losses"] == [stable] and summary["paired"] == []
    with pytest.raises(ValueError):
        comparison(cfg, trials + [trials[0]])


def test_check_tampering_stays_a_loss(tmp_path, monkeypatch):
    """候选更改受保护检查时依然进入解决率分母；独立解决与策略放行按不同规则记录。"""
    from agent_harness.evaluation import grading

    async def simulate(root, config, bundle, files, name):
        """按 name 模拟目标被替换，其余参数与正式检查接口一致，返回只读回执。"""
        if name == "hidden":
            return dict(status="blocked", candidate_changed_check=True, ms=0)
        return dict(status="passed", ms=0)

    monkeypatch.setattr(grading, "check", simulate)
    bundle = dict(settings=dict(commands={"regression": [], "hidden": []}), criteria=[])
    groups = [Arm(id="A"), Arm(id="B", workflow="plain")]
    item = asyncio.run(evaluate_candidate(tmp_path, None, bundle, {}, groups[0]))
    assert item["changed_check"] and item["valid"] and not item["truth"] and not item["allowed"]
    protocol = Protocol(name="独立评分", mode="agent", cases=["x", "y"], groups=groups)
    trials = [dict(case_id="x", strategy="A", repeat=0, delivery=False, ms=1, **item),
              dict(case_id="x", strategy="B", repeat=0, delivery=False, truth=True, valid=True, ms=2)]
    result = summarize(protocol, trials)
    assert result["groups"][0]["changed_checks"] == 1
    assert result["groups"][1]["solved"] == 1 and result["groups"][1]["delivered"] == 0
    assert result["pairs"][0]["metric"] == "truth" and result["pairs"][0]["delta"] == 1


def test_version_http_and_exports(tmp_path):
    """在 tmp_path 临时工作台核对 API、逐题导出、空态和不泄漏原件。"""
    async def check():
        """执行只读 ASGI 访问，确保请求前后的队列相同。"""
        app = issue_app(tmp_path)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            before = (await client.get("/api/jobs")).json()
            data = (await client.get("/api/lab/versions")).raise_for_status().json()
            assert data == read_report()
            assert data["model_requests"] == sum(t["calls"] for t in data["development"]["trials"])
            assert data["model_requests"] >= 446
            assert len(data["cases"]) == 34 and all(r["script"] for r in data["cases"])
            passed = [r for r in data["cases"] if r["status"] == "passed"]
            assert data["readiness"]["slots"] == sum(9 if r["stability"] else 3 for r in passed)
            for fmt in ("csv", "json", "md", "trials"):
                result = (await client.get("/api/lab/versions/download/" + fmt)).raise_for_status()
                assert data["cases"][0]["instance_id"] in result.text
                assert all(s not in result.text for s in ("problem_statement", "test_patch", "candidate.patch"))
            assert before == (await client.get("/api/jobs")).json()

    asyncio.run(check())


def test_isolated_grader_uses_utf8(tmp_path, monkeypatch):
    """使用 tmp_path 模拟 Windows 双向评分，核验规格生成和日志解析都隔离模块加载并启用 UTF-8。"""
    env = RepositoryEnvironment(dict(base_commit="a" * 40), tmp_path, configured_run(), Path("fake-python"))
    calls = []

    async def checked(argv, seconds=600):
        """只记录 argv 后抛出哨兵异常，不消耗 seconds 的进程预算。"""
        calls.append(argv)
        raise RuntimeError("已拦截")

    async def container(*args):
        """对隔离容器参数 args 固定返回一次可解析退出，不连接 Docker。"""
        return dict(exit_code=0)

    monkeypatch.setattr(env, "checked", checked)
    monkeypatch.setattr(env, "container", container)
    with pytest.raises(RuntimeError, match="已拦截"):
        asyncio.run(env.prepare())
    env.spec = {"script": "exit 0"}
    with pytest.raises(RuntimeError, match="已拦截"):
        asyncio.run(env.grade("", tmp_path / "result"))
    assert len(calls) == 2 and all(c[1:4] == ["-I", "-X", "utf8"] for c in calls)
