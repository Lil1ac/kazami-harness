"""实验执行器。只在宿主中解包材料，模型只能操作本试次的源码副本。"""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time

from agent_harness.composition import resolve, with_search_provider
from agent_harness.guidance import digest as guidance_digest
from agent_harness.tools.registry import ToolExecutor
from .datasets import diff
from .engine import materialize, fingerprint
from .library import require
from .metrics import localization


def configure(config, arm, mode):
    """根据 arm 和 mode 生成独立配置。config 始终约束可用工具和读写范围。"""
    cfg = with_search_provider(config, arm.search)
    if mode in {"search", "agent"}:
        require("search_files" in cfg.tools, "请先在宿主启用文件检索。")
    if mode == "agent":
        from .participant import configure_agent

        cfg = configure_agent(cfg, arm)
    return cfg


def composition(config, arm, mode):
    """返回 config、arm 和实际 mode 的可复核摘要，不保存服务商的私有配置。"""
    cfg = configure(config, arm, mode)
    snapshot = resolve(cfg).snapshot()
    return dict(
        service=snapshot["services"].get("workspace.search"),
        plugins=fingerprint(snapshot),
        config=fingerprint(cfg.model_dump(mode="json")),
        guidance=guidance_digest(arm.guidance) if arm.guidance else None,
        model=cfg.requested_model if mode == "agent" else None,
        provider=cfg.provider if mode == "agent" else None,
    )


async def execute(lab, root, item, bundle, arm, mode, slot, guard, saved, checkpoint):
    """在 root 中按 slot 执行 arm。saved 非空时只补评分，checkpoint 先于独立评分持久化产物。"""
    cfg = configure(lab.config, arm, mode)
    row = dict(slot, cost=0, calls=0, tokens=0, family=item["family"], title=item["title"])
    with TemporaryDirectory(dir=root) as folder:
        workspace = Path(folder) / "src"
        if mode == "search":
            await asyncio.to_thread(materialize, workspace, bundle["source"])
            args = dict(query=bundle["query"], glob="**/*.py", limit=100)
            if arm.search == "python":
                args["mode"] = "python_symbol"
            started = time.monotonic()
            result = await ToolExecutor(workspace, lab.store.root, cfg).execute(
                "search_files", json.dumps(args)
            )
            row.update(
                valid=result["ok"], tool_ms=round((time.monotonic() - started) * 1000, 2), query=args["query"]
            )
            if result["ok"]:
                hits = result["data"]["matches"]
                row.update(
                    await asyncio.to_thread(localization, hits, item["draft"], bundle["source"]),
                    targets=item["draft"]["targets"],
                    truncated=result["data"].get("truncated", False),
                )
            else:
                row.update(error=str(result.get("error", "检索失败"))[:240])
            return row
        if mode == "agent":
            if saved is None:
                from .participant import solve

                await asyncio.to_thread(materialize, workspace, bundle["source"])
                saved = await solve(lab, cfg, root, workspace, item, bundle, arm, slot, guard)
                checkpoint(saved)
            row.update(saved["evidence"])
            files = saved["files"]
        else:
            files = bundle["candidate"]
        row.update(await lab.plan.get("evaluation.grader")(root, cfg, bundle, files, arm))
        blocks = diff(bundle["source"], files)
        row.update(blocks=blocks, patch=bool(blocks), patch_sha256=fingerprint(blocks))
        if mode == "agent":
            row["delivery"] = bool(
                row["patch"]
                and row["truth"]
                and row["allowed"]
                and row["completed"]
                and row.get("approved", True)
            )
        return row
