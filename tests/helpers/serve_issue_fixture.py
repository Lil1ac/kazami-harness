"""在本机启动隔离的工单工作台，真实执行 Git、SQLite 和项目测试，模型和 TAPD 使用离线替身。"""

import argparse
import asyncio
import json
import os
from pathlib import Path
import tempfile

import httpx
import uvicorn

from tests.web.test_issue_api import issue_app
from tests.web.test_issue_intake import UnderstandingModel
from tests.web.test_issue_standard import CoverageModel
from tests.web.test_tapd import TapdServer


class WorkflowModel(CoverageModel):
    """演示表单编辑态问题的提取、追问、修复及回归补测，不使用任何真实模型密钥。"""

    async def complete(self, messages, tools):
        """无工具时按 messages 内的报告返回结构化草稿或追问，其他请求沿用受限文件工具。"""
        if not tools and "从缺陷报告提取" in messages[0]["content"]:
            report = json.loads(messages[-1]["content"])["report"]
            facts = {"actual": "表单不能编辑", "expected": "允许编辑表单", "steps": "打开后台表单",
                     "criteria": ["编辑状态正常"]}
            if "编辑" not in report:
                facts["questions"] = ["请说明出错的表单操作。"]
            return await UnderstandingModel(facts).complete(messages, tools)
        return await super().complete(messages, tools)


async def serve(port: int) -> None:
    """在 port 对应的回环端口启动独立服务，使用仓库下唯一临时目录，创建其中的 stop 文件即可优雅退出。"""
    project = Path(__file__).resolve().parents[2]
    parent = project / ".tmp"
    parent.mkdir(exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="issue-browser-", dir=parent))
    if not (project / "frontend/dist/index.html").is_file():
        raise FileNotFoundError("请先构建前端。")
    app = issue_app(root)
    app.state.manager._model_client = WorkflowModel()
    # 只在本测试进程内设置模拟凭据，所有 TAPD 请求都由内存 transport 拦截。
    server = TapdServer()
    os.environ["KAZAMI_TAPD_TEAM_USER"] = "fixture"
    os.environ["KAZAMI_TAPD_TEAM_PASSWORD"] = "private-password"
    os.environ.pop("KAZAMI_TAPD_TEAM_TOKEN", None)
    app.state.manager.forge.transport = httpx.MockTransport(server.handle)
    # 无头浏览器关闭后，可能仍有事件流连接在等待下一次推送。只限制验收服务的退出等待时间。
    config = uvicorn.Config(app, host="127.0.0.1", port=port, workers=1, log_level="warning", timeout_graceful_shutdown=5)
    host = uvicorn.Server(config)
    task = asyncio.create_task(host.serve())
    print(f"浏览器验收目录 {root}，TAPD 空间 {server.workspace}，别名 team，编号 {server.entry}", flush=True)
    while not task.done() and not (root / "stop").exists():
        await asyncio.sleep(0.4)
    host.should_exit = True
    await task


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="工单工作台离线联调")
    parser.add_argument("--port", type=int, default=18787)
    asyncio.run(serve(parser.parse_args().port))
