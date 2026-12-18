"""验证工具正文预算、失败回执可回读与模型缓存前缀稳定性。"""

import asyncio
from copy import deepcopy
import hashlib
import json
from pathlib import Path

import pytest

from agent_harness.context.archive import ReadContextArguments
from agent_harness.providers.base import ToolCall
from agent_harness.runtime.receipts import record_tool
from agent_harness.tools.catalog import tool_result
from agent_harness.tools.files import ReadFileArguments, read_file
from tests.context.test_compression import _call
from tests.context.test_scopes import _batch, _components, _unexpected_request


def _page(compressor, raw: list[dict], identifier: str, **arguments: int) -> dict:
    """用 compressor 绑定的项目实际读取一页并追加到 raw，返回编号 identifier 对应的持久回执。

    arguments 可指定字节偏移、行号或大小；文件始终是当前隔离目录的 small.txt。
    """
    params = {"path": "small.txt", **arguments}
    data = read_file(compressor.context.manifest.task.workspace, compressor.archive.runs_root,
                     ReadFileArguments(**params), 12000, 1024 * 1024)
    raw.append(_batch(_call(identifier, "read_file", params)))
    record_tool(compressor.context, ToolCall(identifier, "read_file", json.dumps(params)),
                tool_result(data, truncated=not data["eof"]), raw)
    return json.loads(raw[-1]["content"])


@pytest.mark.parametrize("lines", [False, True])
def test_file_page_fits_serialized_receipt_and_resumes(tmp_path: Path, lines: bool) -> None:
    """在 tmp_path 分页读取含转义及多字节的文件；lines 为真时首轮使用行号，截断后一律按字节续读。"""
    compressor, _ = _components(tmp_path)
    compressor.policy.compression = "hybrid"
    source = ('"\\中文🙂\t' * 900 + "\r\n尾行").encode("utf8")
    (compressor.context.manifest.task.workspace / "small.txt").write_bytes(source)
    raw, seen = compressor.builder.initial_messages(), b""
    while len(seen) < len(source):
        kwargs = {"start_line": 1} if lines and not seen else {"offset": len(seen)}
        result = _page(compressor, raw, "call-" + str(len(seen)), **kwargs)
        page = result["data"]
        assert len(raw[-1]["content"].encode("utf8")) <= compressor.policy.inline_tool_bytes
        assert page["sha256"] == hashlib.sha256(source).hexdigest()
        assert page["bytes_read"] > 0 and page["offset"] == len(seen)
        assert result["truncated"] == (not page["eof"])
        seen += page["content"].encode("utf8")
        assert page["next_offset"] == (None if page["eof"] else len(seen))
        if "start_line" in kwargs:
            assert page["next_line"] is None and page["end_line"] == 1
    assert source == seen
    assert asyncio.run(compressor.prepare(raw, [], _unexpected_request)).messages == raw


def test_repeated_file_page_matches_evidence_and_range(tmp_path: Path) -> None:
    """在 tmp_path 核对等价参数、文件末端变化和其他区间；去重不改已发送前缀或历史原件。"""
    compressor, _ = _components(tmp_path)
    compressor.policy.compression = "hybrid"
    path = compressor.context.manifest.task.workspace / "small.txt"
    path.write_bytes(b"x" * 18000)
    raw = compressor.builder.initial_messages()
    first = _page(compressor, raw, "read-1")
    visible = asyncio.run(compressor.prepare(raw, [], _unexpected_request)).messages
    second = _page(compressor, raw, "read-2", offset=0, max_bytes=8192)
    _page(compressor, raw, "read-3", offset=first["data"]["next_offset"])
    path.write_bytes(b"x" * 17999 + b"y")
    _page(compressor, raw, "read-4")
    original = deepcopy(raw)
    prepared = asyncio.run(compressor.prepare(raw, [], _unexpected_request)).messages
    assert raw == original and prepared[:len(visible)] == visible
    pages = [json.loads(message["content"])["data"] for message in prepared if message["role"] == "tool"]
    assert [index for index, data in enumerate(pages) if "duplicate_of" in data] == [1]
    assert pages[1]["next_offset"] == pages[0]["next_offset"]
    assert json.loads(compressor.archive.load(pages[1]["context_reference"])) == second
    assert asyncio.run(compressor.prepare(raw, [], _unexpected_request)).messages == prepared


@pytest.mark.parametrize("missing", [False, True])
def test_command_failure_evidence_survives_projection(tmp_path: Path, missing: bool) -> None:
    """在 tmp_path 构造首屏之外的断言；缺捕获流 missing 时保留原始失败回执，不伪造日志。"""
    compressor, _ = _components(tmp_path)
    compressor.policy.compression = "hybrid"
    raw = compressor.builder.initial_messages()
    raw.append(_batch(_call("verify", "run_command", {"argv": ["pytest"]})))
    output = "line\n" * 3000 + "tests/foo.py:42: AssertionError\n> assert result == 1\nFAILED tests/foo.py::test_it\n"
    artifacts = compressor.archive.run_dir / "artifacts"
    artifacts.mkdir(exist_ok=True)
    if not missing:
        (artifacts / "stdout.bin").write_bytes(output.encode())
    (artifacts / "stderr.bin").write_bytes(b"")
    result = {"ok": False, "error": {"code": "command_nonzero_exit"}, "truncated": True, "data": {
        "exit_code": 1, "stdout": output[:12000], "stderr": "", "stdout_ref": "artifacts/stdout.bin",
        "stderr_ref": "artifacts/stderr.bin", "truncated": True,
    }}
    record_tool(compressor.context, ToolCall("verify", "run_command", "{}"), result, raw)
    prepared = asyncio.run(compressor.prepare(raw, [], _unexpected_request)).messages
    if missing:
        assert prepared == raw
        return
    shortened = json.loads(prepared[-1]["content"])
    data = shortened["data"]
    assert not shortened["ok"] and shortened["error"] == result["error"] and data["exit_code"] == 1
    assert all(fragment in data["preview"] for fragment in ("foo.py:42", "assert result == 1", "FAILED"))
    assert compressor.archive.load(data["context_reference"]) == raw[-1]["content"].encode()
    page = compressor.archive.read(ReadContextArguments(reference=data["captured_streams"]["stdout"], max_bytes=16384))
    assert page["content"] == output and page["eof"]


def test_static_tool_order_uses_only_current_permissions(tmp_path: Path) -> None:
    """在 tmp_path 模拟动态工具顺序变化、撤权和尾部反馈，核对缓存前缀和实际声明。"""
    compressor, _ = _components(tmp_path)
    builder = compressor.builder
    raw = builder.initial_messages()
    tools = [{"function": {"name": key}} for key in ("read_file", "run_command")]
    initial = builder.build(raw, tools, 1)
    raw.append({"role": "user", "content": "下一阶段要求"})
    following = builder.build(raw, list(reversed(tools)), 2)
    assert initial.tools == following.tools and following.messages[:-1] == initial.messages
    assert builder.build(raw, tools[:1], 3).tools == tools[:1]
