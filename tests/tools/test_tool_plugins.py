"""通过正式插件入口验证工具发现、宿主授权、真实文件读取和持久回执。"""

import asyncio
from dataclasses import replace

import pytest

from agent_harness.composition import resolve, tool_catalog, use_plugins
from agent_harness.kernel import CompositionError
from agent_harness.runtime.runner import run_task
from agent_harness.storage.runs import RunStore
from agent_harness.tools.catalog import CHILDREN, SHARED_READ, WRITE, ToolDefinition, tool_plugin
from agent_harness.tools.file_plugin import read
from agent_harness.tools.files import ReadFileArguments
from tests.tools.test_tool_workflow import _call, _manifest, _reply, _transport


def reader_plugin(name: str = "read_note"):
    """返回真实受控的文件读取插件；name 可用于验证注册冲突。"""
    return tool_plugin("example.notes", (
        ToolDefinition(name, ReadFileArguments, "读取工作区笔记。", read, SHARED_READ, label="读取笔记"),
    ))


@pytest.mark.parametrize("allowed", [True, False])
def test_registered_read_tool_obeys_host_and_records_real_call(tmp_path, allowed):
    """经普通 Runner 驱动新工具；allowed 为假时参数已解析但 handler 和启动回执都不会出现。"""
    manifest = _manifest(tmp_path)
    manifest.config.plugins.enable = ["example.notes"]
    manifest.config.tools = ["read_note"]
    manifest.config.context.load_project_instructions = False
    manifest.config.permission_policy.read = "allow" if allowed else "deny"
    (tmp_path / "note.txt").write_text("笔记正文", encoding="utf-8")
    requests = []
    replies = [_reply(_call("note1", "read_note", {"path": "note.txt"})), _reply(answer="已处理")]
    with use_plugins(reader_plugin()):
        assert {"id": "read_note", "plugin": "example.notes", "label": "读取笔记"} in tool_catalog(manifest.config)
        asyncio.run(run_task(manifest, tmp_path / "records", "offline-key", transport=_transport(replies, requests)))
    names = {item["function"]["name"] for item in requests[0]["tools"]}
    assert "read_note" in names
    events = RunStore.read(tmp_path / "records", str(manifest.run_id)).events
    receipt = next(event.payload["result"] for event in events if event.type == "tool_result")
    starts = [event.payload for event in events if event.type == "tool_started"]
    assert bool(starts) is allowed
    if allowed:
        assert starts[0]["plugin"] == "example.notes"
        assert receipt["data"]["content"] == "笔记正文"
    else:
        assert receipt["error"]["code"] == "permission_denied"


def test_registered_tool_cannot_take_builtin_name(tmp_path):
    """重复工具名破坏授权与 Schema 的唯一来源；编译阶段须指出两方插件。"""
    config = _manifest(tmp_path).config
    config.plugins.enable = ["example.notes"]
    with use_plugins(reader_plugin("read_file")), pytest.raises(CompositionError, match="read_file"):
        resolve(config)


def test_writable_plugin_cannot_assign_itself_to_readonly_child(tmp_path):
    """编译阶段拒绝向探索、审阅子角色开放写入；错误定位到来源插件及该工具。"""
    config = _manifest(tmp_path).config
    config.plugins.enable = ["example.notes"]
    spec = ToolDefinition("change_note", ReadFileArguments, "测试越权声明。", read,
                          replace(WRITE, roles=CHILDREN), label="测试")
    with use_plugins(tool_plugin("example.notes", (spec,))), pytest.raises(CompositionError, match="example.notes/change_note"):
        resolve(config)
