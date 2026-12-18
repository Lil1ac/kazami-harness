"""项目级 GitHub 授权、工单导入以及与持久队列的衔接。"""

import asyncio
import json
import os
import re
import time
from uuid import UUID, uuid4

from agent_harness.projects import ProjectError
from agent_harness.work.tasks import TaskError, now
from .github import branch_name
from .store import digest, get, initialize, put, rows


class Forge:
    """只在宿主层接触远端身份，网络调用期间从不持有 SQLite 写事务。"""

    def __init__(self, manager, desktop):
        """绑定 manager 和可选 desktop 桥；无连接时不联网。"""
        self.manager = manager  # 项目、工单和作业由同一宿主管理。
        self.store = manager.management.store  # 共用 SQLite 与调度事务。
        self.native = desktop.native if desktop else None  # 无桌面桥则只使用专用环境凭据。
        self.transport = None  # 测试可注入 httpx 传输，不接受请求配置。
        self.backoff = {}  # 连接受限时的最早恢复时间，避免回调风暴持续请求。
        self.ticker = None  # 在宿主生命周期内启动。
        self.receiver = None  # 可选的单路径回环接收器。
        self.enabled = manager.plan.has_service("forge.repository")  # 来自实际装配。
        self.locks = {}  # 每项目串行处理同步与发布。
        self.drain_lock = asyncio.Lock()  # 避免轮询与一次同步同时准备同一条首修。
        initialize(self.store)

    def start(self):
        """启动一次后台扫描与按需验签入口；未配置规则不会主动联网。"""
        from .events import tick, receive
        if (self.enabled or self.manager.plan.has_service("issue.source.tapd")) and not self.ticker:
            from .intake import recover
            recover(self)
            self.ticker = asyncio.create_task(tick(self))
            if self.enabled and os.getenv("KAZAMI_WEBHOOK_PORT") and os.getenv("KAZAMI_WEBHOOK_SECRET"):
                self.receiver = asyncio.create_task(receive(self))

    async def close(self):
        """退出时停止扫描和接入，已认领的远端动作由统一队列收尾。"""
        tasks = [x for x in (self.ticker, self.receiver) if x]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.ticker = self.receiver = None

    async def secret(self, name, slot):
        """根据 name 与 slot 读取宿主密钥，只返回给固定 GitHub 客户端。"""
        token = (await self.native.request("forge.credential.read", {"key": slot}) if self.native
                 else os.environ.get("KAZAMI_GITHUB_" + name.upper()))
        if not token or not re.fullmatch(r"[a-zA-Z0-9_-]{8,512}", token):
            raise TaskError("forge_token", "请配置对应账号的 GitHub 凭据。")
        return token

    def adapter(self, token):
        """根据已装配插件和临时 token 创建客户端，禁用时拒绝远端操作。"""
        if not self.enabled:
            raise TaskError("forge_disabled", "当前组合未启用 GitHub 插件。")
        return self.manager.plan.get("forge.repository")(token, self.transport)

    async def connect(self, body):
        """核对 body 指定的身份后保存独立版本；失败不会替换现有连接。"""
        slot = "f" + uuid4().hex[:30]
        if body.token and not self.native:
            raise TaskError("forge_token", "Web 版请使用宿主环境中的专用凭据。")
        token = body.token.get_secret_value().strip() if body.token else await self.secret(body.alias, slot)
        if not re.fullmatch(r"[a-zA-Z0-9_-]{8,512}", token):
            raise TaskError("forge_token", "请检查凭据格式。")
        account = await self.adapter(token).call("/user")
        if self.native:
            await self.native.request("forge.credential.write", {"key": slot, "secret": token})
        with self.store.transaction() as db:
            previous = get(db, "forge_connections", body.alias)
            if previous:
                for item in rows(db, "repository_bindings", limit=-1):
                    if item["connection"] == body.alias:
                        put(db, "repository_bindings", item["id"], dict(item, version=uuid4().hex, enabled=False))
                        db.execute("DELETE FROM forge_rules WHERE project=?", (item["id"],))
            result = put(db, "forge_connections", body.alias, dict(slot=slot, login=account["login"],
                         account=str(account["id"]), version=uuid4().hex))
        if previous and self.native:
            await self.native.request("forge.credential.write", {"key": previous["slot"], "secret": ""})
        return result

    async def remove(self, name):
        """先撤销 name 及依赖绑定的使用权，再清除桌面密文；不改远端仓库。"""
        with self.store.transaction() as db:
            record = get(db, "forge_connections", name, True)
            db.execute("DELETE FROM forge_connections WHERE id=?", (name,))
            for binding in rows(db, "repository_bindings", limit=-1):
                if binding["connection"] == name:
                    put(db, "repository_bindings", binding["id"], dict(binding, enabled=False, version=uuid4().hex))
                    db.execute("DELETE FROM forge_rules WHERE project=?", (binding["id"],))
        if self.native:
            await self.native.request("forge.credential.write", {"key": record["slot"], "secret": ""})
        return {"removed": True}

    async def client(self, name, version=None):
        """为 name 核对当前账号，version 非空时禁止替换旧授权。"""
        with self.store.transaction() as db:
            conn = get(db, "forge_connections", name, True)
        if version and conn["version"] != version:
            raise TaskError("forge_changed", "连接已更新，请重新绑定项目。")
        token = await self.secret(name, conn["slot"])
        client = self.adapter(token)
        if str((await client.call("/user"))["id"]) != conn["account"]:
            raise TaskError("forge_changed", "GitHub 账号已变化，请重新建立连接。")
        return client, conn, token

    def check(self, binding, db=None):
        """在外部副作用前核对 binding 当前版本和凭据代次，db 可复用调用方事务。"""
        if db is None:
            with self.store.transaction() as tx:
                return self.check(binding, tx)
        active = get(db, "repository_bindings", binding["project"], True)
        conn = get(db, "forge_connections", active["connection"], True)
        if (not active["enabled"] or active["version"] != binding["version"]
                or conn["version"] != binding["credential"]):
            raise TaskError("forge_changed", "仓库绑定已停用或授权版本发生变化。")

    def binding(self, project):
        """只允许读取已登记项目 project 的启用绑定。"""
        preset = self.manager.issue_book.preset(project)
        with self.store.transaction() as db:
            value = get(db, "repository_bindings", project, True)
            self.check(value, db)
        if str(preset.path.resolve()) != value["path"]:
            raise TaskError("forge_changed", "本地项目路径已变化，请重新绑定。")
        return value

    async def open(self, binding):
        """重新查询 binding 的稳定仓库编号和可读名称，拒绝已转移或同名重建的仓库。"""
        if time.monotonic() < self.backoff.get(binding["connection"], 0):
            raise TaskError("forge_limit", "GitHub 正在限流，请稍后再试。")
        client, _, token = await self.client(binding["connection"], binding["credential"])
        repo = await client.call("/repositories/" + binding["repo_id"])
        if str(repo["id"]) != binding["repo_id"] or repo["full_name"].lower() != binding["repo"].lower():
            raise TaskError("forge_changed", "仓库名称或身份已变化，请使用新名称重新绑定。")
        self.check(binding)
        return client, token

    async def bind(self, project, body):
        """核对本地 project 拥有远端目标提交，body 指定的仓库身份不能覆盖原有映射。"""
        preset = self.manager.issue_book.preset(project)
        if self.manager.run_config.permission_policy.read != "allow":
            raise TaskError("permission_denied", "项目禁止读取。")
        client, conn, _ = await self.client(body.connection)
        repo = await client.repo(body.repo)
        base = branch_name(body.base.strip() or repo["default_branch"])
        commit = await client.head(repo["full_name"], base)
        if not commit:
            raise TaskError("forge_branch", "目标分支不可读或不存在。")
        try:
            await asyncio.to_thread(self.manager.projects._inspect_base, preset, commit)
        except ProjectError:
            raise TaskError("forge_base", "本地仓库没有目标提交，请先获取对应分支并核对项目。") from None
        with self.store.transaction() as db:
            old = get(db, "repository_bindings", project)
            if old and old["repo_id"] != str(repo["id"]) and (rows(db, "external_issues", project) or rows(db, "publications", project)):
                raise TaskError("forge_identity", "该项目已有其他仓库的工单或交付历史，请另行登记项目。")
            if get(db, "forge_connections", body.connection, True)["version"] != conn["version"]:
                raise TaskError("forge_changed", "授权已撤销，请重试。")
            value = body.model_dump()
            value.update(project=project, path=str(preset.path.resolve()), version=uuid4().hex, credential=conn["version"],
                         repo=repo["full_name"], repo_id=str(repo["id"]), base=base, sha=commit,
                         permissions=repo.get("permissions", {}))
            db.execute("DELETE FROM forge_rules WHERE project=?", (project,))
            db.execute("DELETE FROM sync_cursors WHERE project=?", (project,))
            return put(db, "repository_bindings", project, value)

    def notify_run(self, db, job):
        """在 db 中按 job 的实际运行结果提示维护者，普通项目和重复收尾不另行通知。"""
        from .store import notice
        if job.get("intake"):
            from .orders import finish
            finish(self, db, job)
        issue = ((job.get("payload") or {}).get("issue_snapshot") or {}).get("id")
        if not issue or job.get("kind") or not (get(db, "repository_bindings", job.get("project_id")) or {}).get("enabled"):
            return
        label = {"failed": "修复失败", "completed": "修复已结束，待核对", "waiting_input": "修复需要补充信息",
                 "needs_review": "修复中断，等待接手"}.get(job["status"])
        if label:
            notice(db, issue, digest(job["run_id"], job["status"]), label, job.get("error") or job["title"],
                   job["run_id"] if job["status"] == "completed" else None)

    def enqueue(self, binding, key, operation="sync", preview=None, *, rule=None, force=False):
        """用 key 幂等接纳 binding 的同步或发布，preview 是已确认的冻结发布记录，TAPD 传入 rule，GitHub 在事务内核对调度时的 rule 版本，手动同步未传入时取当前版本。force 使补答另起一次同步，避免错过正在处理的批次。"""
        queue = self.manager.jobs
        preset = self.manager.issue_book.preset(binding["project"])
        if queue.closed or self.manager._closing:
            raise TaskError("service_closing", "宿主正在关闭。")
        tapd = operation == "tapd_sync"
        payload = dict(binding=binding["version"], preview=preview and preview["id"], rule=rule and rule["version"])
        title = ("同步 TAPD · " + binding["workspace_id"] if tapd else
                 ("同步 GitHub · " if not preview else "发布草稿 PR · ") + binding["repo"])
        job = dict(id=key, kind="forge", operation=operation, project_id=preset.id, project_label=preset.label,
                   source_path=str(preset.path), session_id=preview and preview["session"], run_id=preview and preview["run"],
                   issue_id=preview and preview["issue"], title=title,
                   status="queued", validation_status="unverified", execution_status=None, created_at=now(), error=None,
                   payload=payload, digest=digest(payload, operation))
        job["resources"] = queue.scope(job)
        with self.store.transaction() as db:
            if tapd:
                from .intake import authorize
                authorize(self, db, dict(project=preset.id, source="tapd", rule=payload["rule"]))
            else:
                self.check(binding, db)
                if operation == "sync":
                    from .sync import enabled_rule
                    # 未开启规则时冻结空授权。旧同步不能在出队时获得后来新增的分析或修复权限。
                    payload["rule"] = enabled_rule(db, binding).get("version")
                    if rule is not None and rule["version"] != payload["rule"]:
                        raise TaskError("intake_changed", "同步规则已变化，旧投递不会重新获得授权。")
                    job["digest"] = digest(payload, operation)
            row = db.execute("SELECT body FROM jobs WHERE id=?", (key,)).fetchone()
            if row:
                old = json.loads(row[0])
                if old.get("digest") != job["digest"]:
                    raise TaskError("request_conflict", "作业编号已被其他操作使用。")
                return queue.public(old, db)
            if not preview and not force:
                pending = db.execute("SELECT body FROM jobs WHERE json_extract(body,'$.kind')='forge' AND "
                    "json_extract(body,'$.project_id')=? AND json_extract(body,'$.operation')=? "
                    "AND json_extract(body,'$.payload.rule') IS ? AND json_extract(body,'$.payload.binding')=? "
                    "AND json_extract(body,'$.status') IN ('queued','preparing','running')",
                    (preset.id, operation, payload["rule"], binding["version"])).fetchone()
                if pending:
                    return queue.public(json.loads(pending[0]), db)
            if db.execute("SELECT count(*) FROM jobs WHERE json_extract(body,'$.status') IN ('queued','preparing','running')").fetchone()[0] >= 100:
                raise TaskError("queue_full", "队列已满，请稍后再试。")
            queue.save(job, db)
        queue.kick()
        return queue.public(job)

    async def run(self, job):
        """在统一租约内运行 job，未知发布结果由发布记录独立核对，不重放写请求。"""
        from .sync import sync
        from .delivery import publish
        if job["operation"] == "tapd_sync":
            with self.store.transaction() as db:
                binding = get(db, "tapd_bindings", job["project_id"], True)
        else:
            binding = self.binding(job["project_id"])
        if binding["version"] != job["payload"]["binding"]:
            raise TaskError("forge_changed", "排队期间仓库绑定发生变化。")
        job.update(status="running")
        self.manager.jobs.save(job)
        async with self.locks.setdefault(binding["project"], asyncio.Lock()):
            if job["operation"] == "tapd_sync":
                from .intake import sync_tapd
                await sync_tapd(self, binding, job["payload"]["rule"])
            elif job["operation"] == "sync":
                try:
                    await sync(self, binding, job["payload"]["rule"])
                except TaskError as error:
                    if error.code == "forge_limit":
                        self.backoff[binding["connection"]] = time.monotonic() + getattr(error, "delay", 60)
                    raise
            else:
                await publish(self, binding, job["payload"]["preview"])
        job.update(status="completed", execution_status="completed", finished_at=now())
        self.manager.jobs.save(job)
