"""将已发现的新单转为可追踪的待办；模型只整理事实，宿主独占授权、派发和版本判定。"""

import re
from uuid import uuid4

from agent_harness.issues.intake import IntakeRequest, understand
from agent_harness.issues.materials import redact
from agent_harness.schemas import IssueDraft
from agent_harness.work.tasks import TaskError
from .models import ImportRequest, Supplement
from .sources import Preview, import_report
from .store import digest, get, put, rows
from .tapd import TapdClient, source_link


def scope_digest(forge, project: str) -> str:
    """计算 project 的执行条件指纹。模型、目录、权限或登记命令改变均需重新审核，不记录凭据。"""
    from agent_harness.web.jobs import directory_identity, source_policy
    preset = forge.manager.issue_book.preset(project)
    config = forge.manager.run_config
    return digest(preset.path, directory_identity(preset.path), source_policy(preset), config.model_dump(mode="json"),
                  config.model_versions(), preset.issue_auto_repair, preset.issue_repeat_limit,
                  forge.manager.worker.public("operator") if forge.manager.worker else None)


def validate_policy(forge, project: str, body, source: str) -> dict:
    """验证 project 的来源筛选和预授权 body，返回不含凭据的规则。source 只能来自宿主路由。"""
    preset = forge.manager.issue_book.preset(project)
    policy = body.intake
    if source == "github":
        if policy.mode != "manual" and (not body.issues or not body.label.strip()):
            raise TaskError("intake_filter", "自动分析前请启用新工单发现并限定受信任的标签。")
        if body.label != body.label.strip():
            raise TaskError("intake_filter", "标签两端不能包含空白。")
    elif (not body.owner.strip() or body.owner != body.owner.strip()
          or re.search(r"[,;|；，%*]", body.owner)
          or any(not re.fullmatch(r"[\w.-]{1,80}", value) or value.casefold() in {"closed", "deleted", "已关闭"}
                 for value in body.statuses)):
        raise TaskError("intake_filter", "请指定一个准确的处理人和有效的待办状态值。")
    if policy.checks and (policy.mode != "start" or not set(policy.checks) <= set(preset.issue_argv)
                          or len(set(policy.checks)) != len(policy.checks)):
        raise TaskError("intake_checks", "自动验收仅可选择已登记的检查，且须启用自动首修。")
    return dict(body.model_dump(mode="json"), project=project, source=source, enabled=False,
                scope=scope_digest(forge, project), version=uuid4().hex)


def toggle(forge, db, rule: dict, action: str) -> dict:
    """切换 rule 对应来源的 action，切断旧代次自动作业，保留人工接手和未回答的澄清，撤销时清空待办。"""
    table = "tapd_rules" if rule["source"] == "tapd" else "forge_rules"
    project = rule["project"]
    if action == "revoke":
        db.execute(f"DELETE FROM {table} WHERE project=?", (project,))
        db.execute("DELETE FROM forge_actions WHERE project=? AND json_extract(body,'$.rule')=?",
                   (project, rule["version"]))
        return {"revoked": True}
    if action not in {"enable", "pause"}:
        raise TaskError("forge_rule", "未知规则操作。")
    if action == "enable" and rule["intake"]["mode"] != "manual" and rule["scope"] != scope_digest(forge, project):
        raise TaskError("intake_changed", "执行条件已变化，请重新保存规则。")
    version = uuid4().hex
    for item in rows(db, "forge_actions", project, limit=-1):
        if item["kind"] == "triage" and item["rule"] == rule["version"]:
            if item["stage"] == "analyzing":
                item.update(stage="error", error="授权已变化，未采用分析结果，请核对后再试。")
            put(db, "forge_actions", item["id"], dict(item, rule=version, version=uuid4().hex))
    return put(db, table, project, dict(rule, enabled=action == "enable", version=version))


def authorize(forge, db, context: dict) -> dict:
    """在 db 内重读 context 对应的绑定与授权，返回有效规则；以来源和版本拒绝过期待办与排队请求。"""
    project = context["project"]
    tapd = context["source"] == "tapd"
    rule = get(db, "tapd_rules" if tapd else "forge_rules", project, True)
    binding = get(db, "tapd_bindings" if tapd else "repository_bindings", project, True)
    if (not rule["enabled"] or rule["version"] != context["rule"] or binding["version"] != rule["binding"]
            or not forge.manager.plan.has_service("issue.source." + context["source"])):
        raise TaskError("intake_revoked", "来源绑定或授权已变化，请重新核对规则。")
    if not tapd:
        forge.check(binding, db)
    if rule["intake"]["mode"] != "manual" and rule["scope"] != scope_digest(forge, project):
        raise TaskError("intake_changed", "项目、模型或权限已变化，请重新保存并确认自动处理规则。")
    return rule


def discover_item(db, key: str, rule: dict, data: dict, link: str) -> None:
    """按 key 记录 rule 命中的 data 和可信 link。同一修订不重新分析，已人工接手的事项保持暂停。"""
    old = get(db, "forge_actions", key)
    fingerprint = digest(data["updated"], data["title"])
    if old and old["rule"] == rule["version"] and (old["revision"] == fingerprint or old["stage"] == "manual"):
        return
    put(db, "forge_actions", key, dict(project=rule["project"], kind="triage", source=rule["source"],
        number=data["number"], title=data["title"], url=link, rule=rule["version"], version=uuid4().hex,
        revision=fingerprint, stage="manual" if rule["intake"]["mode"] == "manual" else "pending",
        questions=[], supplement="", error=""))


async def assigned(forge, project: str, rule: dict) -> list[dict]:
    """读取 project 当前绑定中命中 rule 的 TAPD 缺陷，不读取附件和评论，不写入本地。"""
    source = forge.manager.plan.get("issue.source.tapd")(forge, project)
    if source.binding["version"] != rule["binding"]:
        raise TaskError("tapd_binding", "空间绑定已变更。")
    client = await source.open()
    return await client.assigned(rule["owner"], rule["statuses"])


async def sync_tapd(forge, binding: dict, version: str) -> None:
    """在绑定 binding 的统一作业内同步 TAPD 缺陷。version 为入队授权，完整分页成功后才更新可见待办。"""
    project = binding["project"]
    context = dict(project=project, rule=version, source="tapd")
    with forge.store.transaction() as db:
        rule = authorize(forge, db, context)
    entries = await assigned(forge, project, rule)
    with forge.store.transaction() as db:
        authorize(forge, db, context)
        current = set()
        for data in entries:
            name = f"tapd:{binding['workspace_id']}:bug:{data['number']}"
            key = digest(project, name)
            if db.execute("SELECT 1 FROM issues WHERE project=? AND source=?", (project, name)).fetchone():
                continue
            current.add(key)
            discover_item(db, key, rule, data, source_link(binding["workspace_id"], "bug", data["number"]))
        for item in rows(db, "forge_actions", project, limit=-1):
            if item["kind"] == "triage" and item["source"] == "tapd" and item["id"] not in current:
                db.execute("DELETE FROM forge_actions WHERE id=?", (item["id"],))
    await process_pending(forge, rule)


def _current(db, item: dict) -> dict:
    """核对待办 item 的修订并返回 db 中原记录；人工操作、换版或重复导入会使旧动作失效。"""
    stored = get(db, "forge_actions", item["id"])
    if not stored or stored["kind"] != "triage" or stored["version"] != item["version"] or stored["rule"] != item["rule"]:
        raise TaskError("intake_stale", "工单已经被处理或更新，请刷新。")
    return stored


def change(db, item: dict, stage: str, **updates) -> dict:
    """在 db 内原子推进 item 到 stage，合并宿主生成的 updates，返回下一版记录。"""
    stored = _current(db, item)
    return put(db, "forge_actions", stored["id"], dict(stored, version=uuid4().hex, stage=stage, **updates))


def supplement(forge, key: str, body: Supplement) -> dict:
    """用 body 对 key 指向的待办补充或接手。只改变本地状态，重新分析由下一次受权同步负责。"""
    with forge.store.transaction() as db:
        item = get(db, "forge_actions", key, True)
        if item["kind"] != "triage" or item["version"] != body.version:
            raise TaskError("intake_stale", "待办已更新，请刷新后操作。")
        if body.action == "take":
            return change(db, item, "manual", error="", questions=[])
        rule = authorize(forge, db, item)
        if rule["intake"]["mode"] == "manual" or item["stage"] not in {"questions", "error"}:
            raise TaskError("intake_state", "当前待办不支持重新分析。")
        if item["stage"] == "questions" and not body.text.strip():
            raise TaskError("intake_answer", "请先回答澄清问题。")
        extra = "\n".join(filter(None, [item["supplement"], redact(body.text.strip())]))
        if len(extra) > 8000:
            raise TaskError("intake_answer", "补充说明累计不能超过 8000 字，请改用人工导入。")
        return change(db, item, "pending", supplement=extra, questions=[], error="")


def check_preview(item: dict, rule: dict, preview: Preview) -> None:
    """核对 preview 的来源身份和当前筛选条件，防止远端改派、关单、去标签后仍处理 item。"""
    info = preview.info
    if item["source"] == "tapd":
        valid = (digest(item["project"], preview.key) == item["id"]
                 and TapdClient.assigned_to(info, rule["owner"], rule["statuses"]))
    else:
        valid = (preview.key == "github:" + item["id"] and info["state"] == "open"
                 and rule["issues"] and rule["label"] in info["labels"])
    if not valid:
        raise TaskError("intake_moved", "工单已不符合来源筛选条件，请重新同步。")


def accept(forge, db, item: dict, preview: Preview, value: dict) -> None:
    """在原子建单的 db 事务内复核 item 和 preview，为 value 持久记录一次首修意图。"""
    rule = authorize(forge, db, item)
    _current(db, item)
    check_preview(item, rule, preview)
    if rule["intake"]["mode"] == "start":
        put(db, "intake_orders", value["id"], dict(
            issue=value["id"], project=item["project"], source=item["source"], rule=item["rule"],
            key=item["id"], url=item["url"], preview=preview.version, version=value["version"] + 1,
            stage="ready", request=uuid4().hex, base=preview.commit, revision=value["revisions"][-1]["revision"],
        ), insert=True)


async def _analyze(forge, item: dict, rule: dict) -> None:
    """读取 item 的最新版本并按 rule 分析正文。追问不建单，模型不可指定路径、权限、命令或审批。"""
    source = forge.manager.plan.get("issue.source." + item["source"])(forge, item["project"])
    request = ImportRequest(source=item["source"], url=item["url"], supplement=item["supplement"])
    preview = await source.read(request)
    check_preview(item, rule, preview)
    with forge.store.transaction() as db:
        _current(db, item)
        authorize(forge, db, item)
    text = preview.info["title"] + "\n" + preview.info["body"]
    if item["supplement"]:
        text += "\n\n【用户补充】\n" + item["supplement"]

    def revalidate() -> None:
        """模型并发槽可能长时间被占用，实际发送前必须确认该次分析仍被授权且没有人工接手。"""
        with forge.store.transaction() as db:
            _current(db, item)
            authorize(forge, db, item)

    result = await understand(forge.manager, IntakeRequest(project_id=item["project"], description=text),
                              authorize=revalidate)
    if result["questions"]:
        with forge.store.transaction() as db:
            change(db, item, "questions", questions=result["questions"])
        return
    policy = rule["intake"]
    draft = IssueDraft.model_validate({**result["draft"], "delivery": policy["delivery"], "repair_limit": policy["repairs"]})
    updated = request.model_copy(update={"version": preview.version, "draft": draft})
    await import_report(forge, item["project"], updated, claim=item)


async def process_pending(forge, rule: dict) -> None:
    """按 rule 批量上限逐张认领新报告。每次分析前先持久化认领，中断或失败不自动重发付费请求。"""
    if rule["intake"]["mode"] == "manual":
        return
    with forge.store.transaction() as db:
        pending = [item for item in reversed(rows(db, "forge_actions", rule["project"], limit=-1))
                   if item["kind"] == "triage" and item["rule"] == rule["version"] and item["stage"] == "pending"]
    for original in pending[:rule["intake"]["batch"]]:
        if forge.manager._closing or forge.manager.jobs.paused:
            return
        with forge.store.transaction() as db:
            # 扫描和认领之间可能有人接手或另一同步先认领。只跳过旧行，不能使其余待办一起失败。
            if get(db, "forge_actions", original["id"]) != original:
                continue
            authorize(forge, db, original)
            item = change(db, original, "analyzing")
        message = "分析中断，结果未确认，请人工核对后重试。"
        try:
            await _analyze(forge, item, rule)
        except TaskError as error:
            message = error.message
        except (ValueError, OSError):
            message = "无法读取完整的工单材料，请核对后重试。"
        finally:
            # 成功、待补充或人工接手均已换版；只有本次认领仍有效才记录错误。
            with forge.store.transaction() as db:
                stored = get(db, "forge_actions", item["id"])
                if stored and stored["version"] == item["version"]:
                    change(db, item, "error", error=message)
    from .orders import drain
    await drain(forge)


def recover(forge) -> None:
    """宿主启动时仅标记中断的模型分析，不补发；已提交的建单意图由统一队列恢复。"""
    with forge.store.transaction() as db:
        for item in rows(db, "forge_actions", limit=-1):
            if item["kind"] == "triage" and item["stage"] == "analyzing":
                change(db, item, "error", error="上次分析中断，结果未知，请核对后重试。")
