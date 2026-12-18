"""离线核对历史工单摘录，可选对本机原件验真并通过真实工单验收器回放 SSE 回归。"""

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[2]  # 路径固定在当前源码仓库，临时 Git 仓库放在其 .tmp 内。
BEFORE = "cad94284aca17685b1bbf41812d5b9b7657591b3"  # 此提交的增量解码器会拒绝 role:null。
STREAM = "src/agent_harness/providers/streaming.py"  # 两份快照之间唯一允许变化的源码文件。
SELECTOR = "tests/providers/test_streaming.py::test_fragmented_utf8_and_interleaved_tools_are_assembled"  # 基线、候选共用。
FIXED_SHA256 = "db46889abd5bff3e2af7bbf7bb594c90fd4e4f9de10fe98701920b58d1a02e03"  # 已知参考解的 UTF-8/LF 摘要。


def read_json(path: Path) -> dict | list:
    """读取 path 上的 UTF-8 JSON 原件；文件缺失或格式错误会终止回放。"""
    return json.loads(path.read_bytes())


def score(bucket: dict) -> list[int]:
    """将官方测试组 bucket 归纳为通过数、总数；两类结果均须存在。"""
    passed = len(bucket["success"])
    return [passed, passed + len(bucket["failure"])]


def extract(archive: Path, case: dict) -> dict:
    """从 archive 提取 case 的候选、独立探针与评分；原件版本不一致时拒绝套用结论。"""
    directory = archive / case["directory"]
    entry = read_json(directory / "entry.json")
    patch = hashlib.sha256((directory / "candidate.patch").read_bytes()).hexdigest()
    raw = (directory / "official.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != case["official_sha256"]:
        raise ValueError(f"{case['id']} 官方评分文件与冻结原件不一致")
    if patch != entry.get("patch_sha256", entry.get("submitted_sha256")):
        raise ValueError(f"{case['id']} 入口记录和候选不匹配")
    report = json.loads(raw)
    if report["patch_successfully_applied"] is not True or report["resolved"] is not False:
        raise ValueError(f"{case['id']} 官方补丁判定不符合该失败样本")
    tests = report["tests_status"]
    observations = {}
    if "probe" in case:
        probe = read_json(directory / case["probe"])
        if probe["patch_sha256"] != patch or entry["candidate"]["patch_sha256"] != patch:
            raise ValueError("独立探针与自选入口检查的候选不一致")
        if entry["baseline"]["script_sha256"] != entry["candidate"]["script_sha256"]:
            raise ValueError("自选入口的基线与候选使用了不同用例")
        observations = probe["observations"]
    return {
        "patch_sha256": patch, "self_check": entry["status"],
        "target": score(tests["FAIL_TO_PASS"]), "regression": score(tests["PASS_TO_PASS"]),
        "observations": observations,
    }


def diagnose(evidence: dict) -> str:
    """按故障用例、额外实测、回归的顺序定位 evidence 中的缺口；仅有自测时仍待核验。"""
    target, regression = evidence.get("target"), evidence.get("regression")
    if not evidence.get("patch_sha256") or not target or not target[1] or not regression or not regression[1]:
        return "unverified"
    results = [row["actual"] == row["expected"] for row in evidence.get("observations", {}).values()]
    if not target[0]:
        return "target_failed"
    if target[0] < target[1] or not all(results):
        return "partial"
    if regression[0] < regression[1]:
        return "regression_failed"
    return "verified" if results and evidence.get("self_check") == "verified" else "unverified"


def prepare_sse(root: Path) -> Path:
    """在独占临时目录 root 建立只含实际用例和必要源码的历史项目，返回已提交的 Git 根目录。"""
    from agent_harness.projects.integration_files import git

    source = root / "source"
    source.mkdir()
    (source / ".gitignore").write_bytes(b"__pycache__/\n.pytest_cache/\n")
    # 只复制当前用例、离线 HTTP 替身及直接依赖。历史解码器从 Git 原件提取，两侧其余内容相同。
    modules = (
        "__init__", "model_selection", "schemas", "guidance", "execution/budget", "hooks/models", "mcp/models",
        "permissions/models", "providers/__init__", "providers/base", "providers/chat", "providers/connection",
    )
    inputs = [f"src/agent_harness/{module}.py" for module in modules]
    for name in [*inputs, SELECTOR.partition("::")[0], "tests/helpers/models.py"]:
        destination = source / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((ROOT / name).read_bytes())
    (source / STREAM).write_bytes(git(ROOT, "show", f"{BEFORE}:{STREAM}"))
    git(source, "init", "-q")
    git(source, "add", ".")
    git(source, "-c", "user.name=Replay", "-c", "user.email=replay@example.invalid", "commit", "-qm", "fixture")
    return source


def verify_sse(row: dict) -> None:
    """核对 row 中同一用例在历史解码器上的真实异常与候选成功输出，证据不齐时阻止后续审批。"""
    before, after = row["baseline"], row["candidate"]
    if (row["status"] != "passed" or row["argv"][-1] != SELECTOR
            or before["exit_code"] != 1 or "ModelError" not in before["stdout"]
            or after["exit_code"] != 0 or "1 passed" not in after["stdout"]):
        raise ValueError(f"SSE 回放结果与预期不符：{row}")


def replay_sse(root: Path) -> None:
    """在临时目录 root 用真实工单验收器对照历史源码与本地候选，额外检查未绑定项的状态。"""
    from agent_harness.projects import ProjectManager, ProjectPreset
    from agent_harness.projects.issue_checks import run_issue_checks
    from agent_harness.schemas import RunLimits

    source = prepare_sse(root)
    manager = ProjectManager(root / "runs", root / "worktrees")
    preset = ProjectPreset(id="sse", label="流式角色字段", path=source, python_executable=sys.executable)
    review = manager.prepare(preset, uuid4())
    (Path(review.worktree) / STREAM).write_bytes((ROOT / STREAM).read_bytes())
    saved = manager.capture(review.run_id)
    if [item.path for item in saved.files] != [STREAM]:
        raise ValueError("候选差异不再是单个流式解码器文件")
    checks = {"role-null": ["python", "-m", "pytest", "-q", SELECTOR], "missing": []}
    result = asyncio.run(run_issue_checks(manager, saved, preset, RunLimits(), checks, uuid4()))
    row, missing = result["checks"]
    verify_sse(row)
    if missing["status"] != "unverified":
        raise ValueError("未配置检查不应被计为通过")
    print(f"SSE {BEFORE[:12]} ModelError (1) -> 当前解码器 1 passed (0) · 缺少命令 {missing['status']}")


class ReferenceModel:
    """只返回一次已知修复的写文件请求，所有磁盘操作均由真实运行器执行。"""

    def __init__(self, fixed: str) -> None:
        """接收已验证摘要的解码器正文 fixed；回放全程不加载模型连接或访问网络。"""
        self.fixed = fixed  # 固定本批正文，防止回放期间仓库编辑改变参考解。

    async def complete(self, messages: list[dict], tools: list[dict]):
        """根据 messages 中的工具回执决定是否结束，tools 仅提供协议定义，返回离线模型响应。"""
        from agent_harness.providers.base import ModelResponse, ToolCall

        if any(item["role"] == "tool" for item in messages):
            return ModelResponse(message={"role": "assistant", "content": "请验收流式解码器参考修复。"},
                                 tool_calls=[], finish_reason="stop", response_model="offline-reference")
        args = json.dumps({"path": STREAM, "content": self.fixed, "overwrite": True}, ensure_ascii=False)
        call = ToolCall("write-stream", "write_file", args)
        return ModelResponse(
            message={"role": "assistant", "content": None, "tool_calls": [
                {"id": call.call_id, "type": "function", "function": {"name": call.name, "arguments": args}},
            ]}, tool_calls=[call], finish_reason="tool_calls", response_model="offline-reference",
        )


async def replay_sse_http(root: Path) -> None:
    """在临时目录 root 通过工作台 HTTP 完成建单、验收、采纳与复验；任一步缺乏证据即停止。"""
    import httpx

    from agent_harness.projects import ProjectPreset
    from agent_harness.projects.integration_files import git
    from agent_harness.web.api import create_app
    from agent_harness.web.config import WebConfig
    from tests.helpers.permissions import trusted_config
    from tests.web.job_helpers import submit_run
    from tests.web.test_integrations_api import action, integration_finished

    fixed = (ROOT / STREAM).read_text(encoding="utf-8")
    if hashlib.sha256(fixed.encode()).hexdigest() != FIXED_SHA256:
        raise ValueError("当前解码器不再匹配已知参考解，请先核对版本")
    source = prepare_sse(root)
    original = (source / STREAM).read_text(encoding="utf-8")
    project = ProjectPreset(id="sse", label="流式解码", path=source, python_executable=sys.executable,
                            issue_argv={"空角色分片": ["python", "-m", "pytest", "-q", SELECTOR]},
                            test_argv=["python", "-m", "pytest", "-q", SELECTOR.partition("::")[0]])
    config = WebConfig(project_dir=root, frontend_dist=root / "dist", worktrees_root=root / "trees", projects=[project])
    app = create_app(config, trusted_config(local=True, tools=["read_file", "write_file"]),
                     root / "runs", model_client=ReferenceModel(fixed))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
    ) as client:
        response = await submit_run(client, json={
            "prompt": "修复流式响应增量中的空角色字段。", "project_id": project.id, "execution_mode": "isolated",
            "issue": {"verification_mode": "strict", "actual": "收到 role: null 抛出 ModelError", "expected": "沿用先前角色并完整组装工具参数",
                      "steps": "向真实解码器输入分包的 UTF-8 与交错工具调用",
                      "criteria": [{"id": "role-null", "text": "空角色分片不打断工具组装", "checks": ["空角色分片"]}]},
        })
        # 真实 pytest 子进程和 Git 建树在并发构建时可能超过轻量 HTTP 夹具的十秒超时。
        run_id = response.raise_for_status().json()["run_id"]
        async with asyncio.timeout(90):
            while (run := (await client.get("/api/runs/" + run_id)).raise_for_status().json())["active"]:
                await asyncio.sleep(.2)
        regression = run["result"]["verification"]
        if (run["result"]["execution_status"] != "completed" or not regression or regression["status"] != "passed"
                or [item["path"] for item in run["project"]["files"]] != [STREAM]):
            raise ValueError(f"运行未生成预期的单文件修复或项目回归失败：{regression}")
        path = f"/api/runs/{run['run_id']}"
        response = await client.post(path + "/issue/checks", json={"version": 0, "request_id": str(uuid4())})
        state = response.raise_for_status().json()
        row, = state["checks"]
        verify_sse(row)
        response = await client.post(path + "/issue/decision", json={"version": state["version"], "decision": "approve"})
        if response.raise_for_status().json()["decision"] != "approve" or (source / STREAM).read_text(encoding="utf-8") != original:
            raise ValueError("未批准参考修复或批准时已提前写回")
        identifier = str(uuid4())
        response = await client.post(path + "/integrations", json={"request_id": identifier, "target_id": project.id})
        response.raise_for_status()
        value = await integration_finished(client, identifier)
        if (value["status"] != "ready" or [item["path"] for item in value["files"]] != [STREAM]
                or value["source_patch_sha256"] != state["patch_sha256"]):
            raise ValueError(f"预览与已批准的单文件补丁不匹配：{value.get('last_job')}")
        response = await client.get(f"/api/integrations/{identifier}/file", params={"path": STREAM})
        preview = response.raise_for_status().json()
        if preview["target"] != original or preview["candidate"] != fixed or not preview["diff"]:
            raise ValueError("合并预览内容与已知的历史版本、参考解不一致")
        for operation in ("check_candidate", "apply", "check_target"):
            if operation == "apply" and git(source, "status", "--porcelain"):
                raise ValueError("确认写回之前临时目标已发生变化")
            (await action(client, value, operation)).raise_for_status()
            value = await integration_finished(client, identifier)
            if value["last_job"]["status"] != "completed":
                raise ValueError(f"采纳操作未完成：{value['last_job']}")
            if operation != "apply":
                check = value["checks"][-1]
                if (check["scope"] != operation.removeprefix("check_") or not check["applicable"]
                        or check["result"]["status"] != "passed" or check["result"]["exit_code"] != 0):
                    raise ValueError(f"采纳检查未通过：{check}")
        if (value["status"] != "applied" or git(source, "status", "--porcelain").decode().splitlines() != [f" M {STREAM}"]
                or (source / STREAM).read_text(encoding="utf-8") != fixed):
            raise ValueError("写回后临时仓库与单文件参考解不一致")
        print(f"SSE HTTP {BEFORE[:12]} -> {FIXED_SHA256[:12]} · 离线参考解 · ModelError (1) -> 1 passed (0)")
        print(f"项目回归 {regression['stdout'].strip().splitlines()[-1]} · 批准、单文件预览、候选检查、写回、目标复验通过")


def main() -> None:
    """默认检查随仓库摘录，--archive 指定当批原件，--sse 追加本机 Git 与真实子进程验证。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="指向 repository-comparison-20261118 的路径")
    parser.add_argument("--sse", action="store_true", help="通过工单验收器运行本仓库的 SSE 回归测试")
    parser.add_argument("--sse-http", action="store_true", help="在临时 Git 项目中用已知参考修复走完工单 HTTP 流程")
    args = parser.parse_args()
    for case in read_json(ROOT / "evals/issue-replay/cases.json"):
        facts = extract(args.archive, case) if args.archive else case["evidence"]
        status = diagnose(facts)
        if facts != case["evidence"] or status != case["expected"]:
            raise ValueError(f"{case['id']} 回放事实或诊断与摘录不一致")
        if diagnose({**facts, "target": None}) != "unverified":
            raise ValueError("缺少目标测试时仍给出了确定结论")
        targets, regressions = facts["target"], facts["regression"]
        print(case["id"], status, f"目标 {targets[0]}/{targets[1]}", f"回归 {regressions[0]}/{regressions[1]}",
              "自选入口", facts["self_check"])
    if args.sse or args.sse_http:
        (ROOT / ".tmp").mkdir(exist_ok=True)
    if args.sse:
        with tempfile.TemporaryDirectory(prefix="issue-replay-", dir=ROOT / ".tmp") as directory:
            replay_sse(Path(directory))
    if args.sse_http:
        import gc

        # 直接执行脚本时 Python 只会把 tests/helpers 加入模块路径，显式选用本仓库的 HTTP 测试辅助函数。
        sys.path.insert(0, str(ROOT))
        with tempfile.TemporaryDirectory(prefix="issue-http-", dir=ROOT / ".tmp") as directory:
            try:
                asyncio.run(replay_sse_http(Path(directory)))
            finally:
                # Windows 上先回收已结束的 HTTP 应用与 SQLite 循环引用，避免句柄阻碍临时目录清理。
                gc.collect()


if __name__ == "__main__":
    main()
