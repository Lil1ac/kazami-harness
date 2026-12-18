"""独立验收程序。从冻结的工作区重跑盲评分，按原始字节验证每个检查点的早期证据。"""

import argparse
import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import runpy
from uuid import uuid4

from agent_harness.context.archive import ContextArchive
from agent_harness.context.builder import ContextBuilder
from agent_harness.context.compression import ContextCompressor, encode
from agent_harness.evaluation.campaign_budget import atomic_json
from agent_harness.execution.workspace import Workspace
from agent_harness.runtime.runner import RunContext
from agent_harness.schemas import RunResult
from agent_harness.storage.runs import RunStore
from agent_harness.work.planning import PlanningController
from agent_harness.work.tasks import TaskController, WorkStore

study = runpy.run_path(str(Path(__file__).with_name("run.py")))  # 导入同一冻结配置，禁止启动正式调度器。
BASE, OUT, old = study["BASE"], study["OUT"], study["old"]
from replay import _input_content, _read_reference, _structure, _verify_anchors


def grade_pair(case_id: str) -> dict:
    """用同一固定 Docker 镜像评分 case_id 的原始与参考工作区，保存两个新容器的独立输出。"""
    case = old.read_json(BASE / "checkpoints" / (case_id + ".json"))
    original = BASE / "bases" / case["category"]
    reference = BASE / "preflight" / case_id / "reference/workspace"
    result = {}
    for name, workspace in (("original", original), ("reference", reference)):
        answer = old.grade(case, workspace, OUT / "grader-checks" / case_id / name, BASE)
        result[name] = answer["status"]
    return {"case": case_id, **result}


def check_graders() -> None:
    """在两个独立容器并行槽重跑 36 对基线和参考解；异常或反例保留并报错。"""
    ids = old.read_json(OUT / "protocol.json")["checkpoints"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(grade_pair, ids))
    atomic_json(OUT / "grader-checks.json", results)
    assert len(results) == 36 and all(g["original"] == "failed" and g["reference"] == "passed" for g in results)


async def check_evidence() -> None:
    """用生产压缩器重建实际初次输入，用生产 read_context 回读并逐字节核验可见引用及预登记锚点。"""
    pre = old.read_json(OUT / "preflight.json")
    assert pre["state"] == "complete"
    results = []
    for row in pre["trials"]:
        case = old.read_json(BASE / "checkpoints" / (row["case"] + ".json"))
        history = RunStore.read(OUT / "preflight/runs", row["run_id"])
        manifest = history.manifest.model_copy(update={"run_id": uuid4()})
        store = RunStore.create(OUT / "audit-runs", manifest)
        archive = ContextArchive(store.run_dir, manifest)
        root = store.run_dir.parent
        workspace = manifest.task.workspace
        executor = study["TrialTools"](workspace, root, manifest.config)
        result = RunResult(run_id=manifest.run_id, execution_status="running", usage_complete=True)
        runner = RunContext(manifest, store, result, asyncio.get_running_loop().time() + 60)
        builder = ContextBuilder(Workspace(workspace, root), manifest.task, manifest.config)
        compressor = ContextCompressor(runner, builder, archive)
        start = next(e.payload for e in history.events if e.type == "run_started")
        original, tools = start["messages"], start["tools"]
        # 正常 Runner 会在发送前重新装入当前任务清单，run_started 只保存静态前缀和规划正文。
        # 借用原运行身份渲染只读计划和空清单，证据事件/归档仅写入独立复核目录。
        planning = PlanningController(history.manifest.planning, workspace, runner.emit)
        base_system = original[0]["content"].removesuffix(planning.instructions())
        builder.bind_planning(planning, base_system)
        builder.tasks = TaskController(WorkStore(root), history.manifest, planning)
        actions = []
        def collect(kind: str, payload: dict) -> None:
            """收集当前证据副本的归档范围，其他事件仍通过正常存储落盘。"""
            if kind == "context_action":
                actions.append(payload)
        runner.on_event = collect
        async def no_model(*args):
            """此轮核验不接受任何模型请求，意外的摘要依赖导致该题核验失败。"""
            raise ValueError("证据核验意外需要模型")
        prepared = await compressor.prepare(original, tools, no_model)
        fitted = builder.freeze_projection(prepared, 1, allow_tools=True)
        assert len(_input_content(fitted.messages, fitted.tools)) == fitted.check.input_bytes == row["checks"][0]["bytes"]
        assert Counter(a["kind"] for a in actions) == Counter(row["actions"])
        expected_history = [{**original[0], "content": base_system + planning.instructions() + builder.tasks.instructions()}, *original[1:]]
        structure = _structure(expected_history, fitted.messages)
        assert all(structure.values())
        executor.bind_context(archive, original)
        visible = encode(fitted.messages)
        refs = {}
        for action in actions:
            ref = action["reference"]
            if ref not in visible:
                continue
            left, right, kind = action["source_start"], action["source_end"], action["kind"]
            source = original[left]["content"] if kind in {"deduplicate", "offload"} else encode(original[left:right])
            raw = source.encode("utf-8")
            entry = refs.get(ref)
            if entry is None:
                entry = refs[ref] = {**await _read_reference(executor, ref, raw), "source_ranges": []}
            assert entry["matched"] and old.digest(raw) == action["source_sha256"]
            entry["source_ranges"].append({"start": left, "end": right})
        offset = start["conversation_start"] - 1
        anchors = [{**a, "message_index": a["message_index"] + offset} for a in case["expected_evidence"]]
        evidence = _verify_anchors(anchors, original, fitted.messages, refs)
        results.append({"case": row["case"], "arm": row["arm"], "audit_run": str(manifest.run_id),
                        "bytes_match": True, "structure": structure, "references": len(refs),
                        "pages_read": sum(ref["pages"] for ref in refs.values()), "evidence": evidence})
        atomic_json(OUT / "evidence.json", results)
    assert len(results) == 108 and all(a["resolved"] for r in results for a in r["evidence"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("graders", "evidence"))
    if parser.parse_args().mode == "graders":
        check_graders()
    else:
        asyncio.run(check_evidence())
