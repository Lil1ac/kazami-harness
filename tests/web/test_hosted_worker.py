"""验证节点的隔离、认证、网关与断开重连。只使用回环、离线模型、临时仓库和显式指定的本机镜像。"""

import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import secrets
import subprocess
import sys
from uuid import uuid4

import httpx
import pytest

from agent_harness.config import ConfigurationError
from agent_harness.web.api import create_app
from agent_harness.web.gateway import Target, create_gateway
from agent_harness.web.node import Worker
from tests.web.test_issue_api import issue_app
from tests.web.test_issue_standard import standard_request


def tokens(monkeypatch):
    """只在 monkeypatch 生命周期内生成两份随机测试身份，不写入工作目录或命令行。"""
    for name in ("KAZAMI_WORKER_TOKEN", "KAZAMI_WORKER_VIEWER_TOKEN"):
        monkeypatch.setenv(name, secrets.token_urlsafe(36))


def test_worker_credentials_and_project_boundary(tmp_path, monkeypatch):
    """用 tmp_path 的临时目录和 monkeypatch 身份检查节点初始绑定、配置冲突和地址校验。"""
    tokens(monkeypatch)
    manager = issue_app(tmp_path).state.manager
    root = tmp_path / "data"
    image = "sha256:" + "a" * 64
    config = manager.web_config
    worker = Worker.create("lab", image, config, root)
    assert worker.token not in repr(worker) and worker.observer not in repr(worker)
    assert Worker.create("lab", image, config, root).sandbox.owner == worker.sandbox.owner
    with pytest.raises(ConfigurationError):
        Worker.create("other", image, config, root)
    with pytest.raises(ConfigurationError):
        create_app(config, manager.run_config, root)
    with pytest.raises(ConfigurationError):
        Worker.create("lab", "python:latest", config, root)
    for url in ("http://example.com", "https://a:b@example.org", "https://example.org/api", "http://127.0.0.1"):
        with pytest.raises(ConfigurationError):
            Target.load(url, "lab")
    target = Target.load("https://example.invalid", "lab", viewer=True)
    assert target.token == worker.observer and worker.observer not in repr(target)
    assert target.headers()["x-kazami-role"] == "viewer"


def test_gateway_rejects_redirect_and_offline(tmp_path, monkeypatch):
    """通过 mock 传输验证 tmp_path 的网关拒绝跨源、重定向和浏览器覆盖令牌，monkeypatch 隔离身份。"""
    async def scenario():
        """逐一核对固定目标、凭据隔离、离线时不在本地接纳请求。"""
        tokens(monkeypatch)
        manager = issue_app(tmp_path).state.manager
        target = Target.load("https://worker.invalid", "fixture")

        def handle(request):
            """核对上游 request 的来源和敏感头，仅模拟一次重定向和一次连接丢失。"""
            assert request.url.host == "worker.invalid"
            assert request.headers["authorization"] == "Bearer " + target.token
            assert request.headers["x-kazami-role"] == "operator" and request.headers["x-kazami-worker"] == "fixture"
            assert "cookie" not in request.headers and "origin" not in request.headers
            if request.url.path == "/api/jobs":
                raise httpx.ConnectError("offline")
            return httpx.Response(302, headers={"Location": "https://other.invalid"})

        gateway = create_gateway(manager.web_config, target, transport=httpx.MockTransport(handle))
        async with gateway.router.lifespan_context(gateway), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=gateway), base_url="http://localhost") as client:
            response = await client.get("/api/options", headers={"authorization": "Bearer fake", "cookie": "private=1",
                                                                         "x-kazami-role": "viewer", "x-kazami-worker": "fake"})
            assert response.status_code == 502 and target.token not in response.text
            assert (await client.post("/api/jobs", json={})).status_code == 503
            assert (await client.get("/api/jobs", headers={"origin": "https://other.invalid"})).status_code == 403
            assert not manager.jobs.list()
    asyncio.run(scenario())


@asynccontextmanager
async def process(root: Path):
    """启动 root 对应的独立执行节点并返回回环地址。退出时只停止本次进程并核对关闭结果。"""
    stop, port = root / "stop", root / "port"
    for saved in (stop, port):
        saved.unlink(missing_ok=True)
    with (root / "worker.log").open("ab") as log:
        child = subprocess.Popen([sys.executable, "-B", "-X", "utf8", "-m", "tests.web.worker_host", str(root)],
                                 stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                 creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        try:
            async with asyncio.timeout(60):
                while child.poll() is None and not (port.exists() and port.stat().st_size):
                    await asyncio.sleep(.1)
            assert child.poll() is None, (root / "worker.log").read_text(encoding="utf8", errors="replace")[-2000:]
            yield "http://127.0.0.1:" + port.read_text(encoding="ascii")
        finally:
            stop.touch()
            try:
                await asyncio.to_thread(child.wait, timeout=45)
            except subprocess.TimeoutExpired:
                child.terminate()
                await asyncio.to_thread(child.wait, timeout=15)
                raise
            if port.exists():
                assert child.returncode == 0, (root / "worker.log").read_text(encoding="utf8", errors="replace")[-1500:]


@asynccontextmanager
async def connected(config, url, *, viewer=False):
    """以 config 启动只连 url 的网关，viewer 决定只读角色，退出只关闭客户端连接。"""
    gateway = create_gateway(config, Target.load(url, "fixture", viewer=viewer))
    async with gateway.router.lifespan_context(gateway), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=gateway), base_url="http://localhost") as client:
        yield client


@pytest.mark.skipif(not os.environ.get("KAZAMI_TEST_IMAGE"), reason="必须显式选择本机已有的 Python Linux 镜像")
def test_disconnected_client_and_durable_delivery(tmp_path, monkeypatch):
    """在 tmp_path 运行独立节点并两次重连，以 monkeypatch 的随机身份核对容器、人工门禁和重启幂等性。"""
    async def scenario():
        """客户端收到接纳即关闭，重新连接时按原请求查询，不重新调用模型或另建工作树。"""
        tokens(monkeypatch)
        local = issue_app(tmp_path / "client").state.manager
        body = standard_request()
        body["issue"]["criteria"] = [dict(id="edit", text="编辑态：显示正常")]
        envelope = dict(request_id=str(uuid4()), create=body)
        async with process(tmp_path) as url:
            async with httpx.AsyncClient(base_url=url, trust_env=False) as direct:
                assert (await direct.get("/api/jobs")).status_code == 401
                auth = Target.load(url, "fixture").headers()
                for invalid in ({"x-kazami-worker": "different"}, {"x-kazami-role": "viewer"}):
                    assert (await direct.get("/api/node", headers={**auth, **invalid})).status_code == 401
            async with connected(local.web_config, url, viewer=True) as client:
                assert (await client.get("/api/node")).json()["role"] == "viewer"
                assert (await client.post("/api/jobs", json=envelope)).status_code == 403
                assert (await client.post("/api/assistant/query", json={"message": "待我处理"})).status_code == 200
                assert (await client.post("/api/assistant/query", json={"interpret": True})).status_code == 403
            async with connected(local.web_config, url) as client:
                options = await client.get("/api/options")
                assert options.status_code == 200 and not options.json()["folder_picker_available"], options.text[:300]
                assert os.environ["KAZAMI_WORKER_TOKEN"] not in options.text
                assert (await client.post("/api/projects/pick")).status_code == 403
                invalid = dict(request_id=str(uuid4()), create=dict(prompt="不可修改宿主目录", project_id="form"))
                assert (await client.post("/api/jobs", json=invalid)).status_code == 409
                started = await client.post("/api/jobs", json=envelope)
                assert started.status_code == 202, started.text
                job = started.json()
                assert job["worker_id"] == "fixture" and job["status"] in {"running", "queued", "preparing"}, job
            # 此时没有网关、HTTP 连接或客户端心跳。只等待节点独立保存终态文件。
            async with asyncio.timeout(150):
                while not (tmp_path / "node" / job["run_id"] / "summary.json").exists():
                    await asyncio.sleep(.2)
            async with connected(local.web_config, url) as client:
                again = (await client.post("/api/jobs", json=envelope)).json()
                assert again["run_id"] == job["run_id"] and again["status"] == "completed", again
                path = "/api/runs/" + job["run_id"]
                view = (await client.get(path)).json()
                assert view["result"]["validation_status"] == "passed", view["result"]
                assert "container-verified" in view["result"]["verification"]["stdout"]
                assert [item["path"] for item in view["project"]["files"]] == ["fields.py"]
                assert not (Path(view["workspace"]) / "extra.py").exists()
                events = await client.get(path + "/stream", headers={"Last-Event-ID": "1"})
                assert "event: stream_end" in events.text and "run_finished" in events.text
                patch = await client.get(path + "/patch")
                assert ".patch" in patch.headers["content-disposition"] and b"fields.py" in patch.content
                report = (await client.get(path + "/issue/report")).json()
                assert report["commands"][-1]["ok"], report["commands"]
                check = await client.post(path + "/issue/checks", json=dict(request_id=str(uuid4()), version=0))
                assert check.status_code == 200, check.text
                review = check.json()
                assert review["checks"][0]["status"] == "passed" and review["docker_image"] == os.environ["KAZAMI_TEST_IMAGE"], review
                assert review["checks"][0]["argv"] == ["python", "check.py", "editable"]
                assert not review["decision"]
                assert "editable = False" in (tmp_path / "form" / "fields.py").read_text(encoding="utf8")
        async with process(tmp_path) as url, connected(local.web_config, url) as client:
            assert (await client.post("/api/jobs", json=envelope)).json()["run_id"] == job["run_id"]
            assert len((await client.get("/api/jobs")).json()["items"]) == 2
            assert (await client.get(path + "/issue")).json()["checks"][0]["status"] == "passed"
            async with connected(local.web_config, url, viewer=True) as viewer:
                # 观察者重连可以复盘已经落盘的事实，不能启动验收、批准或制题。
                timeline = await viewer.get("/api/lab/issues/" + job["issue_id"])
                assert timeline.status_code == 200 and timeline.json()["runs"][0]["run"] == job["run_id"]
                for route in (path + "/issue/checks", path + "/issue/decision", "/api/lab/cases"):
                    assert (await viewer.post(route, json={})).status_code == 403
        assert not local.jobs.list()
    asyncio.run(scenario())


@pytest.mark.skipif(not os.environ.get("KAZAMI_TEST_IMAGE"), reason="需要本地固定的 Linux 镜像")
def test_cancel_and_collect_worker_container(tmp_path, monkeypatch):
    """用 tmp_path 内的临时副本发起运行，monkeypatch 用于测试身份，核对取消不遗留容器或导出文件。"""
    from agent_harness.execution.containers import active_sandbox
    from agent_harness.execution.processes import ProcessRunner
    from agent_harness.execution.python import prepare_python_execution
    from agent_harness.projects.integration_files import git
    from agent_harness.schemas import RunLimits

    tokens(monkeypatch)
    root = tmp_path / "node"
    config = issue_app(tmp_path).state.manager.web_config
    box = Worker.create("lab", os.environ["KAZAMI_TEST_IMAGE"], config, root).sandbox
    source = root / ".issue-probes" / "repo"
    source.mkdir(parents=True)
    git(source, "init", "-q")
    execution = prepare_python_execution(source)
    runner = ProcessRunner(RunLimits(), tmp_path / "artifacts")
    cli = box.engine()

    def containers():
        """仅查询本夹具独占的节点标签，返回包含已停止容器在内的 ID，Docker 查询出错时直接失败。"""
        return subprocess.check_output([cli, "--context=default", "ps", "-aq", "--filter", "label=io.kazami.owner=" + box.owner],
                                       timeout=10).strip()

    async def scenario():
        """等待真实容器出现后取消命令，任何中间失败都要求执行回收。"""
        state = active_sandbox.set(box)
        try:
            work = asyncio.create_task(runner.run(["python", "-c", "import time; time.sleep(120)"],
                                                  source, timeout_seconds=130, python_execution=execution))
            try:
                async with asyncio.timeout(45):
                    while not await asyncio.to_thread(containers):
                        if work.done():
                            pytest.fail(str(work.result().get("error_code")))
                        await asyncio.sleep(.1)
            finally:
                work.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await work
        finally:
            active_sandbox.reset(state)

    asyncio.run(scenario())
    assert not containers()
    assert {path.name for path in root.iterdir()} == {".kazami-node.json", ".issue-probes"}
