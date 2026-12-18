"""项目工单独立于会话存在。所有修改使用同一 SQLite 事务和乐观版本检查。"""

from copy import deepcopy
import json
from uuid import UUID, uuid4

from agent_harness.forge.store import get as forge_record
from agent_harness.issues.materials import terms
from agent_harness.schemas import IssueSnapshot
from agent_harness.work.tasks import TaskError, encode, now


def empty_book(snapshot: dict, project: str, base: str, source: str = "", source_url: str = "") -> dict:
    """用已确认 snapshot、登记 project、固定 base、去重键 source 和平台核对的 source_url 创建未运行记录。"""
    return dict(id=snapshot["id"], project_id=project, source=source, source_url=source_url, base_commit=base, version=0,
                state="active", created_at=now(), revisions=[snapshot], runs=[], materials=[], relations={},
                investigations=[], threads=[], history=[], ignored=[], experiences=[], groups={}, reviews=[])


def read_book(db, identifier: str) -> dict:
    """从调用方事务 db 读取 identifier 的独立副本，不存在时返回业务错误。"""
    row = db.execute("SELECT body FROM issues WHERE id=?", (str(identifier),)).fetchone()
    if not row:
        raise TaskError("issue_missing", "工单不存在或已删除。")
    return json.loads(row[0])


def write_book(db, value: dict, action: str, detail: str = "") -> None:
    """将 value 与 action、可选 detail 一并写入 db，更新并发版本及时间线。"""
    value["version"] += 1
    value["updated_at"] = now()
    value["history"].append({"at": value["updated_at"], "action": action, "detail": detail})
    # 以脱敏词项建索引，中文使用二元词；整篇原件和图像不进入全文检索。
    db.execute("DELETE FROM issue_search WHERE id=?", (value["id"],))
    db.execute("INSERT INTO issue_search VALUES (?,?,?)", (value["id"], value["project_id"],
               " ".join(sorted(IssueBook.keywords(value))[:1600])))
    db.execute("INSERT INTO issues VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE SET body=excluded.body",
               (value["id"], value["project_id"], value["source"] or None, encode(value)))


def check_version(value: dict, expected: int) -> None:
    """确认 value 仍是页面所见 expected 版本，拒绝覆盖并发更新。"""
    if value["version"] != expected:
        raise TaskError("issue_stale", "工单已更新，请刷新后操作。")


def attempt_status(manager, db, item: dict) -> dict:
    """在 db 读取工单轮次 item 对应的作业状态，按 manager 的运行清单判断能否查看会话和复盘。"""
    row = db.execute("SELECT body FROM jobs WHERE id=?", (item["job"],)).fetchone()
    if not row:
        return dict(status="missing", error="作业记录缺失", regression=None, available=False)
    job = json.loads(row[0])
    # 接纳时就分配编号，准备期取消或启动前失败都可能没有运行清单。读取入口和复盘共用同一边界。
    available = job["status"] not in {"queued", "preparing"} and (manager.runs_root / item["run_id"] / "run.json").is_file()
    return dict(status=job["status"], error=job.get("error"), regression=job.get("validation_status"), available=available)


def open_threads(book: dict) -> list:
    """返回 book 中仍需处理的审阅意见，保留已回应待确认的项目。"""
    return [item for item in book["threads"] if item["state"] not in {"resolved", "dismissed"}]


def protocol_summary(state: dict) -> dict:
    """从本次验收 state 提取稳定引用及失败信号，长输出留在受控原件中。"""
    repair = state.get("repair")
    if repair:
        repair = {**repair, "failures": [{**f, "detail": f["detail"][-240:]} for f in repair["failures"][:8]]}
    return {"job": state.get("check_request_id"), "patch": state.get("patch_sha256"), "status": state["status"], "decision": state.get("decision"),
            "failed": list(dict.fromkeys(row["criterion_id"] for row in state["checks"] if row["status"] != "passed")),
            "repair": repair}


class IssueBook:
    """组织工单与运行、资料、审阅的关系，不授予模型操作工作区的权限。"""

    def __init__(self, manager):
        """绑定当前 manager 及其受保护的工作存储，初始化不扫描仓库。"""
        self.manager = manager  # Web 和 Electron 共用宿主。
        self.store = manager.management.store  # 与作业接纳共享一个事务。

    def preset(self, project: str):
        """按 project 解析仍在登记的 Git 项目，禁止把路径解释为项目 ID。"""
        result = next((p for p in self.manager.catalog.project_presets() if p.id == project), None)
        if result is None:
            raise TaskError("issue_project_missing", "请重新登记工单对应的 Git 项目。")
        return result

    def get(self, identifier) -> dict:
        """返回 identifier 的工单副本，已移入回收站的会话不提供调查入口。"""
        with self.store.transaction() as db:
            value = read_book(db, identifier)
            self.visible(db, value)
            return value

    def visible(self, db, value: dict) -> None:
        """在 db 内核对 value 关联会话的可见性，防止通过工单绕过回收站。"""
        for session in {item["session"] for item in value["runs"]}:
            record = self.manager.management.stored(session, db)
            if record and record["state"] in {"trashed", "purging", "purged"}:
                raise TaskError("issue_hidden", "请先恢复关联会话。")

    def change(self, identifier, version: int, action: str, update, detail: str = "") -> dict:
        """用 version 保护 identifier 的修改，update(db, 工单) 同步写入，action 与 detail 留存在历史中。"""
        with self.store.transaction() as db:
            value = read_book(db, identifier)
            self.visible(db, value)
            check_version(value, version)
            update(db, value)
            write_book(db, value, action, detail)
            return value

    def guard_repair(self, db, job: dict) -> None:
        """用 db 核对 job 引用的父轮证据。自动返修还须持有验收开始时的接手版本，失效时抛出 TaskError。"""
        data = job["payload"]
        repair = (data.get("followup") or {}).get("repair_version")
        if repair is None:
            return
        row = db.execute("SELECT body FROM issue_reviews WHERE run_id=? ORDER BY version DESC LIMIT 1",
                         (data["parent_run_id"],)).fetchone()
        review = json.loads(row[0]) if row else {}
        if (review.get("version") != repair or review.get("decision") in {"approve", "defer"}
                or not (review.get("repair") or {}).get("eligible")):
            raise TaskError("issue_stale", "返修证据或审阅决定已变化。")
        issue = data["issue_snapshot"]["id"]
        if read_book(db, issue)["state"] != "active":
            raise TaskError("issue_inactive", "工单已暂停，不能继续返修。")
        if job.get("repair_authority") is not None:
            handoff = forge_record(db, "handoffs", issue) or {}
            # 先接手再交回仍然是新的授权代次，不能复活已经失效的作业。
            if (handoff.get("action") == "take" or handoff.get("version", "0") != job["repair_authority"]
                    or not self.preset(job["project_id"]).issue_auto_repair):
                raise TaskError("repair_revoked", "接手状态或项目许可已变化，自动返修已停止。")

    def bind(self, db, job: dict) -> None:
        """在作业入队事务 db 内绑定 job 的固定快照，拒绝跨项目、旧版续写和重复启动。"""
        data = job["payload"]
        snapshot = data.get("issue_snapshot")
        if not snapshot:
            return
        create = data.get("create")
        if create and not create.get("issue_id"):
            value = empty_book(snapshot, job["project_id"], create["base_ref"])
        else:
            value = read_book(db, snapshot["id"])
            self.visible(db, value)
            if value["project_id"] != job["project_id"] or value["state"] != "active":
                raise TaskError("issue_inactive", "工单归属已变化或已暂停，请先核对并恢复。")
            if create and (create["base_ref"] != value["base_commit"] or any(
                self._started(db, item) for item in value["runs"]
            )):
                raise TaskError("issue_started", "请从当前会话继续，不能重复创建工单工作树。")
            current = value["revisions"][-1]
            if snapshot != current:
                if snapshot["revision"] != current["revision"] + 1 or create:
                    raise TaskError("issue_stale", "工单已修订，请刷新。")
                value["revisions"].append(snapshot)
        repair = (data.get("followup") or {}).get("repair_version")
        self.guard_repair(db, job)
        value["runs"].append({"ci_signature": (job.get("ci") or {}).get("signature"), "repair": repair is not None or bool(job.get("ci")), "run_id": job["run_id"], "job": job["id"], "revision": snapshot["revision"],
                              "session": job["session_id"] or job["run_id"], "at": now()})
        write_book(db, value, "提交修复", job["run_id"])

    def _started(self, db, item: dict) -> bool:
        """判断 item 对应作业是否仍占有本轮，db 中启动前失败和排队取消允许重新提交。"""
        row = db.execute("SELECT body FROM jobs WHERE id=?", (item["job"],)).fetchone()
        return bool(row and (json.loads(row[0])["status"] not in {"failed", "cancelled"}
                             or (self.manager.runs_root / item["run_id"] / "run.json").exists()))

    def spent(self, value: dict) -> int:
        """统计 value 已接纳的工单返修和实际项目回归返修，避免两层循环各自重置。"""
        with self.store.transaction() as db:
            return self.spent_from(db, value)

    def spent_from(self, db, value: dict) -> int:
        """在已有 db 事务内合并 value 的本地与 CI 返修，排队取消不计费。"""
        total = 0
        for run in value["runs"]:
            row = db.execute("SELECT body FROM jobs WHERE id=?", (run["job"],)).fetchone()
            if row and self._started(db, run):
                job = json.loads(row[0])
                inherited = job["payload"].get("inherited_repairs", 0)
                total += int(run["repair"]) + max(0, job.get("repair_attempts", 0) - inherited)
        return total

    def context(self, identifier, review: dict | None = None) -> str:
        """生成当前工单 identifier 的短事实清单，review 是上版实测，附件只取明确选用的文字。"""
        value = self.get(identifier)
        excerpt = {"仓库": value["project_id"], "基线": value["base_commit"], "核对": protocol_summary(review) if review else None,
                   "未解决意见": [{"编号": t["id"], "条件": t["criterion_id"], "位置": [t["path"], t.get("line")],
                                "阻塞": t["blocking"], "要求": t["text"][:320],
                                "回应": t["replies"][-1]["note"][:160] if t["replies"] else ""}
                               for t in open_threads(value)[-12:]],
                   "材料": [(m["id"], m["preview"][:360]) for m in value["materials"] if m["share"]][-6:],
                   "调查": [{"编号": i["id"], "项目": i["project_id"], "版本": i["commit"], "假设": i["hypothesis"][:180],
                             "引用": [(h["path"], h["line"]) for h in i["hits"][:4]]}
                            for i in value["investigations"][-3:] if i.get("share")]}
        return json.dumps(excerpt, ensure_ascii=False, separators=(",", ":"))

    def summary(self, db, value: dict) -> dict:
        """从 db 的作业及验收事实投影 value 的列表状态，执行失败与人工关闭分别保留。"""
        current = value["revisions"][-1]
        latest = next((r for r in reversed(value["runs"]) if self._started(db, r)), None)
        # 已保存的工单有完整字段；是否先调查由用户决定，不把缺少调查记录误报为缺少信息。
        stage = "待修复"
        if latest:
            job = json.loads(db.execute("SELECT body FROM jobs WHERE id=?", (latest["job"],)).fetchone()[0])
            row = db.execute("SELECT body FROM issue_reviews WHERE run_id=? ORDER BY version DESC LIMIT 1",
                             (latest["run_id"],)).fetchone()
            state = json.loads(row[0]) if row else {}
            waiting = "待审批" if job.get("waiting_action_id") or job.get("wait_reason") == "plan_approval" else "待补充"
            stage = {"queued": "排队中", "preparing": "准备中", "running": "修复中", "needs_review": "待核对",
                     "failed": "执行失败", "cancelled": "已停止", "waiting_input": waiting}.get(
                         job["status"], "待审阅" if current["verification_mode"] == "standard" else "待验收")
            if state:
                stage = {"approve": "已批准", "defer": "暂缓", "return": "待返修"}.get(state["decision"],
                    "验证中" if state.get("checking") else "待核对" if state.get("error") else "待审阅")
            if db.execute("SELECT 1 FROM integrations WHERE json_extract(body,'$.run_id')=? "
                          "AND json_extract(body,'$.status')='applied' AND json_extract(body,'$.kind')='apply'",
                          (latest["run_id"],)).fetchone():
                stage = "已采纳"
        return {"id": value["id"], "project_id": value["project_id"], "title": current["actual"].splitlines()[0][:80],
                "stage": {"closed": "已关闭", "archived": "已归档", "deferred": "暂缓"}.get(value["state"], stage),
                "updated_at": value["updated_at"], "revision": current["revision"], "latest": latest,
                "open": len(open_threads(value)), "source": value["source"]}

    def listing(self, related=None) -> list:
        """按最近更新返回可见工单，related 可指定待匹配工单，只在同项目推荐相似项。"""
        result = []
        with self.store.transaction() as db:
            if related:
                words = sorted(self.keywords(related), key=len, reverse=True)[:64]
                if not words:
                    return []
                query = " OR ".join('"' + word + '"' for word in words)
                rows = db.execute("SELECT i.body FROM issue_search s JOIN issues i ON s.id=i.id "
                                  "WHERE issue_search MATCH ? AND s.project=? ORDER BY rank LIMIT 64",
                                  (query, related["project_id"]))
            else:
                rows = db.execute("SELECT body FROM issues ORDER BY json_extract(body,'$.updated_at') DESC")
            for row in rows:
                value = json.loads(row[0])
                try:
                    self.visible(db, value)
                except TaskError:
                    continue
                if related and (value["id"] in related["ignored"] or value["id"] in related["relations"] or value["id"] == related["id"]):
                    continue
                summary = self.summary(db, value)
                if related:
                    a, b = self.keywords(related), self.keywords(value)
                    summary["score"] = round(len(a & b) / max(1, len(a | b)), 3)
                    summary["matches"] = sorted(a & b)[:8]
                result.append(summary)
        return sorted(result, key=lambda row: -row.get("score", 0))

    @staticmethod
    def keywords(value: dict) -> set:
        """从 value 的现象、版本、日志和符号提取有界匹配词，结果仅供推荐。"""
        rev = value["revisions"][-1]
        return terms(" ".join([rev["actual"], rev["expected"], rev["affected_version"], *(c["text"] for c in rev["criteria"]),
                              *(t["text"][:200] for t in value["threads"][-5:]), *(m["preview"][:300] for m in value["materials"][-4:]),
                              *(i["query"] for i in value["investigations"][-4:])]))

    def create(self, body) -> dict:
        """创建 body 指定的独立工单，来源精确匹配返回原记录，拆分只引用调查证据。"""
        from agent_harness.web.issues import freeze_issue
        preset = self.preset(body.project_id)
        source = body.source.strip()
        if source.lower().startswith(("tapd:", "github:")):
            raise TaskError("issue_source", "外部平台来源编号由导入流程生成，请使用对应的导入入口。")
        from agent_harness.projects import ProjectError
        try:
            _, commit, _ = self.manager.projects._inspect_base(preset, body.base_ref)
        except ProjectError as error:
            raise TaskError(error.code, "无法解析指定基线。") from None
        snapshot = freeze_issue(body.draft, preset, body.description, None).model_dump(mode="json")
        value = empty_book(snapshot, preset.id, commit, source)
        with self.store.transaction() as db:
            if source:
                old = db.execute("SELECT id FROM issues WHERE project=? AND source=?", (preset.id, source)).fetchone()
                if old:
                    previous = read_book(db, old[0])
                    self.visible(db, previous)
                    return previous
            if body.parent:
                parent = read_book(db, body.parent)
                self.visible(db, parent)
                parent["relations"][value["id"]] = "child"
                value["relations"][parent["id"]] = "parent"
                if body.investigation:
                    selected = next((i for i in parent["investigations"] if i["id"] == str(body.investigation)), None)
                    if not selected or selected["project_id"] != preset.id or selected["commit"] != commit:
                        raise TaskError("source_stale", "请使用调查对应的项目和提交。")
                    value["investigations"].append(deepcopy(selected))
                write_book(db, parent, "拆分工单", value["id"])
            elif body.investigation:
                from agent_harness.forge.store import get
                item = get(db, "forge_actions", body.investigation, True)
                if item["kind"] != "research" or item["project"] != preset.id or item["result"]["commit"] != commit:
                    raise TaskError("source_stale", "调查与目标项目版本不匹配。")
                value["investigations"].append(item["result"])
            write_book(db, value, "创建工单")
        return value

    def initial(self, request, preset) -> IssueSnapshot | None:
        """核对从工单中心发起的 request 与 preset，返回冻结版本，普通新建返回 None。"""
        if not request.issue_id:
            return None
        value = self.get(request.issue_id)
        snapshot = IssueSnapshot.model_validate_json(encode(value["revisions"][-1]))
        if (value["project_id"] != preset.id or request.base_ref != value["base_commit"]
                or request.issue.model_dump() != snapshot.model_dump(include=set(type(request.issue).model_fields))):
            raise TaskError("issue_stale", "提交的工单与当前版本不符，请刷新后重试。")
        return snapshot
