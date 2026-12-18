"""隔离核对新宿主转接工单的模块身份和回执。仅使用合成输入，不接触实验目录。"""

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, Mock
from uuid import uuid4


def test_ticket_binding(tmp_path: Path) -> None:
    """在独立解释器的 tmp_path 模拟工单执行与收据复核，避免旧驱动的顶层导入影响其他测试。"""
    env = {k: os.environ[k] for k in ("PATH", "PATHEXT", "SYSTEMROOT", "WINDIR") if k in os.environ}
    env.update(TEMP=str(tmp_path), TMP=str(tmp_path))
    for outcome in ("passed", "no_changes"):
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()), "--fixture", outcome],
            env=env, cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=60, check=False,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "fixture-ok"


def _guard(event, args):
    """检查子进程审计事件 event 和参数 args，禁止外部命令、网络和真实实验文件访问。"""
    if event in ("subprocess.Popen", "os.system", "socket.connect", "socket.getaddrinfo"):
        raise AssertionError("测试不得发起外部调用")
    if event not in ("open", "os.listdir", "os.scandir") or not args or not isinstance(args[0], (str, bytes)):
        return
    path = Path(os.fsdecode(args[0]))
    if ".runtime" in path.parts or path.name.lower() in {
        ".env", "protocol.json", "published.json", "selection.json", "seal.json", "ecnu.toml", "plan.json",
    }:
        raise AssertionError("测试不得访问封存材料")


def _fixture(r, tp, root: Path):
    """在独立临时目录 root 生成满足 r 和 tp 接口的占位证书，返回证书、合成输入及初始文件。"""
    image = "sha256:" + "1" * 64
    shared = {"schema": tp.SCHEMA, "suite_sha256": tp.SUITE}
    text, base = "synthetic-input", {"example.txt": "before\n"}
    catalog, preflight = [], []
    for i in range(12):
        key = f"T{i + 1:02d}"
        catalog.append(dict(ticket_id=key, category=("feature", "bugfix", "refactor", "resume")[i // 3],
                            issue_sha256=r.sha(text.encode()), baseline_sha256=r.sha(tp.canonical(base))))
        preflight.append(dict(ticket_id=key, passed=True, regression_count=1, target_count=1))
    certificate = dict(goal=r.GOAL, image=image, probe=True, catalog=dict(shared, cases=catalog),
                       preflight=dict(shared, passed=True, image=image, cases=preflight, mode="container"))
    tp.PLAN = root / "fixture-certificate.json"
    r.store(tp.PLAN, certificate)
    return certificate, text, base


async def _simulate(root: Path, outcome: str) -> None:
    """在 root 合成单臂执行事件，outcome 选择通过或无改动，实际核对提交摘要、计量和回执。"""
    sys.addaudithook(_guard)
    here = Path(__file__).resolve().parent
    sys.path.insert(0, str(here))
    import worker
    r, batches = worker.r, worker.b
    driver = r.shared("worker")
    assert driver.reg is r and sys.modules["batches"] is batches
    assert r.tp.r is r.base and r.tp.PLAN == r.base.HOME / "ticket-plan.json"
    assert r.TRIALS == r.HOME / "trials" and r.HOME != r.base.HOME
    assert r.materials.DATA.parent == r.HOME

    # 不挂载实测快照。仅借用当前工作区的配置模型和事件统计器。
    sys.path.insert(0, str(r.ROOT / "src"))
    import ticket_worker as tw
    import ticket_receipts as tr
    assert tw.r is tr.r is r and tw.tp is tr.tp is r.tp
    sys.path.insert(0, str(here))
    import dispatch
    receipts = dispatch.d.receipts
    assert dispatch.r is r and dispatch.b is batches and receipts.r is r
    assert dispatch.d.PUBLIC.parent == here and dispatch.d.LOCK.parent == r.HOME

    tp = r.tp
    r.HOME, r.TRIALS = root, root / "trials"
    plan, text, files = _fixture(r, tp, root)
    passed = outcome == "passed"
    catalog = tp.validate_plan(plan)
    item = dict(run=str(uuid4()), case=next(iter(catalog)), arm="H0", repeat=1, batch="tickets")
    slot = r.TRIALS / item["run"]
    spec = dict(slots=[item], sources={"H0": "H0"}, digests={"H0": r.BASE})
    cfg = tw.RunConfig(
        provider="custom-ecnu", requested_model=r.MODEL, tools=tp.TOOLS, limits=r.LIMITS,
        custom_providers={"custom-ecnu": dict(name="fixture", default_model=r.MODEL,
            base_url=r.ENDPOINT.removesuffix("/chat/completions"), api_key_env="SYNTHETIC_ONLY")},
        memory=dict(use=False, capture=False), permission_policy=dict(command="allow", verification="allow"),
    )
    original_store = r.store

    def store(path, value, *, replace=False):
        """仅在临时目录保存模拟 value，replace 沿用原语义，跳过不参与回执的协议副本。"""
        assert path.is_relative_to(root)
        if path.name != "protocol.json":
            original_store(path, value, replace=replace)

    def load_batch(phase):
        """用唯一合成槽位替代 phase 登记文件，意外进入仓库路径时立即失败。"""
        assert phase == "tickets"
        return spec

    def interface(action, key, *args, payload=None):
        """按 action、key 与 args 模拟工单接口，提交时严格核验 payload 只含合成工作树。"""
        assert key == item["case"]
        if action == "issue":
            assert not args and payload is None
            return 0, dict(catalog[key], files=files, problem_statement=text)
        assert action == "grade" and args == ("--image", plan["image"])
        expected = {"example.txt": "after\n"} if passed else files
        assert payload == tp.canonical({"files": expected})
        checks = {k: dict(total=1, passed=1) for k in ("smoke", "regression", "target")}
        return 0, dict(schema=tp.SCHEMA, suite_sha256=tp.SUITE, ticket_id=key, image=plan["image"],
                       candidate_sha256=r.sha(tp.canonical(expected)), reason=outcome,
                       passed=passed, scorable=True, checks=checks if passed else {})

    async def finish(manifest, runs, unused, **options):
        """在 runs 内写入 manifest、合成事件与终态；unused 为空，options 保留宿主原参数供验证。"""
        assert unused is None and options["local_progress_enabled"] is False
        assert options["executor"].delivery is None and runs == slot / "r"
        task = manifest.task
        assert task.workspace.parent == root / "workspaces" and task.prompt == text
        if passed:
            (task.workspace / "example.txt").write_bytes(b"after\n")
        run = runs / item["run"]
        store(run / "run.json", manifest.model_dump(mode="json"))
        usage = dict(prompt_tokens=5, completion_tokens=2, total_tokens=7)
        result = dict(run_id=item["run"], model_turns=1, tool_calls=0, http_attempts=1, connect_retries=0,
                      usage=usage, usage_complete=True, cleanup_status="not_needed",
                      execution_status="completed", stop_reason="final_answer")
        store(run / "summary.json", result)
        log = [dict(type="model_response", payload=dict(model_turn=1, usage=usage, response_model="fixture")),
               dict(type="run_finished", payload=dict(result=result))]
        events = [dict(seq=i, elapsed_ms=i, **ev) for i, ev in enumerate(log, 1)]
        (run / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
        history = SimpleNamespace(events=[SimpleNamespace(**event) for event in events])
        tw.RunStore = SimpleNamespace(read=Mock(return_value=history))
        result["usage"] = SimpleNamespace(**usage)
        return SimpleNamespace(result=SimpleNamespace(**result))

    r.store, tp.interface, batches.load_batch = store, interface, load_batch
    tw.TicketEnvironment.control = AsyncMock(return_value={"stdout": plan["image"] + " linux"})
    tw.run_task = finish
    report = await tw.ticket(item, slot, cfg, SimpleNamespace(count=0), None)
    assert len(report["trials"]) == 1 and report["state"] == "completed"
    store(slot / "worker.json", dict(id=report["id"], run=item["run"], snapshot=r.BASE, calls=1, reconnects=0))
    requests = [dict(n=1, started=True, model=r.MODEL, size=5), dict(n=1, status=200, peer="0" * 64)]
    (slot / "requests.jsonl").write_text("".join(json.dumps(e) + "\n" for e in requests), encoding="utf-8")
    saved = receipts.collect(item, spec)
    assert saved == receipts.collect(item, spec)
    public = saved["public"]
    assert public["valid"] and public["delivered"] is passed and public["resolved"] is passed
    assert public["verified"] is None
    assert public["tokens"] == 7 and public["calls"] == 1 and public["arm"] == "H0"
    assert text not in json.dumps(public) and "example.txt" not in json.dumps(public)


    # 判分后篡改独立临时目录中的提交原件，收据重建必须拒绝。
    candidate = slot / "r" / ".evaluations" / report["id"] / "candidate.json"
    candidate.write_bytes(b'{"files":{}}')
    with TestCase().assertRaises(ValueError):
        receipts.collect(item, spec)


if __name__ == "__main__" and sys.argv[1:] in (["--fixture", "passed"], ["--fixture", "no_changes"]):
    with TemporaryDirectory(prefix="binding-only-") as folder:
        asyncio.run(_simulate(Path(folder).resolve(), sys.argv[-1]))
    print("fixture-ok")
