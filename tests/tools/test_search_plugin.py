"""验证检索插件切换、真实受控检索、装配快照和宿主策略边界。"""

import asyncio
from dataclasses import replace
import json

import pytest

from agent_harness.composition import resolve, use_plugins, with_search_provider
from agent_harness.kernel import CompositionError
from agent_harness.runtime.runner import run_task
from agent_harness.storage.runs import RunStore
from agent_harness.tools import ToolExecutor
from agent_harness.tools.search_plugin import TEXT
from tests.tools.test_tool_workflow import _call, _manifest, _reply, _transport


def test_python_search_runs_in_worker_and_pins_provider(tmp_path):
    """在 tmp_path 通过普通 Runner 执行定义和字面量查询，核对实际行号、解析错误及持久来源。"""
    source = tmp_path / "src"
    source.mkdir()
    (source / "code.py").write_text(
        "# target\nclass Service:\n    async def target(self):\n        return 'target'\n"
        "def target_extra():\n    return target()\n", encoding="utf-8-sig"
    )
    (source / "types.pyi").write_text("class target: ...\n", encoding="utf-8")
    (source / "broken.py").write_text("def target(", encoding="utf-8")
    (source / "notes.txt").write_text("def target(): ...", encoding="utf-8")
    manifest = _manifest(tmp_path)
    manifest.config = with_search_provider(manifest.config, "python")
    manifest.config.tools = ["search_files"]
    replies = [
        _reply(_call("symbol", "search_files", {"directory": "src", "query": "target", "mode": "python_symbol"})),
        _reply(_call("literal", "search_files", {"directory": "src", "query": "target", "glob": "notes.txt"})),
        _reply(answer="已定位定义"),
    ]
    requests = []
    asyncio.run(run_task(manifest, tmp_path / "records", "offline", transport=_transport(replies, requests)))
    history = RunStore.read(tmp_path / "records", str(manifest.run_id))
    assert history.manifest.composition["services"]["workspace.search"] == "search.python"
    assert "mode" in requests[0]["tools"][0]["function"]["parameters"]["properties"]
    results = {e.payload["call_id"]: e.payload["result"] for e in history.events if e.type == "tool_result"}
    symbols = results["symbol"]["data"]
    assert [(hit["path"], hit["line_number"]) for hit in symbols["matches"]] == [("src/code.py", 3), ("src/types.pyi", 1)]
    assert symbols["truncated"] and symbols["skipped"] == {"python_parse_error": 1}
    assert results["literal"]["data"]["matches"][0]["path"] == "src/notes.txt"


def test_python_call_modes_use_the_registered_file_boundary(tmp_path):
    """检索 tmp_path 中的导入别名和调用，确认只返回受监督进程核对过的真实行。"""
    config = with_search_provider(_manifest(tmp_path).config, "python")
    config.tools = ["search_files"]
    source = tmp_path / "test_render.py"
    source.write_text("from lib import render as show\ndef test_display():\n    show()\n", encoding="utf-8")
    executor = ToolExecutor(tmp_path, tmp_path / "records", config)
    for mode, name in (("find_callers", "render"), ("find_callees", "test_display"),
                       ("find_references", "render"), ("find_related_tests", "render"), ("get_impact_scope", "render")):
        args = json.dumps({"query": name, "mode": mode, "glob": "test_render.py"})
        result = asyncio.run(executor.execute("search_files", args))
        assert result["ok"] and result["data"]["matches"][0]["line_number"] == 3, result


def test_provider_switch_keeps_project_config_and_schema_isolated(tmp_path):
    """在同一 tmp_path 切换两种实现，确保默认工具形状及其他插件配置不随项目变化。"""
    original = _manifest(tmp_path).config
    original.plugins.disable = ["memory"]
    assert with_search_provider(original, None) is original
    specialized = with_search_provider(original, "python")
    restored = with_search_provider(specialized, "text")
    assert restored == original
    assert specialized.plugins.disable == ["memory", "search.text"]
    assert specialized.plugins.enable == ["search.python"]
    assert resolve(original).snapshot()["services"]["workspace.search"] == "search.text"
    assert resolve(specialized).snapshot()["fingerprint"] != resolve(original).snapshot()["fingerprint"]
    for config, query in ((original, "valid"), (specialized, "invalid.symbol")):
        executor = ToolExecutor(tmp_path, tmp_path / "records", config)
        args = json.dumps({"mode": "python_symbol", "query": query})
        result = asyncio.run(executor.execute("search_files", args))
        assert result["error"]["code"] == "invalid_arguments"


def test_project_override_preserves_third_party_service_and_rejects_conflicts(tmp_path):
    """用 tmp_path 独立配置验证宿主第三方提供者、缺依赖、双提供者和显式停用均受保护。"""
    config = _manifest(tmp_path).config
    config.plugins.disable = ["search.text"]
    with pytest.raises(CompositionError, match="workspace.search"):
        resolve(config)
    config.plugins.enable = ["example.search"]
    with use_plugins(replace(TEXT, id="example.search")):
        assert resolve(config).snapshot()["services"]["workspace.search"] == "example.search"
        with pytest.raises(CompositionError, match="workspace.search"):
            with_search_provider(config, "python")
    config.plugins.enable = ["search.python"]
    config.plugins.disable = []
    with pytest.raises(CompositionError, match="workspace.search"):
        with_search_provider(config, "text")
    config.plugins.enable = []
    config.plugins.disable = ["search.python"]
    with pytest.raises(CompositionError, match="search.python"):
        with_search_provider(config, "python")
