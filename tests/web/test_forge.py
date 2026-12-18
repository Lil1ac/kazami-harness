"""隔离 Git 裸仓库与 GitHub HTTP 替身的真实端到端验收，不接触外网或用户凭据。"""

import asyncio
import hashlib
import hmac
import json
import sys
from uuid import uuid4

import httpx
from agent_harness.forge import delivery
from agent_harness.forge.events import receiver
from agent_harness.forge.store import rows
from agent_harness.forge.checks import classify
from tests.web.test_issue_api import issue_app, issue_request, RepairModel
from tests.web.test_projects import git


class CIModel(RepairModel):
    """只在收到真实失败证据时补齐只读行为，避免用重复的文件树冒充返修。"""

    async def complete(self, messages, tools):
        """检查 messages 携带的脱敏断言后续用离线模型，tools 沿用批准的工作树工具。"""
        latest = max(i for i, m in enumerate(messages) if m["role"] == "user")
        if "readonly expected True" in messages[latest]["content"]:
            messages = list(messages)
            messages[latest] = dict(messages[latest], content=messages[latest]["content"] + "\n上一版退回意见")
        return await super().complete(messages, tools)


class Remote:
    """对临时裸仓库执行推送，模拟响应丢失、失败检查和同一 PR 返修。"""

    def __init__(self, root):
        """从 root 下的临时工作项目复制基线，创建无外部地址的测试仓库。"""
        self.path = root / "origin.git"  # 只在测试目录。
        git(root, "clone", "--bare", "form", str(self.path))
        self.base = git(self.path, "branch", "--show-current").decode().strip()  # 兼容不同 Git 默认分支。
        self.pr = None  # 模拟远端持久事实。
        self.calls = []  # 只记录方法和路径。
        self.timeout = True  # 首次创建后丢失客户端回执。
        self.attempt = 1  # 同一工作流的重跑序号。
        self.comment = "请检查编辑状态"  # 可在同步前变更。
        self.passed = False  # 第二版发布后切到通过。
        self.lose_push = False  # 可在真实推送成功后模拟断线。
        self.pushes = []  # 核对按回执续跑时没有重复推送同一提交。

    def head(self, ref):
        """读取测试分支 ref 的真实头，不存在返回 None。"""
        return git(self.path, "branch", "--format=%(objectname)", "--list", ref).decode().strip() or None

    def push(self, forge, value, token):
        """将受控 value 发往本地路径，忽略 token，复用真实提交生成和 Git 推送程序。"""
        folder, objects = delivery.storage(forge, value)
        delivery.git(folder, "push", str(self.path), value["commit"] + ":refs/heads/" + value["branch"], objects=objects)
        self.pushes.append(value["commit"])
        if self.pr:
            self.pr["head"]["sha"] = value["commit"]
        if self.lose_push:
            self.lose_push = False
            raise OSError("lost push receipt")

    def handle(self, request):
        """对固定 GitHub 路由 request 返回最小响应，任何意料外的联网请求直接失败。"""
        assert request.url.host == "api.github.com"
        path = request.url.path.removeprefix("/repos/demo/project")
        self.calls.append((request.method, path))
        data = []
        if path == "/user":
            data = {"login": "fixture", "id": 19}
        elif path in {"", "/repositories/45"}:
            data = {"id": 45, "full_name": "demo/project", "default_branch": self.base, "permissions": {"push": True}}
        elif path.startswith("/git/ref/heads/"):
            sha = self.head(path.removeprefix("/git/ref/heads/"))
            if not sha:
                return httpx.Response(404)
            data = {"object": {"sha": sha}}
        elif path in {"/issues/128", "/issues"}:
            data = {"id": 250, "number": 128, "title": "后台表单中文显示异常", "body": "只读页面显示转义字符",
                    "state": "open", "comments": 1, "updated_at": "2026-12-10T01:00:00Z", "labels": [{"name": "bug"}]}
            if path == "/issues":
                data = [data, dict(data, number=129, id=251), dict(data, number=130, id=252, pull_request={})]
        elif path == "/issues/128/comments" and request.method == "POST":
            self.comment = json.loads(request.content)["body"]
            raise httpx.ReadTimeout("comment stored")
        elif path == "/issues/128/comments":
            data = [{"id": 20, "user": {"login": "Alice"}, "body": self.comment, "updated_at": "2026-12-10T02:00:00Z"}]
        elif path == "/pulls" and request.method == "POST":
            body = json.loads(request.content)
            assert body["draft"] and not self.pr
            self.pr = {"number": 156, "state": "open", "draft": True, "title": body["title"], "body": body["body"],
                       "head": {"ref": body["head"], "sha": self.head(body["head"]), "repo": {"id": 45}},
                       "base": {"ref": body["base"], "sha": self.head(body["base"])}}
            if self.timeout:
                raise httpx.ReadTimeout("lost")
            data = self.pr
        elif path == "/pulls":
            data = [self.pr] if self.pr else []
        elif path == "/pulls/156":
            if request.method == "PATCH":
                self.pr.update(json.loads(request.content))
            data = self.pr
        elif path.endswith("/check-runs"):
            data = {"check_runs": [{"name": "Windows 单元测试", "id": 123, "head_sha": self.pr["head"]["sha"],
                    "status": "completed", "conclusion": "success" if self.passed else "failure",
                    "output": {"summary": "" if self.passed else "AssertionError: readonly expected True\nToken: SECRET"}}]}
        elif path == "/actions/runs":
            data = {"workflow_runs": []}
        elif not (path.endswith("/reviews") or path.endswith("/statuses")):
            raise AssertionError(path)
        return httpx.Response(200, json=data)


async def wait(manager, job):
    """等待 manager 中 job 的持久终态，不依赖页面轮询间隔。"""
    for _ in range(1200):
        result = manager.jobs.get(job["id"])
        if result["status"] not in {"queued", "preparing", "running"}:
            return result
        await asyncio.sleep(.05)
    raise AssertionError(job["id"])


async def setup(root, monkeypatch):
    """挂载 root 的离线应用和模拟账号，monkeypatch 保证测试退出恢复原环境。"""
    app = issue_app(root)
    forge = app.state.manager.forge
    app.state.manager._model_client = CIModel()
    remote = Remote(root)
    forge.transport = httpx.MockTransport(remote.handle)
    monkeypatch.setenv("KAZAMI_GITHUB_DEMO", "offline_only_123456")
    monkeypatch.setattr(delivery, "push", remote.push)
    return app, remote


async def post(client, path, body=None, method="POST"):
    """发送 path 和 body 并核对成功响应，method 允许替换为更新请求。"""
    response = await client.request(method, path, json=body or {})
    assert response.status_code in {200, 202}, response.text
    return response.json()


async def bind(client):
    """用 client 连接临时账号，绑定仓库并确认一张单条件工单。"""
    await post(client, "/api/forge/connections", {"alias": "demo"})
    project = "/api/forge/projects/form"
    binding = await post(client, project, {"connection": "demo", "repo": "demo/project"}, "PUT")
    await post(client, "/api/projects/form/settings", {"python_executable": sys.executable, "test_command": "python check.py editable",
               "issue_commands": {"编辑态": "python check.py editable", "只读态": "python check.py readonly"}}, "PUT")
    url = {"url": "https://github.com/demo/project/issues/128"}
    info = await post(client, project + "/import", url)
    draft = issue_request()["issue"]
    draft["criteria"] = draft["criteria"][:1]
    imported = await post(client, project + "/import", {**url, "version": info["version"], "draft": draft})
    assert await post(client, project + "/import", url) == imported
    lookup = await post(client, "/api/issue-routing/preview", {"message": "查看进度 " + url["url"]})
    assert lookup["action"] == "status" and lookup["matches"][0]["id"] == imported["issue"]
    return imported["issue"], draft, binding


async def approve(client, run):
    """执行 run 绑定的真实原版与候选检查，全部通过后提交决定。"""
    path = "/api/runs/" + run + "/issue/"
    state = await post(client, path + "checks", {"version": 0, "request_id": str(uuid4())})
    assert all(x["status"] == "passed" for x in state["checks"]), state
    await post(client, path + "decision", {"version": state["version"], "decision": "approve"})


def test_standard_pr_describes_unverified_behaviors(tmp_path, monkeypatch):
    """在 tmp_path 对普通工单生成本地草稿预览，monkeypatch 只允许离线 GitHub 替身。"""
    async def scenario():
        """空测试集只能保留人工认可，预览正文不得把回归或独立对照写成通过。"""
        from tests.web.test_issue_standard import standard_request
        app, remote = await setup(tmp_path, monkeypatch)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            await post(client, "/api/forge/connections", {"alias": "demo"})
            await post(client, "/api/forge/projects/form", {"connection": "demo", "repo": "demo/project"}, "PUT")
            job = await post(client, "/api/jobs", {"request_id": str(uuid4()), "create": standard_request()})
            run = (await wait(app.state.manager, job))["run_id"]
            view = (await client.get("/api/runs/" + run)).json()
            route = "/api/forge/issues/" + view["issue"]["id"] + "/preview"
            assert (await client.post(route, json={"run": run})).status_code == 409
            await post(client, "/api/runs/" + run + "/issue/decision", {
                "version": 0, "decision": "approve", "accept_unverified": True,
            })
            preview = await post(client, route, {"run": run})
            assert "未经独立差分验证，已人工审阅" in preview["body"]
            queue = (await client.get("/api/issues", params={"stage": "待采纳"})).json()
            assert queue["total"] == 1 and queue["items"][0]["stage"] == "已批准"
            assert "项目回归 · 未验证" in preview["body"] and "已验证 · " not in preview["body"]
            assert not remote.pr
    asyncio.run(scenario())


def test_publication_and_ci(tmp_path, monkeypatch):
    """验证 tmp_path 中远端成功、本地超时、回读及确认证据后同会话返修，monkeypatch 隔离外部系统。"""
    asyncio.run(flow(tmp_path, monkeypatch))


def test_automatic_ci_followup(tmp_path, monkeypatch):
    """验证 tmp_path 下显式授权的 CI 自动接续，monkeypatch 只提供本地 GitHub 替身。"""
    asyncio.run(flow(tmp_path, monkeypatch, automatic=True))


async def flow(root, monkeypatch, automatic=False):
    """从 root 走通两轮发布，automatic 选择规则接续，monkeypatch 仅替换传输与远程地址。"""
    app, remote = await setup(root, monkeypatch)
    manager = app.state.manager
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        issue, draft, binding = await bind(client)
        route = "/api/forge/issues/" + issue
        if automatic:
            await post(client, "/api/projects/form/settings", {"python_executable": sys.executable,
                "test_command": "python check.py editable", "issue_auto_repair": True,
                "issue_commands": {"编辑态": "python check.py editable", "只读态": "python check.py readonly"}}, "PUT")
            rule = await post(client, "/api/forge/projects/form/rules", {"repair": True, "ci": True})
            await post(client, "/api/forge/projects/form/rules/enable", {"version": rule["version"]})
        source = root / "form"
        (source / "mine.txt").write_text("private draft", encoding="utf-8")
        git(source, "add", "mine.txt")
        index = git(source, "write-tree")
        request = dict(issue_request(), issue_id=issue, issue=draft, base_ref=binding["sha"])
        # 用作业终态确认快照已保存，首轮与后续返修都从同一队列读取结果。
        initial = await post(client, "/api/jobs", {"request_id": str(uuid4()), "create": request})
        completed = await wait(manager, initial)
        assert completed["status"] == "completed", completed
        run = completed["run_id"]
        await approve(client, run)
        preview = await post(client, route + "/preview", {"run": run})
        assert not remote.pr and "Refs #128" in preview["body"]
        confirm = dict(preview=preview["id"], fingerprint=preview["fingerprint"])
        wrong = dict(confirm, fingerprint="0" * 64)
        assert (await client.post(route + "/publish", json=wrong)).status_code == 409 and not remote.pr
        remote.lose_push = automatic
        job = await post(client, route + "/publish", confirm)
        assert (await post(client, route + "/publish", confirm))["id"] == job["id"]
        record = await wait(manager, job)
        if automatic:
            # 推送回执丢失时必须先核对，再次明确确认只补建 PR。
            assert record["status"] == "failed" and not remote.pr, record
            retry = await post(client, route + "/reconcile", confirm)
            assert retry["state"] == "retry" and retry["pushed"] and not remote.pr
            assert remote.pushes == [retry["commit"]]
            record = await wait(manager, await post(client, route + "/publish", confirm))
            assert remote.pushes == [retry["commit"]]
        assert record["status"] == "failed" and remote.pr, record
        # 用重开的宿主从 SQLite 只读核对，确保记录不依赖原客户端内存。
        reopened = issue_app(root)
        reopened.state.manager.forge.transport = httpx.MockTransport(remote.handle)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=reopened), base_url="http://localhost") as reader:
            recovered = await post(reader, route + "/reconcile", confirm)
        assert remote.calls.count(("POST", "/pulls")) == 1
        first = recovered["commit"]
        assert recovered["state"] == "published" and remote.head(recovered["branch"]) == first
        assert b"mine.txt" not in git(remote.path, "ls-tree", "-r", first)
        assert git(source, "write-tree") == index and b"False" in (source / "fields.py").read_bytes()
        job = await post(client, "/api/forge/projects/form/sync")
        result = await wait(manager, job)
        assert result["status"] == "completed", result
        detail = (await client.get(route)).json()
        assert detail["pr"]["eligible"] and "SECRET" not in str(detail["checks"])
        version = {"version": detail["pr"]["evidence"]}
        if automatic:
            accepted = next(x for x in manager.jobs.list() if x.get("ci"))
            assert accepted["ci"]["rule"]
        else:
            original = remote.pr["head"]["sha"]
            remote.pr["head"]["sha"] = "0" * 40
            assert (await client.post(route + "/repair", json=version)).status_code == 409
            remote.pr["head"]["sha"] = original
            accepted = await post(client, route + "/repair", version)
        result = await wait(manager, accepted)
        assert result["status"] == "completed", result
        assert result["session_id"] == run
        run2 = result["run_id"]
        await approve(client, run2)
        preview = await post(client, route + "/preview", {"run": run2})
        confirm = dict(preview=preview["id"], fingerprint=preview["fingerprint"])
        result = await wait(manager, await post(client, route + "/publish", confirm))
        assert result["status"] == "completed", result
        assert remote.calls.count(("POST", "/pulls")) == 1 and remote.calls.count(("PATCH", "/pulls/156")) == 1
        assert git(remote.path, "rev-parse", remote.pr["head"]["sha"] + "^").decode().strip() == first
        assert b"readonly = False" in git(remote.path, "show", first + ":fields.py")
        assert b"readonly = True" in git(remote.path, "show", remote.pr["head"]["sha"] + ":fields.py")
        remote.passed = True
        await wait(manager, await post(client, "/api/forge/projects/form/sync"))
        final = (await client.get(route)).json()
        assert final["pr"]["ci"] == "通过" and final["spent"] == 1
        assert (await client.post(route + "/repair", json=version)).status_code == 409
        assert (await client.get("/api/issues?stage=等待合并")).json()["total"] == 1


def test_issue_sync_and_webhook(tmp_path, monkeypatch):
    """验证 tmp_path 下的重复投递、回收授权和编辑历史，monkeypatch 不持久保存凭据。"""
    asyncio.run(events(tmp_path, monkeypatch))


async def events(root, monkeypatch):
    """在 root 收取签名事件并核对非授权动作不会执行，monkeypatch 注入测试传输。"""
    app, remote = await setup(root, monkeypatch)
    manager = app.state.manager
    forge = manager.forge
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        issue, _, _ = await bind(client)
        path = "/api/forge/projects/form"
        rule = await post(client, path + "/rules", {"label": "bug"})
        assert (await post(client, path + "/rules/preview", {"version": rule["version"]}))["matches"] == [128, 129]
        rule = await post(client, path + "/rules/enable", {"version": rule["version"]})
        remote.comment = "还有 Linux"
        route = "/api/forge/issues/" + issue
        before = (await client.get("/api/issues/" + issue)).json()
        for _ in range(2):
            result = await wait(manager, await post(client, path + "/sync"))
            assert result["status"] == "completed", result
        options = (await client.get("/api/forge")).json()
        assert [x["number"] for x in options["pending"]] == [129] and "offline_only" not in str(options)
        paused = await post(client, path + "/rules/pause", {"version": rule["version"]})
        assert not (await client.get("/api/forge")).json()["pending"]
        await post(client, path + "/rules/enable", {"version": paused["version"]})
        assert [x["number"] for x in (await client.get("/api/forge")).json()["pending"]] == [129]
        assert len((await client.get(route)).json()["revisions"]) == 3
        assert (await client.get("/api/issues/" + issue)).json()["revisions"] == before["revisions"]
        hook = receiver(forge, "mock-signing-key")
        data = b'{"repository":{"id":45},"action":"edited","issue":{"number":128}}'
        headers = {"X-GitHub-Event": "issues", "X-GitHub-Delivery": str(uuid4())}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=hook), base_url="http://localhost") as inbound:
            assert (await inbound.post("/github", content=data, headers=headers)).status_code == 403
            headers["X-Hub-Signature-256"] = "sha256=" + hmac.new(b"mock-signing-key", data, hashlib.sha256).hexdigest()
            for _ in range(2):
                assert (await inbound.post("/github", content=data, headers=headers)).status_code == 202
        with forge.store.transaction() as db:
            assert len(rows(db, "external_events")) == 1
        # 真正等到后台扫描和队列完成，以免只测到请求入库。
        for _ in range(200):
            event = (await client.get("/api/forge")).json()["events"][0]
            if event["status"] == "done":
                break
            await asyncio.sleep(.1)
        assert event["status"] == "done"
        assert manager.jobs.get(event["job"])["status"] == "completed"
        takeover = await post(client, route + "/handoff", {"version": "0", "owner": "甲", "note": "核对日志", "action": "take"})
        assert takeover["owner"] == "甲"
        reply = dict(request=str(uuid4()), version=options["bindings"][0]["version"], number=128, text="已确认只读路径")
        assert (await client.post(route + "/comment", json=reply)).status_code == 409
        assert (await post(client, route + "/comment", reply))["remote"] == "20"
        assert remote.calls.count(("POST", "/issues/128/comments")) == 1
        assert (await client.post(route + "/handoff", json={"version": "0", "owner": "", "note": "旧窗口", "action": "resume"})).status_code == 409
        await post(client, "/api/forge/connections/demo", method="DELETE")
        assert (await client.post(path + "/sync")).status_code == 409
        assert classify("permission denied AssertionError") == "权限或凭据"


def test_check_order(tmp_path):
    """在 tmp_path 中注入同一工作流乱序重跑、旧提交和取消结果，验证不覆盖当前版本。"""
    from agent_harness.forge.checks import record_checks
    app = issue_app(tmp_path)
    forge = app.state.manager.forge
    current = dict(issue="one", project="form", run="candidate", number=37, head="new", base_sha="base")
    failure = dict(head="new", target="new", attempt=1, kind="actions", name="test", check=123, source="runner",
                   finished="2026-01-01", state="failure", detail="AssertionError", reason="断言失败")
    with forge.store.transaction() as db:
        first = record_checks(db, current, [failure], [], True)
        assert first["eligible"]
        second = record_checks(db, first, [dict(failure, attempt=2, state="success")], [], True)
        late = record_checks(db, second, [failure, dict(failure, check=456, head="old", target="old")], [], True)
        assert late["ci"] == "通过" and late["evidence"] == second["evidence"] and not late["eligible"]
        cancelled = record_checks(db, late, [dict(failure, attempt=3, state="cancelled")], [], True)
        assert not cancelled["eligible"] and cancelled["ci"] == "需核对"
        assert len(rows(db, "forge_notices")) == 1


def test_invalid_targets(tmp_path, monkeypatch):
    """在 tmp_path 核对其他仓库、PR 地址、旧版本及授权撤销，monkeypatch 仅替换本地凭据。"""
    asyncio.run(invalid_targets(tmp_path, monkeypatch))


async def invalid_targets(root, monkeypatch):
    """复用 root 模拟项目，确认跨仓链接不会被解析成可执行的外部请求。"""
    app, remote = await setup(root, monkeypatch)
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        issue, draft, binding = await bind(client)
        path = "/api/forge/projects/form"
        count = len(remote.calls)
        for url in ("https://github.com/demo/project/pull/128", "https://github.com/other/project/issues/128",
                    "http://localhost/issues/128"):
            assert (await client.post(path + "/import", json={"url": url})).status_code == 409
        assert len(remote.calls) == count
        rule = await post(client, path + "/rules", {"label": "bug", "repair": True})
        active = await post(client, path + "/rules/enable", {"version": rule["version"]})
        assert (await client.post(path + "/rules/pause", json={"version": rule["version"]})).status_code == 409
        await post(client, path + "/rules/revoke", {"version": active["version"]})
        await post(client, path + "/disable", {"version": binding["version"]})
        assert (await client.post(path + "/sync")).status_code == 409
        assert (await client.get("/api/issues?q=128&size=1")).json()["items"][0]["id"] == issue
        assert (await client.get("/api/issues?offset=1")).json()["items"] == []

def test_conditional_issue_sync():
    """无评论的原文可按 ETag 跳过，存在评论时仍要读取独立的评论修订。"""
    from agent_harness.forge.github import GitHub, issue

    def respond(request):
        """模拟 request 在未变化、增加评论和仅编辑评论时的响应差异。"""
        if request.headers.get("if-none-match") == '"empty"':
            return httpx.Response(304)
        if request.url.path.endswith("/comments"):
            return httpx.Response(200, json=[{"id": 3, "body": "新评论"}])
        has_comments = request.url.path.endswith("/2")
        return httpx.Response(200, json=dict(id=1, number=2 if has_comments else 1, title="问题", state="open",
            updated_at="2026-12-11T01:00:00Z", comments=int(has_comments)), headers={"ETag": '"empty"'})

    async def check():
        """核对首次请求保存条件值，以及后续未变化时不会重复入库。"""
        client = GitHub("fixture", httpx.MockTransport(respond))
        current = await issue(client, "demo/project", 1)
        assert current["etag"] == '"empty"'
        assert await issue(client, "demo/project", 1, etag=current["etag"]) is None
        other = await issue(client, "demo/project", 2)
        assert not other["etag"] and other["comments"][0]["body"] == "新评论"

    asyncio.run(check())
