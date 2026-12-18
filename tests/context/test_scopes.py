"""验证范围开闭的提交边界、归档失败、可恢复的重复输出及中断接续。"""

import asyncio
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

import pytest

from agent_harness.context.archive import ContextArchive, encode
from agent_harness.context.builder import ContextBuilder
from agent_harness.context.compression import ContextCompressor, message_groups
from agent_harness.context.scopes import CloseScope, OpenScope, scope_history, scope_receipt
from agent_harness.execution.workspace import Workspace, WorkspaceError
from agent_harness.runtime.crash_recovery import inspect_crash
from agent_harness.runtime.runner import AgentStopped, RunContext
from agent_harness.schemas import HistorySource, PlanningState, RunResult
from agent_harness.storage.runs import RunStore
from agent_harness.storage.sessions import history_messages, payload_digest
from agent_harness.tools.registry import ToolExecutor
from agent_harness.work.planning import PlanningController
from agent_harness.work.tasks import TaskController, TaskCreate, WorkStore
from tests.context.test_compression import _call, _manifest


def _components(root: Path) -> tuple[ContextCompressor, RunStore]:
    """在新 root 下创建真实日志、归档与压缩器；默认预算充足，无需调用模型。"""
    manifest = _manifest(root)
    manifest.config.context.compression = "scoped"
    manifest.crash_recovery = True
    runs = root / "runs"
    store = RunStore.create(runs, manifest)
    context = RunContext(manifest, store, RunResult(run_id=manifest.run_id), deadline=float("inf"))
    builder = ContextBuilder(Workspace(manifest.task.workspace, runs), manifest.task, manifest.config)
    return ContextCompressor(context, builder, ContextArchive(store.run_dir, manifest)), store


def _batch(*calls: dict) -> dict:
    """按传入顺序组装一个助手工具批；每个调用编号只在当前批次内唯一。"""
    return {"role": "assistant", "content": "", "tool_calls": list(calls)}


def _tool(identifier: str, data: dict | None, *, ok: bool = True) -> dict:
    """建立与 identifier 配对的工具消息；ok 为假时保留失败码和空数据。"""
    result = {"ok": ok, "data": data, "error": None if ok else {"code": "failed"}, "truncated": False}
    return {"role": "tool", "tool_call_id": identifier, "content": json.dumps(result, ensure_ascii=False)}


async def _unexpected_request(messages: list[dict], tools: list[dict], purpose: str):
    """这些场景都在预算内，任何由 messages、tools、purpose 发起的模型调用都使测试失败。"""
    raise AssertionError("本场景不应额外请求模型")


def test_nested_mixed_batch_keeps_boundaries_and_archive(tmp_path: Path) -> None:
    """嵌套范围共用调用编号，错序关闭保持栈，混合开闭批的普通工具仍完整配对和可见。"""
    compressor, _ = _components(tmp_path)
    raw = compressor.builder.initial_messages()
    read = _call("read", "read_file", {"path": "log.txt"})
    raw.append(_batch(_call("scope", "open_scope", {}), read))
    outer = scope_receipt(OpenScope(title="总任务"), raw, compressor.archive)
    raw.extend([_tool("scope", outer), _tool("read", {"content": "开启批的读取"})])
    raw.append(_batch(_call("scope", "open_scope", {})))
    inner = scope_receipt(OpenScope(title="子任务", task_id="T1"), raw, compressor.archive)
    raw.append(_tool("scope", inner))
    raw.append(_batch(_call("scope", "close_scope", {})))
    with pytest.raises(WorkspaceError, match="最内层"):
        scope_receipt(CloseScope(scope_id=outer["scope_id"], result="错序"), raw, compressor.archive)
    raw.append(_tool("scope", None, ok=False))
    raw.extend([_batch(read), _tool("read", {"content": "可折叠原文"})])
    raw.append(_batch(_call("scope", "close_scope", {}), read))
    record = scope_receipt(CloseScope(scope_id=inner["scope_id"], result="证据已核对"), raw, compressor.archive)
    raw.extend([_tool("scope", record), _tool("read", {"content": "关闭批的读取"})])
    history = scope_history(raw)
    span = history.closed[0]
    assert history.stack == [outer["scope_id"]] and record["task_id"] == "T1"
    assert json.loads(compressor.archive.load(record["reference"])) == raw[span.start:span.end]
    projected = asyncio.run(compressor.prepare(raw, [], _unexpected_request)).messages
    message_groups(projected)
    assert "可折叠原文" not in encode(projected) and "可折叠原文" in encode(raw)
    assert all(value in encode(projected) for value in ("开启批的读取", "关闭批的读取", "证据已核对", "failed"))
    # 已归档对象被改写时，重新启动的压缩器不能信任这个结论对应的来源。
    ref_hash = record["reference"].rsplit(":", 1)[-1]
    (compressor.archive.run_dir / "context" / (ref_hash + ".txt")).write_bytes(b"changed")
    restarted = ContextCompressor(compressor.context, compressor.builder, compressor.archive)
    with pytest.raises(AgentStopped) as stopped:
        asyncio.run(restarted.prepare(raw, [], _unexpected_request))
    assert stopped.value.reason == "context_projection_unverified"


def test_scope_without_archive_retains_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """归档额度不足时仍能关闭任务；没有引用就保留该段正文及结论，不产生折叠事件。"""
    compressor, _ = _components(tmp_path)
    monkeypatch.setattr(compressor.archive, "MAX_OBJECT_BYTES", 1)
    raw = compressor.builder.initial_messages()
    raw.append(_batch(_call("s", "open_scope", {})))
    scope = scope_receipt(OpenScope(title="排查"), raw, compressor.archive)
    raw.extend([_tool("s", scope), _batch(_call("r", "read_file", {"path": "a"})), _tool("r", {"content": "必须保留"})])
    raw.append(_batch(_call("s", "close_scope", {})))
    closed = scope_receipt(CloseScope(scope_id=scope["scope_id"], result="已核对"), raw, compressor.archive)
    raw.append(_tool("s", closed))
    assert closed["reference"] is None
    projection = asyncio.run(compressor.prepare(raw, [], _unexpected_request))
    assert "必须保留" in encode(projection.messages) and not compressor.summaries


def test_scope_links_only_existing_work_items(tmp_path: Path) -> None:
    """使用实际工具和会话清单验证已有项可关联，错误编号被拒，关闭范围不会代替工作项验收。"""
    compressor, store = _components(tmp_path)
    manifest = compressor.context.manifest
    executor = ToolExecutor(manifest.task.workspace, store.run_dir.parent, manifest.config)
    planning = PlanningController(PlanningState(), manifest.task.workspace, compressor.context.emit)
    executor.tasks = TaskController(WorkStore(store.run_dir.parent), manifest, planning)
    item = executor.tasks.service.create(TaskCreate(subject="核对日志", request_id="example"))
    raw = compressor.builder.initial_messages()
    executor.bind_context(compressor.archive, raw)
    missing = asyncio.run(executor.execute("open_scope", encode({"title": "无效任务", "task_id": "missing"})))
    assert missing["error"]["code"] == "task_not_found"
    raw.append(_batch(_call("s", "open_scope", {})))
    opened = asyncio.run(executor.execute("open_scope", encode({"title": "核对日志", "task_id": item["id"]})))
    assert opened["ok"] and opened["data"]["task_id"] == item["id"]
    raw.extend([_tool("s", opened["data"]), _batch(_call("s", "close_scope", {}))])
    closed = asyncio.run(executor.execute("close_scope", encode({"scope_id": opened["data"]["scope_id"], "result": "找到两条记录"})))
    assert closed["ok"] and executor.tasks.service.get(item["id"])["status"] == "pending"


def test_duplicate_reappears_when_original_is_folded(tmp_path: Path) -> None:
    """新一轮隐藏首份证据时重新展示最早仍可见的副本，目录内容变化和截断命令保留各自的正文。"""
    compressor, _ = _components(tmp_path)
    raw = compressor.builder.initial_messages()
    listing = _call("r", "list_files", {"directory": "."})
    entries = [{"path": f"entry_{i:03}.txt", "kind": "file"} for i in range(75)]
    scope_start = _batch(_call("s", "open_scope", {}))
    raw.append(scope_start)
    opened = scope_receipt(OpenScope(title="目录核对"), raw, compressor.archive)
    raw.extend([_tool("s", opened), _batch(listing), _tool("r", {"entries": entries})])
    raw.append(_batch(listing, _call("s", "close_scope", {})))
    raw.append(_tool("r", {"entries": entries}))
    closed = scope_receipt(CloseScope(scope_id=opened["scope_id"], result="已列举"), raw, compressor.archive)
    raw.append(_tool("s", closed))
    # 先验证两份同文在不折叠时的去重，再提交范围投影，关闭批中的那份应重新完整可见。
    compressor._deduplicate(raw, [])
    assert len(compressor.duplicates) == 1
    prior = compressor._project(raw)
    assert sum("entries" in json.loads(m["content"])["data"] for m in prior if m["role"] == "tool") == 1
    raw.extend([_batch(listing), _tool("r", {"entries": entries + [{"path": "new", "kind": "file"}]})])
    cmd = _call("r", "run_command", {"argv": ["echo", "test"]})
    for _ in range(2):
        raw.extend([_batch(cmd), _tool("r", {"stdout": "long output" * 140, "truncated": True})])
    for _ in range(2):
        raw.extend([_batch(_call("r", "read_file", {"path": "large.log"})),
                    _tool("r", {"content": "相同的一页" * 200, "sha256": None, "eof": False})])
    projected = asyncio.run(compressor.prepare(raw, [], _unexpected_request)).messages
    results = [json.loads(m["content"])["data"] for m in projected if m["role"] == "tool"]
    assert [r["entries"] for r in results if "entries" in r] == [entries, entries + [{"path": "new", "kind": "file"}]]
    assert len([r for r in results if r.get("stdout")]) == 2
    assert len([r for r in results if r.get("content") == "相同的一页" * 200]) == 2


@pytest.mark.parametrize("operation", ["open_scope", "close_scope"])
@pytest.mark.parametrize("committed", [False, True])
def test_interrupted_scope_uses_only_committed_receipt(tmp_path: Path, operation: str, committed: bool) -> None:
    """模拟 operation 在回执前后中断，使用实际恢复入口核对栈；committed 表示回执是否落盘。"""
    compressor, store = _components(tmp_path)
    reference = compressor.archive.save("中断之前已捕获的证据")
    raw = [{"role": "system", "content": "规则"}, {"role": "user", "content": "任务"}]
    store.append("run_started", {"messages": raw, "conversation_start": 1, "tools": []})
    opened = None
    operations = ["open_scope", "close_scope"] if operation == "close_scope" else ["open_scope"]
    for index, name in enumerate(operations):
        identifier = str(index)
        arguments = OpenScope(title="核对") if name == "open_scope" else CloseScope(scope_id=opened["scope_id"], result="完成")
        call = _call(identifier, name, arguments.model_dump())
        batch = _batch(call)
        event = store.append("assistant_message", {"message": batch})
        raw.append(batch)
        store.append("tool_started", {"call_id": identifier, "name": name, "index": 0, "response_seq": event.seq,
                                      "arguments_sha256": sha256(call["function"]["arguments"].encode()).hexdigest()})
        receipt = scope_receipt(arguments, raw, compressor.archive)
        if name == "open_scope":
            opened = receipt
        if index < len(operations) - 1 or committed:
            tool = _tool(identifier, receipt)
            store.append("tool_result", {"call_id": identifier, "name": name, "result": json.loads(tool["content"])})
            raw.append(tool)
    history = RunStore.read(store.run_dir.parent, str(compressor.archive.manifest.run_id))
    assert history.interrupted
    recovery = inspect_crash(history, store.run_dir.parent, datetime.now(UTC), [1, 2])
    recovered = history_messages(history, allow_interrupted=True, recovered=recovery.tool_results)
    active = committed if operation == "open_scope" else not committed
    assert scope_history(recovered).stack == ([opened["scope_id"]] if active else [])
    assert bool(recovery.tool_results) == (not committed)
    # 直接父段没有终态，只有与接续时同一份恢复回执匹配，祖先归档才允许读取。
    parent = compressor.archive.manifest
    child = parent.model_copy(update={"run_id": uuid4(), "session_id": parent.run_id, "parent_run_id": parent.run_id,
                                      "turn_index": 2, "crash_resume": recovery, "history_source": HistorySource(
                                          last_seq=history.events[-1].seq, messages_sha256=payload_digest(recovered), interrupted=True)})
    child_store = RunStore.create(store.run_dir.parent, child)
    assert ContextArchive(child_store.run_dir, child).load(reference).decode() == "中断之前已捕获的证据"
