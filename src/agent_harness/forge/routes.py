"""同源操作入口。远端材料、批准版本与动作权限由宿主按项目核对。"""

import asyncio
import json
from uuid import UUID, uuid4

from agent_harness.issues.models import Question
from agent_harness.issues.service import read_book
from agent_harness.projects import ProjectError
from agent_harness.work.tasks import TaskError
from .models import Binding, Comment, Confirmation, Connection, ImportRequest, Publish, Rule, Transfer, Version
from .models import TapdBinding, TapdRule, Supplement
from . import intake
from .sources import import_report
from . import tapd_source
from .store import digest, get, put, rows
from .delivery import preview, reconcile, verify
from .sync import repair, review_pr


def source_label(db, value: dict) -> str:
    """从 db 中为可见工单 value 取列表与通知共用的来源标识。手工单沿用来源，未填写时返回空串。"""
    external = rows(db, "external_issues", issue=value["id"], limit=1)
    if external:
        return f"GitHub #{external[0]['number']}"
    if value["source"].startswith("tapd:"):
        # 仅展示业务类型和原单号，去重和跳转仍使用冻结的完整来源。
        _, _, kind, number = value["source"].split(":")
        label = {"bug": "缺陷", "story": "需求", "task": "任务"}[kind]
        return f"TAPD {label} #{number}"
    return value["source"]


def overview(forge, db, value):
    """为可见工单 value 补充远端事实和下一步，db 仅查询当前候选对应的记录。"""
    issue = value["id"]
    pr = get(db, "pull_requests", issue)
    handoff = get(db, "handoffs", issue) or {}
    result = forge.manager.issue_book.summary(db, value)
    result["source"] = source_label(db, value)
    if pr:
        result.update(pr=pr["number"], ci=pr["ci"], head=pr["head"])
    order = get(db, "intake_orders", issue)
    # 执行前失去授权时不会生成 Run，但本次尝试仍是被阻塞的原因。人工换版/新一轮后不再展示旧结论。
    last_attempt = value["runs"][-1]["run_id"] if value["runs"] else None
    if order and last_attempt == order.get("run") and value["version"] == order["version"]:
        reason = order.get("reason", "")
        if reason and order["stage"] == "done" and db.execute(
                "SELECT 1 FROM issue_reviews WHERE run_id=? LIMIT 1", (last_attempt,)).fetchone():
            reason = ""  # 已有人接手验收，不再提示需要人工发起。
        result["intake"] = {"stage": order["stage"], "reason": reason}
    stage = result["stage"]
    current = pr and pr["run"] == (result["latest"] or {}).get("run_id")
    if stage in ("已关闭", "已归档", "暂缓"):
        group = stage
    elif (current and pr["state"] == "merged") or stage == "已采纳":
        group = "已交付"
    elif (result.get("intake") or {}).get("stage") == "blocked" or handoff.get("action") == "take" or stage in ("待核对", "执行失败", "待返修") or current and (
            pr["ci"] in {"失败", "检查不全", "需核对"} or pr["changed"] or pr["state"] == "closed"):
        group = "被阻塞"
    elif stage in {"待审批", "待修复"}:
        group = stage
    elif stage == "待补充":
        group = "待澄清"
    elif stage in {"准备中", "排队中", "修复中", "验证中"}:
        group = "执行中"
    elif current and pr["state"] == "open":
        group = "等待合并" if pr["ci"] == "通过" else "等待 CI"
    elif stage == "已批准":
        group = "待采纳"
    else:
        group = "待我审阅"
    result.update(group=group, owner=handoff.get("owner", ""))
    return result


def page(forge, project, stage, q, since, offset, size):
    """在数据库按 project、q 和 since 预筛，核对可见性后按 stage 汇总和分页。"""
    result, counts, total = [], {}, 0
    with forge.store.transaction() as db:
        query = """SELECT i.body FROM issues i LEFT JOIN external_issues e ON e.issue=i.id
            WHERE (?='' OR i.project=?) AND (?='' OR json_extract(i.body,'$.updated_at')>=?)
            AND (?='' OR instr(lower(json_extract(i.body,'$.revisions[#-1].actual') || ' ' || i.id || ' ' ||
            coalesce(i.source,'') || ' ' || coalesce(json_extract(e.body,'$.number'),'')),lower(?))>0)
            ORDER BY json_extract(i.body,'$.updated_at') DESC,i.id"""
        for record in db.execute(query, (project, project, since, since, q, q)):
            value = json.loads(record[0])
            try:
                forge.manager.issue_book.visible(db, value)
            except TaskError:
                continue
            item = overview(forge, db, value)
            counts[item["group"]] = counts.get(item["group"], 0) + 1
            if stage and item["group"] != stage:
                continue
            if offset <= total < offset + size:
                result.append(item)
            total += 1
    return dict(items=result, total=total, counts=counts)


def install(app, manager):
    """挂载 app 的远端工作台，始终使用 manager 当前插件与工作存储。"""
    forge = manager.forge

    @app.get("/api/forge")
    def options():
        """返回当前连接、项目和待处理项，不向浏览器暴露任何凭据值。"""
        with forge.store.transaction() as db:
            bindings = rows(db, "repository_bindings", limit=-1)
            rules = rows(db, "forge_rules", limit=-1)
            tapd_rules = rows(db, "tapd_rules", limit=-1)
            enabled = {r["version"] for r in rules + tapd_rules if r["enabled"]}
            pending = [a for a in rows(db, "forge_actions", limit=-1) if a["kind"] == "triage" and a["rule"] in enabled]
            notices = []
            for item in rows(db, "forge_notices", limit=100):
                if item["read"]:
                    continue
                try:
                    book = read_book(db, item["issue"])
                    manager.issue_book.visible(db, book)
                except TaskError:
                    continue
                # 待办跨项目、跨页展示，不能依赖列表首页或工单标题来区分通知。
                notices.append(dict(item, project=book["project_id"], source=source_label(db, book)))
            return dict(enabled=forge.enabled, desktop=bool(forge.native),
                        tapd_enabled=manager.plan.has_service("issue.source.tapd"),
                        tapd=[tapd_source.public(row) for row in rows(db, "tapd_bindings", limit=-1)], accounts=[
                dict(id=c["id"], login=c["login"], version=c["version"]) for c in rows(db, "forge_connections")],
                bindings=bindings, rules=rules, tapd_rules=tapd_rules, pending=pending, notices=notices,
                 available_checks={preset.id: preset.issue_argv for preset in manager.catalog.project_presets()},
                 automatic_checks=manager.run_config.permission_policy.verification == "allow" and manager.run_config.permission_mode == "workspace_edit",
                events=rows(db, "external_events", limit=20), webhook=bool(forge.receiver and not forge.receiver.done()))

    @app.post("/api/forge/connections")
    async def connect(body: Connection):
        """检查 body 账号并返回已验证的登录名。"""
        item = await forge.connect(body)
        return {"login": item["login"]}

    @app.delete("/api/forge/connections/{name}")
    async def remove(name: str):
        """移除 name 关联的本机凭据和新作业权限。"""
        return await forge.remove(name)

    @app.put("/api/forge/projects/{project}")
    async def bind(project: str, body: Binding):
        """保存 project 的仓库绑定 body，修改后需重新启用自动化。"""
        return await forge.bind(project, body)

    @app.post("/api/forge/projects/{project}/disable")
    def disable(project: str, body: Version):
        """离线暂停 project，不需要失效凭据仍可联网。"""
        with forge.store.transaction() as db:
            item = get(db, "repository_bindings", project, True)
            if item["version"] != body.version:
                raise TaskError("forge_changed", "绑定已更新，请刷新。")
            db.execute("DELETE FROM forge_rules WHERE project=?", (project,))
            return put(db, "repository_bindings", project, dict(item, enabled=False, version=uuid4().hex))

    @app.put("/api/forge/projects/{project}/tapd")
    async def bind_tapd(project: str, body: TapdBinding):
        """核验 body 的只读空间，绑定本地 project，返回不含凭据的摘要。"""
        return await tapd_source.bind(forge, project, body)

    @app.delete("/api/forge/projects/{project}/tapd")
    async def remove_tapd(project: str):
        """移除 project 的 TAPD 绑定，不删除已导入的资料。"""
        return await tapd_source.remove(forge, project)

    @app.post("/api/forge/projects/{project}/import")
    async def import_issue(project: str, body: ImportRequest):
        """预览或确认 body 的外部报告，重复导入直接返回 project 已有工单。"""
        return await import_report(forge, project, body)

    @app.post("/api/forge/projects/{project}/sync")
    async def sync(project: str):
        """提交 project 的远端读取任务，返回共用队列作业。已启用的规则可在本地触发模型和修复。"""
        return forge.enqueue(forge.binding(project), str(uuid4()))

    @app.post("/api/forge/pending/{key}")
    async def pending_item(key: str, body: Supplement):
        """处理 key 的本地补充或接手，返回新版本。补充后请求一次同步，调度暂停时等待用户恢复。"""
        item = intake.supplement(forge, key, body)
        if body.action == "retry":
            try:
                if item["source"] == "tapd":
                    with forge.store.transaction() as db:
                        rule = intake.authorize(forge, db, item)
                        binding = get(db, "tapd_bindings", item["project"], True)
                    forge.enqueue(binding, str(uuid4()), "tapd_sync", rule=rule, force=True)
                else:
                    forge.enqueue(forge.binding(item["project"]), str(uuid4()), rule={"version": item["rule"]}, force=True)
            except TaskError as error:
                with forge.store.transaction() as db:
                    item = intake.change(db, item, "error", error="补充已保存，未能排队。" + error.message)
        return item

    @app.post("/api/forge/projects/{project}/tapd-rules")
    def configure_tapd(project: str, body: TapdRule):
        """为 project 保存暂停的 TAPD 处理人筛选 body，必须另行授权后才会生效。"""
        if not manager.plan.has_service("issue.source.tapd"):
            raise TaskError("forge_disabled", "当前组合未启用 TAPD。")
        rule = intake.validate_policy(forge, project, body, "tapd")
        with forge.store.transaction() as db:
            binding = get(db, "tapd_bindings", project, True)
            return put(db, "tapd_rules", project, dict(rule, binding=binding["version"]))

    @app.post("/api/forge/projects/{project}/tapd-rules/{action}")
    async def tapd_action(project: str, action: str, body: Version):
        """用 body 保护 project 的 TAPD 授权 action；预览不发送给模型，同步复用持久队列。"""
        with forge.store.transaction() as db:
            rule = get(db, "tapd_rules", project, True)
            binding = get(db, "tapd_bindings", project, True)
            if rule["version"] != body.version or rule["binding"] != binding["version"]:
                raise TaskError("forge_stale", "规则已被替换，请刷新。")
            if action in {"enable", "pause", "revoke"}:
                return intake.toggle(forge, db, rule, action)
        if action == "sync":
            return forge.enqueue(binding, str(uuid4()), "tapd_sync", rule=rule)
        if action != "preview":
            raise TaskError("forge_rule", "未知规则操作。")
        return {"matches": [item["number"] for item in await intake.assigned(forge, project, rule)]}

    @app.post("/api/forge/projects/{project}/rules")
    def configure(project: str, body: Rule):
        """保存暂停规则 body，按 project 清除旧游标，返回审核用版本。"""
        binding = forge.binding(project)
        with forge.store.transaction() as db:
            forge.check(binding, db)
            db.execute("DELETE FROM sync_cursors WHERE project=?", (project,))
            rule = intake.validate_policy(forge, project, body, "github")
            return put(db, "forge_rules", project, dict(rule, binding=binding["version"]))

    @app.post("/api/forge/projects/{project}/rules/{action}")
    async def rule_action(project: str, action: str, body: Version):
        """按 body 版本预览匹配项，或启用、暂停、撤销 project 授权。预览不会启动模型。"""
        binding = forge.binding(project)
        with forge.store.transaction() as db:
            item = get(db, "forge_rules", project, True)
            if item["version"] != body.version or item["binding"] != binding["version"]:
                raise TaskError("forge_stale", "规则已被替换，请刷新。")
            if action in {"enable", "pause", "revoke"}:
                return intake.toggle(forge, db, item, action)
        if action != "preview":
            raise TaskError("forge_rule", "未知规则操作。")
        client, _ = await forge.open(binding)
        sample = await client.call(f"/repos/{binding['repo']}/issues",
                                   {"per_page": 30, "state": "open", **({"labels": item["label"]} if item["label"] else {})})
        return {"matches": [x["number"] for x in sample if "pull_request" not in x] if item["issues"] else [],
                "repair": bool(item["ci"] and item["repair"] and manager.issue_book.preset(project).issue_auto_repair)}

    @app.get("/api/forge/issues/{issue}")
    def detail(issue: UUID):
        """按 issue 的可见性返回历史发布与当前检查，保持本地验收与远端结论分离。"""
        value = manager.issue_book.get(issue)
        key = str(issue)
        with forge.store.transaction() as db:
            pr = get(db, "pull_requests", key)
            checks = [get(db, "ci_checks", x, True) for x in pr["checks"]] if pr else []
            versions = rows(db, "external_revisions", issue=key, limit=300)
            return dict(source=next(iter(rows(db, "external_issues", issue=key)), None), revisions=versions,
                pr=pr, checks=checks, history=rows(db, "ci_checks", issue=key, limit=60),
                handoff=get(db, "handoffs", key), transfers=[i for i in rows(db, "forge_actions", issue=key) if i["kind"] == "handoff"],
                publications=rows(db, "publications", issue=key, limit=30), steps=rows(db, "publication_steps", issue=key),
                summary=overview(forge, db, value), repair_limit=value["revisions"][-1]["repair_limit"],
                spent=manager.issue_book.spent_from(db, value))

    @app.post("/api/forge/issues/{issue}/preview")
    async def prepare(issue: UUID, body: Publish):
        """核对 body 候选与远端状态，返回 issue 的固定发布预览。"""
        return await preview(forge, str(issue), body)

    @app.post("/api/forge/issues/{issue}/publish")
    async def confirm(issue: UUID, body: Confirmation):
        """提交已确认的 body 版本，只允许操作当前 issue 绑定的草稿分支。"""
        with forge.store.transaction() as db:
            value = get(db, "publications", body.preview, True)
        if value["issue"] != str(issue) or value["fingerprint"] != body.fingerprint:
            raise TaskError("forge_stale", "发布预览版本不匹配。")
        binding = forge.binding(value["project"])
        verify(forge, binding, value)
        return forge.enqueue(binding, value.get("retry", value["id"]), "publish", value)

    @app.post("/api/forge/issues/{issue}/reconcile")
    async def inspect(issue: UUID, body: Confirmation):
        """仅核对 issue 未决的 body 发布结果，拒绝对进行中的请求并行核对。"""
        manager.issue_book.get(issue)
        with forge.store.transaction() as db:
            value = get(db, "publications", body.preview, True)
            if value["issue"] != str(issue) or value["fingerprint"] != body.fingerprint:
                raise TaskError("forge_stale", "发布版本不匹配。")
            job = db.execute("SELECT body FROM jobs WHERE id=?", (value.get("retry", value["id"]),)).fetchone()
            if not job or json.loads(job[0])["status"] in ("queued", "running", "preparing"):
                raise TaskError("forge_busy", "请等待当前发布作业结束。")
        async with forge.locks.setdefault(value["project"], asyncio.Lock()):
            return await reconcile(forge, value)

    @app.post("/api/forge/issues/{issue}/repair")
    async def retry(issue: UUID, body: Version):
        """再次从远端同步 issue 的证据后尝试按 body 版本接纳返修。"""
        book = manager.issue_book.get(issue)
        binding = forge.binding(book["project_id"])
        with forge.store.transaction() as db:
            pr = get(db, "pull_requests", issue, True)
        client, _ = await forge.open(binding)
        await review_pr(forge, binding, client, pr)
        return await repair(forge, binding, str(issue), body.version)

    @app.post("/api/forge/issues/{issue}/comment")
    async def comment(issue: UUID, body: Comment):
        """仅发布人工确认的 body，若前次响应丢失则按标记核对，不重复发送。"""
        from .github import clean
        value = manager.issue_book.get(issue)
        binding = forge.binding(value["project_id"])
        if (value["state"] != "active" or binding["version"] != body.version or not body.text.strip()
                or clean(body.text) != body.text or manager.run_config.permission_policy.write == "deny"):
            raise TaskError("forge_comment", "请核对仓库授权、工单状态和公开内容。")
        key = str(body.request)
        marker = "<!-- kazami-reply:" + digest(key, str(issue))[:24] + " -->"
        client, _ = await forge.open(binding)
        async with forge.locks.setdefault(binding["project"], asyncio.Lock()):
            with forge.store.transaction() as db:
                source = rows(db, "external_issues", issue=issue, limit=1)
                old = get(db, "forge_actions", key)
                if not source or source[0]["number"] != body.number or source[0]["repo_id"] != binding["repo_id"]:
                    raise TaskError("forge_stale", "工单关联已变化。")
                if old:
                    if old.get("issue") != str(issue) or old.get("fingerprint") != digest(body.text, body.version):
                        raise TaskError("request_conflict", "请求编号对应另一条评论。")
                    if old.get("remote"):
                        return {"remote": old["remote"]}
            path = f"/repos/{binding['repo']}/issues/{body.number}"
            target = await client.call(path)
            if str(target["id"]) != source[0]["remote"] or "pull_request" in target:
                raise TaskError("forge_stale", "远端问题身份已变化。")
            if old:
                found = [c for c in await client.pages(path + "/comments") if marker in (c.get("body") or "")]
                if len(found) != 1:
                    raise TaskError("forge_unknown", "评论回执不明，请核对远端。未自动重复发送。")
                remote = found[0]
            else:
                with forge.store.transaction() as db:
                    forge.check(binding, db)
                    book = read_book(db, issue)
                    manager.issue_book.visible(db, book)
                    if book["state"] != "active":
                        raise TaskError("issue_inactive", "请先恢复工单。")
                    old = put(db, "forge_actions", key, dict(project=binding["project"], issue=str(issue),
                        fingerprint=digest(body.text, body.version), kind="comment"), insert=True)
                    if not old:
                        raise TaskError("request_conflict", "该评论已在处理中。")
                remote = await client.call(path + "/comments", method="POST", data={"body": body.text.strip() + "\n\n" + marker})
            with forge.store.transaction() as db:
                put(db, "forge_actions", key, dict(old, remote=str(remote["id"])))
            return {"remote": str(remote["id"])}

    @app.post("/api/forge/issues/{issue}/handoff")
    def handoff(issue: UUID, body: Transfer):
        """以 body 中的说明更新 issue 的接手代次，同时废止尚未执行的返修。"""
        value = manager.issue_book.get(issue)
        with forge.store.transaction() as db:
            old = get(db, "handoffs", issue) or {}
            if old.get("version", "0") != body.version:
                raise TaskError("forge_stale", "接手状态已变化。")
            record = put(db, "handoffs", issue, dict(issue=str(issue), project=value["project_id"],
                owner=body.owner, note=body.note, action=body.action, version=uuid4().hex))
            put(db, "forge_actions", uuid4(), dict(record, kind="handoff"))
            return record

    @app.post("/api/forge/notifications/{key}")
    def read_notice(key: str):
        """标记 key 通知已读，单独点击不代表接手或批准。"""
        with forge.store.transaction() as db:
            if len(key) == 36:
                row = db.execute("SELECT id FROM forge_notices WHERE json_extract(body,'$.native_id')=?", (key,)).fetchone()
                key = row[0] if row else key
            item = get(db, "forge_notices", key, True)
            manager.issue_book.visible(db, read_book(db, item["issue"]))
            return put(db, "forge_notices", key, dict(item, read=True))

    @app.post("/api/forge/research")
    async def research(body: Question):
        """用 body 在注册项目上先行只读调查；显式选择后才向模型发送命中片段。"""
        try:
            result = await asyncio.to_thread(manager.plan.get("workspace.index"), manager, body)
        except ProjectError as error:
            raise TaskError(error.code, "无法读取当前提交。") from None
        if body.answer:
            from agent_harness.review.analysis import answer
            await answer(manager, result)
        with forge.store.transaction() as db:
            put(db, "forge_actions", result["id"], dict(kind="research", project=body.project_id, result=result))
            db.execute("DELETE FROM forge_actions WHERE json_extract(body,'$.kind')='research' AND rowid NOT IN "
                       "(SELECT rowid FROM forge_actions WHERE json_extract(body,'$.kind')='research' ORDER BY rowid DESC LIMIT 100)")
        return result
