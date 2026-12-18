"""用本项目真实 SSE 旧版本和参考修复验证 PR 评分。候选反例与审阅意见预先构造，不调用模型。"""

import asyncio
import gc
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx

from agent_harness.evaluation.review_scoring import score
from agent_harness.projects import ProjectPreset
from agent_harness.projects.integration_files import git
from agent_harness.web.api import create_app
from agent_harness.web.config import WebConfig
from tests.helpers.permissions import trusted_config
from tests.helpers.replay_issues import BEFORE, FIXED_SHA256, ROOT, STREAM, prepare_sse


class OfflineOnly:
    """本例只接收录入的审阅意见，任何意外模型调用都应让回放失败。"""

    async def complete(self, messages, tools):
        """拒绝所有 messages 与 tools，不创建外部连接，预期流程不会调用此方法。"""
        raise AssertionError("审阅回放不得调用模型")


def commit(source: Path, title: str) -> str:
    """在专属临时仓库 source 提交已准备好的材料，title 区分样例版本，返回完整提交号。"""
    git(source, "add", ".")
    git(source, "-c", "user.name=Replay", "-c", "user.email=replay@example.invalid", "commit", "-qm", title)
    return git(source, "rev-parse", "HEAD").decode().strip()


def probe(source: Path) -> dict[str, bool]:
    """在 source 分别执行正常片段、空角色与独立边界检查，返回各项是否符合约定。"""
    results = {}
    for name in ("normal", "nullable", "invalid"):
        result = subprocess.run([sys.executable, "-I", "-B", name + ".py"], cwd=source, capture_output=True,
                                timeout=15, stdin=subprocess.DEVNULL)
        # 缺文件或依赖不能冒充预期的行为失败。
        if result.returncode and (result.returncode != 1 or b"AssertionError: role mismatch" not in result.stderr):
            raise ValueError(f"{name} 环境异常，请核对临时仓库及测试依赖。")
        results[name] = result.returncode == 0
    return results


def setup(root: Path) -> tuple[Path, dict]:
    """将回放项目写入独占的 root，返回仓库路径和实测的旧版状态，不改动原项目。"""
    source = prepare_sse(root)
    script = '''"""独立执行一组固定 SSE 输入，约定只允许省略、null 或 assistant。"""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).parent / "src"))

from agent_harness.providers.base import ModelError
from agent_harness.providers.streaming import StreamAssembler

for delta, expected in CASES:
    try:
        StreamAssembler(None).accept({"choices": [{"delta": delta}]})
        accepted = True
    except ModelError:
        accepted = False
    assert accepted == expected, "role mismatch"
'''
    # 公开题只复现 null。独立检查同时检查原故障及空字符串，防止宽泛的默认值掩盖错误。
    probes = {
        "normal": [({}, True), ({"role": "assistant"}, True)],
        "nullable": [({"role": None}, True)],
        "invalid": [({"role": None}, True), ({"role": ""}, False), ({"role": "other"}, False)],
    }
    for name, cases in probes.items():
        (source / (name + ".py")).write_text(script.replace("CASES", repr(cases)), encoding="utf-8")
    commit(source, "Freeze role checks")
    baseline = probe(source)
    assert baseline == dict(normal=True, nullable=False, invalid=False)
    return source, baseline


def revisions(source: Path) -> tuple[str, str, int, dict]:
    """在 source 构造一份过度放宽的候选并提交参考解，返回两版提交号、待审行号和实测证据。"""
    path = source / STREAM
    original = path.read_text(encoding="utf-8")
    old = 'delta.get("role", "assistant")'
    ambiguous = '(delta.get("role") or "assistant")'
    assert original.count(old) == 1
    candidate = original.replace(old, ambiguous)
    path.write_text(candidate, encoding="utf-8")
    trial = commit(source, "Controlled candidate accepting an empty role")
    partial = probe(source)
    assert partial == dict(normal=True, nullable=True, invalid=False)

    fixed = (ROOT / STREAM).read_text(encoding="utf-8")
    assert hashlib.sha256(fixed.encode()).hexdigest() == FIXED_SHA256
    path.write_text(fixed, encoding="utf-8")
    reference = commit(source, "Apply the verified local reference")
    repaired = probe(source)
    assert all(repaired.values())
    return trial, reference, candidate[:candidate.index(ambiguous)].count("\n") + 1, {
        "controlled_candidate": partial, "reference": repaired,
    }


async def request(client, path, **fields):
    """在离线 ASGI 客户端 client 向 path 发送 fields，返回成功的 JSON，拒绝吞掉接口错误。"""
    result = await client.post(path, json=fields)
    if result.status_code != 200:
        raise ValueError(f"{path} 处理失败：{result.text[:300]}")
    return result.json()


async def replay(root: Path) -> dict:
    """在 root 临时工作台建单，固定候选、参考修复和意见，再核对接口待判与预设语义判定。"""
    source, base = setup(root)
    project = ProjectPreset(id="sse", label="流式解码", path=source, python_executable=sys.executable,
                            test_argv=["python", "normal.py"],
                            issue_argv={"允许空值": ["python", "nullable.py"], "独立边界": ["python", "invalid.py"]})
    config = WebConfig(project_dir=root, frontend_dist=root / "dist", worktrees_root=root / "trees", projects=[project])
    app = create_app(config, trusted_config(local=True), root / "runs", model_client=OfflineOnly())
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost", trust_env=False,
    ) as client:
        # 先建单再提交反例，确保工单基线始终指向可复现的旧版本。
        draft = dict(verification_mode="strict", actual="收到 role 为 null 的 SSE 片段后中断", expected="仅允许省略、null 或 assistant",
                     steps="传入一条空角色增量", criteria=[dict(id="a", text="允许空值", checks=["允许空值"])])
        issue = await request(client, "/api/issues", project_id="sse", source="sse-1", draft=draft,
                              description="修复流式增量的空角色处理")
        trial, ref, line, checks = revisions(source)
        case = await request(client, "/api/lab/cases", project="sse", issue=issue["id"], title="SSE 空角色",
                             family="sse-null", reference=ref, candidate=trial, hidden="独立边界")
        detail = (await client.get("/api/lab/review-cases/" + case["id"])).raise_for_status().json()
        assert [item["file"] for item in detail["diff"]] == [STREAM]
        assert [item["file"] for item in detail["reference"]] == [STREAM]
        assert "invalid.py" not in str(detail)

        def comment(text: str, side: str = "after") -> dict:
            """将固定意见 text 锚定到候选第 line 行，side 为 before 时故意制造代码侧错误。"""
            return dict(path=STREAM, side=side, start=line, end=line, text=text)

        defect = comment("把空字符串也当成角色缺省，非法片段会被接收。")
        right = comment("使用 or 导致空串被替换为 assistant，规则只允许 null 和省略。")
        other = comment("这里的条件会重复拼接工具参数。")
        endpoint = "/api/lab/review-samples"
        sample = await request(client, endpoint, case_id=case["id"], revision=case["revision"],
                               defects=[defect], reviewed=True)
        reports = {}

        async def grade(name, opinions):
            """向仅收录入意见的接口提交 opinions，以 name 留存指标，返回可审计的未复核报告。"""
            key = str(uuid4())
            result = await request(client, endpoint + "/" + sample["id"] + "/score",
                                   request_id=key, findings=opinions, judge=False)
            assert result["judge"] is None and result["reviewer"] is None and result["issue"] == issue["id"]
            assert result["base"] == issue["base_commit"] and result["candidate"] == trial and result["reference"] == ref
            reports[name] = result["metrics"]
            return result

        await grade("no_findings", [])
        await grade("wrong_side", [comment(right["text"], "before")])
        await grade("location_only", [right])
        response = await grade("mixed", [right, right, other])
        assert reports["no_findings"]["false_negatives"] == 1
        assert reports["wrong_side"]["false_negatives"] == reports["wrong_side"]["false_positives"] == 1
        assert reports["location_only"]["location_hits"] == reports["location_only"]["pending_defects"] == 1
        assert reports["mixed"]["pending_findings"] == 3 and reports["mixed"]["root_hits"] == 0
        # 以下固定判定只调用本地纯函数，不回填工作台，也不把它们冒充模型产出的结论。
        different = score([defect], [other], {(0, 0): "different"})["metrics"]
        repeated = score([defect], response["findings"], {
            (0, 0): "same", (1, 0): "same", (2, 0): "different",
        })["metrics"]
        assert different["location_hits"] == different["false_negatives"] == different["false_positives"] == 1
        assert different["root_hits"] == 0
        assert repeated["root_hits"] == 1 and repeated["false_positives"] == 2
        return dict(source=BEFORE, reference_sha256=FIXED_SHA256, path=STREAM, line=line, model_calls=0,
                    behavior=dict(baseline=base, **checks), without_judge=reports,
                    preset_labels=dict(different=different, repeated=repeated))


def main() -> None:
    """在本项目 .tmp 的一次性仓库完成回放，输出可核对的 JSON，不保留测试工作台和 Git 仓库。"""
    if not __debug__:
        raise RuntimeError("回放必须启用断言。")
    (ROOT / ".tmp").mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="review-sse-", dir=ROOT / ".tmp") as directory:
        try:
            print(json.dumps(asyncio.run(replay(Path(directory))), ensure_ascii=False, indent=2))
        finally:
            gc.collect()  # Windows 下先释放 HTTP 服务的 SQLite 句柄。


if __name__ == "__main__":
    main()
