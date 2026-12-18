"""运行在独立进程中的真实工作节点夹具，使用本地仓库、确定性模型及指定的现有 Linux 镜像。"""

import asyncio
import os
from pathlib import Path
import socket
import sys

import uvicorn

from agent_harness.web.api import create_app
from agent_harness.web.node import Worker
from tests.web.test_issue_api import issue_app
from tests.web.test_issue_delivery import ProbeModel
from tests.web.test_projects import git


class OfflineWorker(ProbeModel):
    """用延迟的测试模型创造客户端关闭窗口，只发起和现有测试一致的文件写入与命令调用。"""

    async def complete(self, messages, tools):
        """首轮等待两秒模拟推理，再用 messages 和 tools 生成离线模型响应。"""
        if not self.step:
            await asyncio.sleep(2)
        return await super().complete(messages, tools)


def application(root: Path):
    """将 root 变成独立测试节点，断网回归必须确认容器目录和网络，宿主执行无法伪装通过。"""
    manager = issue_app(root).state.manager
    project = manager.web_config.projects[0]
    check = project.path / "check.py"
    if not (root / "node" / ".kazami-node.json").exists():
        check.write_text("import os,socket,sys,pathlib,fields\n"
                         "if os.getcwd()!='/tmp/repo' or os.getuid()==0: sys.exit(3)\n"
                         "if any(n!='lo' for _,n in socket.if_nameindex()): sys.exit(4)\n"
                         "if 'KAZAMI_WORKER_TOKEN' in os.environ or pathlib.Path('extra.py').exists(): sys.exit(5)\n"
                         "pathlib.Path('container-only').write_text('temporary')\n"
                         "print('container-verified', flush=True)\n"
                         "assert getattr(fields,sys.argv[1])\n", encoding="utf8")
        git(project.path, "add", "check.py")
        git(project.path, "-c", "user.name=Fixture", "-c", "user.email=test@invalid", "commit", "-qm", "test container")
    project.test_argv = ["python", "check.py", "editable"]
    manager.run_config.tools = [*manager.run_config.tools, "run_command"]
    worker = Worker.create("fixture", os.environ["KAZAMI_TEST_IMAGE"], manager.web_config, root / "node")
    return create_app(manager.web_config, manager.run_config, root / "node", worker=worker, model_client=OfflineWorker(True))


async def serve(root: Path):
    """把 root 节点暴露在随机回环端口，启动成功写出端口号，控制端写入停止标志后优雅关闭。"""
    app = application(root)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.setblocking(False)
        server = uvicorn.Server(uvicorn.Config(app, proxy_headers=False, access_log=False, log_level="warning",
                                               timeout_graceful_shutdown=2))
        running = asyncio.create_task(server.serve(sockets=[sock]))
        while not running.done() and not server.started:
            await asyncio.sleep(.05)
        if server.started:
            (root / "port").write_text(str(sock.getsockname()[1]), encoding="ascii")
        while not running.done() and not (root / "stop").exists():
            await asyncio.sleep(.05)
        server.should_exit = True
        await running


if __name__ == "__main__":
    asyncio.run(serve(Path(sys.argv[1]).resolve()))
