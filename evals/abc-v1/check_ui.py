"""只读验收本轮已发布的版本页。真实前端构建和 HTTP 服务只绑定本机，临时工程没有模型凭据。"""

from contextlib import chdir
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time

import httpx
import uvicorn

ROOT = Path(__file__).resolve().parents[2]  # 源码工程，绝不设置为验收用会话目录。
sys.path.insert(0, str(ROOT / "src"))
from agent_harness.config import RunConfig
from agent_harness.evaluation.single_study import read_single
from agent_harness.web.api import create_app
from agent_harness.web.config import WebConfig


def forbidden(request):
    """若应用意外尝试访问模型 request 立即终止，不向外部发送。"""
    raise RuntimeError("只读验收不允许模型调用")


def check(root):
    """在临时工程 root 启动回环只读服务和隐藏的测试窗口，检查已构建的版本页后关闭服务。"""
    data = read_single()
    if not data:
        raise ValueError("尚无本批公告")
    config = WebConfig(project_dir=root, frontend_dist=ROOT / "frontend/dist", worktrees_root=root / "trees")
    app = create_app(config, RunConfig(), root / "runs", transport=httpx.MockTransport(forbidden))
    paths = {"/evaluations", "/assets/{asset_path:path}", "/api/options", "/api/jobs", "/api/work-stream",
             "/api/lab/versions", "/api/lab/versions/study", "/api/lab/versions/single",
             "/api/lab/versions/single/download/{fmt}"}
    app.router.routes[:] = [item for item in app.router.routes if item.path in paths and item.methods == {"GET"}]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, ws="none", log_level="error", proxy_headers=False,
                                               timeout_graceful_shutdown=3))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started or not thread.is_alive():
                    break
                time.sleep(.1)
            if not server.started:
                raise RuntimeError("测试服务未启动")
            env = {k: v for k, v in os.environ.items() if k.upper() in {
                "SYSTEMROOT", "PATH", "PATHEXT", "WINDIR", "COMSPEC", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                "PROGRAMDATA", "PROGRAMFILES", "NUMBER_OF_PROCESSORS",
            }}
            env.update(TMP=str(root), TEMP=str(root))
            subprocess.run([str(ROOT / "desktop/node_modules/electron/dist/electron.exe"),
                            str(ROOT / "evals/abc-v1/check_ui.cjs"), str(sock.getsockname()[1]), data["protocol"]],
                           env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=True, timeout=75)
            checked = json.loads((root / "checked.json").read_bytes())
            expected = (dict(stage="complete", rows=48, links=3, protocol=data["protocol"])
                        if data["unsealed"] else dict(stage="sealed", links=0))
            if checked != expected:
                raise ValueError("浏览器验收结果与本机发布状态不一致")
            print(checked)
        finally:
            server.should_exit = True
            thread.join(timeout=8)


if __name__ == "__main__":
    with TemporaryDirectory(dir=ROOT / ".tmp", prefix="abc-ui-") as project, chdir(project):
        check(Path(project))

