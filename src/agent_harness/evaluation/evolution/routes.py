"""自进化入口。预览只冻结配置，开始、暂停、决定等操作需携带原摘要与版本。"""

import asyncio
from typing import Literal
from uuid import UUID

from fastapi import Query, Request, Response

from agent_harness.work.tasks import TaskError
from ..library import get, rows
from . import publication
from .evidence import available, check_source, evidence, holdout_issues, marker, profile
from .feedback import impact, issue_keys, source_proof
from .models import Command, Plan, Source
from .review.models import ReviewPlan
from .service import command, create, detail
from .state import pending_activation


def install(app, manager):
    """为 app 挂载 manager 的项目策略进化目录、预览、详情与控制接口。"""

    @app.get("/api/lab/evolutions")
    def index(response: Response):
        """禁止缓存 response，返回可见来源、任务摘要与可选研究公告，不返回原始会话或评分材料。"""
        response.headers["Cache-Control"] = "no-store"
        try:
            study = publication.read_public()
        except (OSError, ValueError, RuntimeError, OverflowError):
            # 公开副本单独分发，缺损时普通任务和来源选择仍可继续使用。
            study = None
        issues = [i for i in manager.issue_book.listing() if i.get("latest")]
        visible = {i["id"] for i in issues}
        with manager.lab.store.transaction() as db:
            excluded = holdout_issues(db)
            projects = {c["id"]: c["project"] for c in rows(db, "case")}
            batches = []
            for batch in rows(db, "batch"):
                protocol = batch["protocol"]
                if protocol["mode"] != "agent" or protocol["split"] != "dev" or batch["status"] != "completed":
                    continue
                scope = {projects.get(k) for k in protocol["cases"]}
                if len(scope) == 1 and None not in scope:
                    batches.append(dict(id=batch["id"], name=protocol["name"], project=scope.pop()))
            # 目录仅批量读取项目代次，避免扫描每一代的完整配对回执。
            epochs = {r["id"]: r["epoch"] for r in rows(db, "project_strategy")}
            items = []
            for row in rows(db, "evolution"):
                if row["plan"]["target"] != "repair":
                    continue
                selected = set(issue_keys(row["plan"]["config"]["source"]))
                if selected <= visible or row["status"] == "active":
                    project = row["plan"]["project"]
                    items.append(dict(id=row["id"], project=project, status=row["status"],
                                      pending_activation=pending_activation(row, epochs.get(project, 0)),
                                      updated=row["updated"], best=row["best"], count=len(row["rounds"])))
            return dict(issues=[dict(id=i["id"], title=i["title"], project=i["project_id"])
                                for i in issues if i["id"] not in excluded], batches=batches, items=items, study=study)

    @app.get("/api/lab/evolutions/study/download/{fmt}")
    def download(request: Request, fmt: Literal["md", "json", "csv"]):
        """只允许固定 request 路径，返回格式 fmt 的已完成公告附件，不接收查询或文件路径。"""
        path = f"/api/lab/evolutions/study/download/{fmt}".encode("ascii")
        if request.scope.get("query_string") or request.scope.get("raw_path", path) != path:
            raise TaskError("evolution_export", "研究报告地址无效。")
        try:
            data = publication.read_public()
            if not data or data["status"] != "completed":
                raise TaskError("evolution_pending", "研究尚未完成，暂不能导出。")
            content = publication.render(data, fmt)
        except (OSError, ValueError, RuntimeError, OverflowError) as exc:
            raise TaskError("evolution_export", "研究公告无法核验。") from exc
        return Response(content, media_type="application/octet-stream", headers={
            "Content-Disposition": f'attachment; filename="evolution-v1.{fmt}"',
            "Cache-Control": "no-store",
        })

    @app.get("/api/lab/evolutions/sources/{kind}/{key}")
    def scope(kind: Literal["issue", "batch"], key: UUID, related: list[UUID] = Query(default=[], max_length=7)):
        """按 kind、key 和同项目 related 工单核对失败事实，返回证据摘要、可用题号及冲突，不传题面或答案。"""
        try:
            source = Source(issue_id=key, related=related) if kind == "issue" else Source(batch_id=key, related=related)
        except ValueError:
            raise TaskError("evolution_source", "只能追加不同的同项目工单，不能与实验混用。") from None
        project, records, known = evidence(manager, source)
        with manager.lab.store.transaction() as db:
            check_source(manager, db, source.model_dump(mode="json"), for_evaluation=True)
            if source_proof(db, source.model_dump(mode="json")) != known.get("state"):
                raise TaskError("evolution_source", "读取期间复盘来源已变化，请刷新。")
            builtin = kind == "batch" and all(v["builtin"] for v in get(db, "batch", key)["bindings"].values())
            cases = [c for c in rows(db, "case") if not c["archived"] and c["project"] == project
                     and c["mode"] == "validation" and ("builtin" in c["artifacts"]) == builtin]
        dev = [c for c in cases if c["split"] == "dev"]
        test = [c for c in cases if available(c, project, known)]
        # 题库本身禁止工单、题族和材料跨分区。再按归一化公开要求排除只更换标题的情况。
        by_prompt = {}
        for case in test:
            by_prompt.setdefault(marker(case["draft"]["prompt"]), []).append(case["id"])
        return dict(project=project, failed=sum(bool(r["reason"]) for r in records), runs=len(records),
                    analysis=profile(records), proof=known.get("proof"),
                    sources=[dict(issue_id=issue, failed=sum(bool(r["reason"]) for r in records if r.get("issue_id") == issue),
                                  signals=sorted({tag for r in records if r.get("issue_id") == issue for tag in r["signals"]["tags"]}))
                             for issue in issue_keys(source.model_dump(mode="json"))],
                    dev_cases=[c["id"] for c in dev], test_cases=[c["id"] for c in test],
                    conflicts={c["id"]: by_prompt.get(marker(c["draft"]["prompt"]), []) for c in dev})

    @app.post("/api/lab/evolutions")
    def prepare(body: Plan):
        """冻结 body 选择的开发集和留出集，返回待确认的总预算和执行范围，不发出请求。"""
        try:
            return create(manager, body)
        except ValueError as exc:
            raise TaskError("evolution_plan", "无法冻结当前模型或预算设置，请检查配置。") from exc

    @app.get("/api/lab/review-evolutions")
    def review_options(response: Response):
        """为当前项目管理环境列出可选审阅材料和进化任务，response 禁止缓存。"""
        from .review.evidence import options
        response.headers["Cache-Control"] = "no-store"
        return options(manager)

    @app.post("/api/lab/review-evolutions")
    def review_prepare(body: ReviewPlan):
        """按 body 验证来源和分区并冻结审阅方案，返回预览，不发起任何模型请求。"""
        from .review.evidence import prepare as freeze
        try:
            return freeze(manager, body)
        except ValueError as exc:
            raise TaskError("review_plan", "无法冻结审阅模型或费用，请检查配置。") from exc

    @app.get("/api/lab/review-evolutions/{key}/trials/{slot}")
    def trial_evidence(key: UUID, slot: UUID, response: Response):
        """为进化任务 key 按 slot 读取一份受权限保护的评分详情，response 禁止缓存。"""
        from .review.evidence import trial_detail
        response.headers["Cache-Control"] = "no-store"
        return trial_detail(manager, key, slot)

    @app.get("/api/lab/evolutions/{key}/impact")
    def adoption(key: UUID, response: Response, offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=50)):
        """返回签发给实际工单的 key 策略和真实触发，offset 为零起偏移，limit 限制单页日志量，response 禁止缓存。"""
        response.headers["Cache-Control"] = "no-store"
        return impact(manager, key, offset, limit)

    @app.get("/api/lab/evolutions/{key}")
    def read(key: UUID):
        """读取 key 的执行进度、各代差异与独立结论，不发起模型请求。"""
        return detail(manager, key)

    @app.post("/api/lab/evolutions/{key}")
    async def action(key: UUID, body: Command):
        """按 body 对 key 执行一次控制或人工决定，队列唤醒保留在主事件循环。"""
        try:
            value = await asyncio.to_thread(command, manager, key, body)
        except ValueError as exc:
            raise TaskError("evolution_config", "配置或策略内容已改变，请重新核对。") from exc
        if body.action in {"start", "resume"}:
            manager.jobs.kick()
        return value
