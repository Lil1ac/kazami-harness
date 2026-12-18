"""只在本机回环端口运行的自进化联调夹具。真实 Git、SQLite 和评测队列，模型全部使用预设回执。"""

import argparse
import asyncio
import json
from pathlib import Path
import tempfile

import httpx
import uvicorn
from agent_harness.evaluation.evolution import publication

from tests.helpers.evolution_fixture import EvolutionModel, sample
from tests.web.test_issue_api import issue_app


async def serve(port: int, offline_study: bool = False) -> None:
    """在 port 启动临时工作台，offline_study 为真时仅展示合成研究。临时根目录出现 stop 文件时关闭。"""
    project = Path(__file__).resolve().parents[2]
    parent = project / ".tmp"
    parent.mkdir(exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="evo-ui-", dir=parent))
    if offline_study:
        report = json.loads((project / "output/evolution-v1/offline/report.json").read_bytes())
        if report["simulated"] is not True:
            raise ValueError("验收夹具只允许演练公告。")
        publication.PUBLIC = root / "published.json"
        publication.PUBLIC.write_bytes(publication.snapshot(report))
    if not (project / "frontend/dist/index.html").is_file():
        raise FileNotFoundError("请先构建前端。")
    app = issue_app(root)
    app.state.manager.lab.client = EvolutionModel()
    host = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, workers=1, log_level="warning",
                                        timeout_graceful_shutdown=5))
    task = asyncio.create_task(host.serve())
    try:
        while not host.started and not task.done():
            await asyncio.sleep(.1)
        if task.done():
            return
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            await sample(client, root)
        print(f"自进化验收目录 {root}  http://127.0.0.1:{port}/evaluations?lab=evolution", flush=True)
        while not task.done() and not (root / "stop").exists():
            await asyncio.sleep(.4)
    finally:
        host.should_exit = True
        await task


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="自进化离线浏览器联调")
    parser.add_argument("--port", type=int, default=18791)
    parser.add_argument("--offline-study", action="store_true")
    options = parser.parse_args()
    asyncio.run(serve(options.port, options.offline_study))
