"""单路径回环 Webhook、持久收件和启动补拉，不复用桌面工作台的监听器。"""

import asyncio
import hashlib
import hmac
import json
import os
import time
from uuid import UUID, uuid4

from fastapi import FastAPI, Request, Response

from agent_harness.work.tasks import TaskError
from .store import digest, get, put, rows
from .sync import enabled_rule


def receiver(forge, secret):
    """返回仅接受已签名投递的独立 ASGI 应用，secret 由宿主提供，绝不写入事件表。"""
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.post("/github")
    async def github(request: Request):
        """验证 request 原始字节与仓库范围，只入库同步提示，重复投递仍返回 202。"""
        raw = bytearray()
        async for block in request.stream():
            if len(raw) + len(block) > 2_000_000:
                return Response(status_code=413)
            raw.extend(block)
        signature = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        if not secret or not hmac.compare_digest(signature.encode(), request.headers.get("x-hub-signature-256", "").encode()):
            return Response(status_code=403)
        try:
            delivery = str(UUID(request.headers["x-github-delivery"]))
            hint = forge.manager.plan.get("forge.events")(request.headers["x-github-event"], json.loads(raw))
        except (KeyError, ValueError, TypeError, AttributeError):
            return Response(status_code=400)
        if hint:
            with forge.store.transaction() as db:
                for binding in rows(db, "repository_bindings", limit=-1):
                    if binding["enabled"] and binding["repo_id"] == hint["repo_id"]:
                        key = digest(delivery, binding["project"])
                        put(db, "external_events", key, dict(hint, project=binding["project"], delivery=delivery,
                            binding=binding["version"], rule=enabled_rule(db, binding).get("version"),
                            status="pending"), insert=True)
        return Response(status_code=202)

    return app


async def receive(forge):
    """在显式配置的回环端口运行 forge 专用入口，TLS 由用户已有的 HTTPS 反向代理终止。"""
    import uvicorn
    from contextlib import nullcontext
    try:
        port = int(os.environ["KAZAMI_WEBHOOK_PORT"])
        if not 1024 <= port <= 65535:
            return
        server = uvicorn.Server(uvicorn.Config(receiver(forge, os.environ["KAZAMI_WEBHOOK_SECRET"]),
            host="127.0.0.1", port=port, access_log=False, log_config=None, lifespan="off", proxy_headers=False))
        server.capture_signals = nullcontext  # 外层宿主负责 Ctrl+C 和退出。
        try:
            await server.serve()
        finally:
            if server.started:
                await server.shutdown()
    except (ValueError, OSError, SystemExit):
        # 独立入口失败时工作台和手动同步继续可用。
        return


async def dispatch(forge, due):
    """按时间表 due 和未完成投递同步远端。可在本地触发已授权的建单、首修或返修，响应丢失时查询原作业。"""
    clock = time.monotonic()
    with forge.store.transaction() as db:
        bindings = rows(db, "repository_bindings", limit=-1) if forge.enabled else []
        tapd = [(rule, get(db, "tapd_bindings", rule["project"])) for rule in rows(db, "tapd_rules", limit=-1)
                if rule["enabled"] and rule["minutes"] and forge.manager.plan.has_service("issue.source.tapd")]
        events = [json.loads(x[0]) for x in db.execute(
            "SELECT body FROM external_events WHERE json_extract(body,'$.status') IN ('pending','queued') ORDER BY rowid LIMIT 500")]
        waiting = set()
        valid = {item["version"]: enabled_rule(db, item).get("version") for item in bindings if item["enabled"]}
        for event in events:
            if event["binding"] not in valid or event["rule"] != valid[event["binding"]]:
                event["status"] = "superseded"
                put(db, "external_events", event["id"], event)
                continue
            if event["status"] == "queued":
                row = db.execute("SELECT body FROM jobs WHERE id=?", (event["job"],)).fetchone()
                status = json.loads(row[0])["status"] if row else "failed"
                if status in {"preparing", "running", "queued"}:
                    continue
                # 一次投递只负责一次同步，取消、失败和未知结果不重新派发。定时轮询及手动同步各有独立授权。
                event["status"] = {"completed": "done", "cancelled": "cancelled"}.get(status, "failed")
                put(db, "external_events", event["id"], event)
            if event["status"] == "pending":
                waiting.add(event["binding"])
        notices = [json.loads(x[0]) for x in db.execute(
            "SELECT body FROM forge_notices WHERE json_extract(body,'$.shown')=0 AND json_extract(body,'$.read')=0 LIMIT 10")] if forge.native else []
        for item in notices:
            put(db, "forge_notices", item["id"], dict(item, shown=True))
    for item in notices:
        try:
            forge.manager.issue_book.get(item["issue"])
            await asyncio.wait_for(forge.native.request("notification.show", dict(id=item["native_id"],
                issue_id=item["issue"], title=item["title"], body="打开工单查看证据和下一步。")), 5)
        except Exception:
            continue  # 原生通知失败不丢失页面记录。
    if forge.manager.jobs.paused or forge.manager.jobs.closed:
        return
    from .orders import drain
    await drain(forge)
    for rule, binding in tapd:
        key = rule["version"]
        if binding and clock >= due.get(key, 0):
            try:
                forge.enqueue(binding, str(uuid4()), "tapd_sync", rule=rule)
                due[key] = clock + rule["minutes"] * 60
            except TaskError:
                due[key] = clock + 60
    for binding in bindings:
        key = binding["version"]
        if clock < forge.backoff.get(binding["connection"], 0):
            continue
        if not binding["enabled"] or (not binding["minutes"] and key not in waiting):
            continue
        if clock < due.get("event:" + key, 0) or (clock < due.get(key, 0) and key not in waiting):
            continue
        try:
            job = forge.enqueue(binding, str(uuid4()), rule={"version": valid[key]})
        except TaskError:
            due[key] = due["event:" + key] = clock + 60
            continue
        due[key] = clock + max(60, binding["minutes"] * 60)
        due["event:" + key] = clock + 15
        if job["status"] == "queued":
            with forge.store.transaction() as db:
                for event in events:
                    if event["binding"] == key and event["status"] == "pending":
                        put(db, "external_events", event["id"], dict(event, status="queued", job=job["id"]))


async def tick(forge):
    """生命周期内持续检查 forge 到期同步与通知，暂停调度时不隐式恢复作业。"""
    due = {}
    while not forge.manager._closing:
        try:
            await dispatch(forge, due)
        except (OSError, TaskError, ValueError):
            await asyncio.sleep(10)
        await asyncio.sleep(3)
