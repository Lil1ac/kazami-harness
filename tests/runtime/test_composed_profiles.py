"""通过正常启动和执行入口验证 Profile、安装包发现及相同任务的运行证据。"""

import json

import pytest

from agent_harness.cli import main
from agent_harness.composition import check_tools
from agent_harness.kernel import CompositionError
from tests.runtime.test_runner import call, manifest, response, run_script


def test_same_file_task_in_both_profiles(tmp_path):
    """以相同回放响应驱动两种 Profile；输出和计量相同，开放的工具、阶段及来源具有实际差异。"""
    workspace = tmp_path / "project"
    workspace.mkdir()
    (workspace / "app.log").write_text("read-back-marker", encoding="utf-8")
    observed = {}
    for profile in ("minimal", "workbench"):
        value = manifest(workspace)
        value.config.plugins.profile = profile
        result, requests, history = run_script(value, tmp_path / "records", [
            response(call("file-1")), response(content="已读取日志")])
        assert result.result.execution_status == "completed"
        assert (result.result.model_turns, result.result.tool_calls) == (2, 1)
        tool_message = next(message for message in requests[1]["messages"] if message["role"] == "tool")
        assert json.loads(tool_message["content"])["data"]["content"] == "read-back-marker"
        observed[profile] = history.manifest.composition
        started = next(item for item in history.events if item.type == "run_started")
        assert started.payload["tool_sources"]["read_file"] == "tools.files"
        assert ("memory_search" in started.payload["tool_sources"]) == (profile == "workbench" and value.config.memory.use)
    assert observed["minimal"]["fingerprint"] != observed["workbench"]["fingerprint"]
    assert "input.memory" not in observed["minimal"]["roles"]["root"]["input"]
    assert "input.memory" in observed["workbench"]["roles"]["root"]["input"]


def test_cli_discovers_only_selected_installed_entry(tmp_path, monkeypatch, capsys):
    """使用真实的 Python 分发入口元数据；CLI 解析指定配置，经官方注册路径装配已安装插件。"""
    metadata = tmp_path / "plugin_fixture-1.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text("Metadata-Version: 2.1\nName: plugin-fixture\nVersion: 1\n", encoding="utf-8")
    (metadata / "entry_points.txt").write_text("[agent_harness.plugins]\nexample.notes = plugin_fixture:PLUGIN\n", encoding="utf-8")
    (tmp_path / "plugin_fixture.py").write_text(
        '"""测试分发包导出的工具。"""\nfrom tests.tools.test_tool_plugins import reader_plugin\nPLUGIN = reader_plugin()\n',
        encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    config = tmp_path / "profile.toml"
    config.write_text('tools = ["read_note"]\n[plugins]\nprofile = "minimal"\nenable = ["example.notes"]\n', encoding="utf-8")
    assert main(["plugins", "inspect", "--config", str(config)]) == 0
    snapshot = json.loads(capsys.readouterr().out)
    assert {"id": "read_note", "plugin": "example.notes"} in snapshot["tools"]
    assert snapshot["profile"] == "minimal"


def test_minimal_with_required_policy_needs_its_tools(tmp_path):
    """防止强制规划或可回读压缩在缺少实际工具时接纳运行。"""
    config = manifest(tmp_path).config
    config.plugins.profile = "minimal"
    config.planning_policy = "required"
    with pytest.raises(CompositionError, match="submit_plan"):
        check_tools(config)
    config.plugins.bundles.append("planning")
    config.context.compression = "scoped"
    with pytest.raises(CompositionError, match="read_context"):
        check_tools(config)
    config.plugins.bundles.append("context")
    check_tools(config)
