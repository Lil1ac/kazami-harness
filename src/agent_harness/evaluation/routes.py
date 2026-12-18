"""工单实验室的本地 HTTP 入口。读取报告不发单，修改均使用独立的显式操作。"""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import UUID

from fastapi import Request, Response
from pydantic import Field

from agent_harness.schemas import DataModel
from agent_harness.work.tasks import TaskError
from .diagnostics import issue_history
from .examples import install as install_examples
from .grading import check
from .library import get, put, public_case, register, rows, require, content
from .protocol import CaseDraft, Protocol, Judgment, Annotation
from . import review_routes
from .evolution import routes as evolution_routes
from .study import allocate, submit, annotate
from .study_versions import StudyAction, control_study, read_study, render_study


class Selection(DataModel):
    """人工选择的一组不可变题目。"""

    cases: list[str] = Field(min_length=1, max_length=100)  # 实际预检或研究范围。
    name: str = Field(default="候选审阅", min_length=1, max_length=100)  # 正式研究名称。
    approved: bool = False  # 明确同意执行已登记的本地代码。


class Action(DataModel):
    """冻结后核准的操作。"""

    action: Literal["start", "pause", "resume", "cancel"]  # 控制请求不会更改实验变量。
    digest: str  # 预览时的协议摘要。
    confirmed: bool = False  # 是否同意使用本批次的模型及预算。


class Person(DataModel):
    """只接受研究内部的匿名编号。"""

    participant: str = Field(min_length=1, max_length=64)  # 不记录真实身份。


def brief(batch):
    """为列表生成 batch 摘要，不传送材料或运行凭据。"""
    return dict(
        id=batch["id"],
        name=batch["protocol"]["name"],
        mode=batch["protocol"]["mode"],
        status=batch["status"],
        total=len(batch["schedule"]),
        done=len(batch["trials"]),
        updated=batch["updated"],
    )


def install(app, manager):
    """在 app 上为 manager 的已登记工作区安装题库、实验、复盘与审阅接口。"""
    lab = manager.lab
    store = lab.store
    review_routes.install(app, manager)
    evolution_routes.install(app, manager)
    results = lab.plan.get("evaluation.study")

    @app.get("/api/lab/versions")
    def versions():
        """只读 A/B/C 历史协议与校准回执，不混入新研究的 H0、Hstar 和 M 成绩。"""
        from .versions import read_report

        try:
            return read_report()
        except (OSError, KeyError, ValueError, TypeError) as exc:
            raise TaskError("version_report", "版本报告缺失或与冻结协议不符。") from exc

    @app.get("/api/lab/versions/download/{fmt}")
    def version_download(fmt: Literal["md", "csv", "json", "trials"]):
        """按 fmt 导出公开数据，trials 为开发集逐试次 CSV，其余为整份报告或题目清单。"""
        from .versions import export_report

        return Response(export_report(versions(), fmt), media_type="application/octet-stream",
                        headers={"Content-Disposition": f'attachment; filename="versions.{"trials.csv" if fmt == "trials" else fmt}"'})

    @app.get("/api/lab/versions/single")
    def single_versions(response: Response):
        """仅从登记的单项实验读取公告。response 禁用缓存，避免刷新时复用过期状态。"""
        from .single_study import read_single

        response.headers["Cache-Control"] = "no-store"
        try:
            return read_single()
        except (OSError, KeyError, TypeError, ValueError, RuntimeError) as exc:
            raise TaskError("single_report", "单项对照的公告、回执或统计与冻结协议不符。") from exc

    @app.get("/api/lab/versions/single/download/{fmt}")
    def single_download(fmt: Literal["csv", "json", "md"]):
        """按 fmt 导出同一份已解封结果。运行中不生成空的成绩表，导出路径不接受本地文件名。"""
        data = single_versions(Response())
        if not data or not data["unsealed"]:
            raise TaskError("single_pending", "单项对照尚未解封。")
        return Response(render_study(data, fmt), media_type="application/octet-stream",
                        headers={"Content-Disposition": f'attachment; filename="abc-v1.{fmt}"',
                                 "Cache-Control": "no-store"})

    @app.get("/api/lab/versions/study")
    def study_versions(request: Request):
        """由 request 的真实对端决定控制权限，加载研究公开视图；没有发布副本时返回空。"""
        try:
            return read_study(manager.web_config.project_dir, request.client.host if request.client else "")
        except (OSError, KeyError, TypeError, ValueError, RuntimeError) as exc:
            raise TaskError("study_report", "实验发布记录不完整或与登记的批次不符。") from exc

    @app.get("/api/lab/versions/study/download/{fmt}")
    def study_download(request: Request, fmt: Literal["csv", "json", "md"]):
        """为 request 导出同一份受限记录，fmt 指定逐试次 CSV 或完整 JSON、Markdown。"""
        data = study_versions(request)
        if data is None:
            raise TaskError("study_missing", "当前实验尚未发布。")
        return Response(render_study(data, fmt), media_type="application/octet-stream",
                        headers={"Content-Disposition": f'attachment; filename="study-v5.{fmt}"',
                                 "Cache-Control": "no-store"})

    @app.post("/api/lab/versions/study/control")
    def study_control(request: Request, body: StudyAction):
        """针对本地 request 和当前协议的 body 操作人工标记并返回新标记状态，不启动模型或解除安全暂停。"""
        try:
            return control_study(manager.web_config.project_dir, request.client.host if request.client else "", body)
        except (OSError, KeyError, TypeError, ValueError, RuntimeError) as exc:
            raise TaskError("study_control", "实验范围或暂停状态已变化。请刷新后检查本地调度状态。") from exc

    @app.get("/api/lab")
    def index():
        """返回库目录、登记检查和实验进度；不触发预检或在线请求。"""
        projects = [
            dict(id=p.id, checks=list(p.issue_argv), regression=bool(p.test_argv))
            for p in manager.catalog.project_presets()
        ]
        with store.transaction() as db:
            return dict(
                cases=[dict(public_case(r), builtin="builtin" in r["artifacts"]) for r in rows(db, "case")],
                experiments=[brief(b) for b in rows(db, "batch")],
                projects=projects,
                studies=[
                    {k: v for k, v in results(db, r).items() if k not in {"rows", "groups"}}
                    for r in rows(db, "study")
                ],
                model=lab.config.requested_model,
            )

    @app.post("/api/lab/examples/{mode}")
    def examples(mode: Literal["search", "validation"]):
        """将 mode 指定的本地固定题集加入题库，不执行项目代码。"""
        try:
            return [public_case(r) for r in install_examples(store, mode)]
        except (OSError, ValueError, RuntimeError) as exc:
            raise TaskError("lab_samples", "无法读取内置样本或仓库历史版本。") from exc

    @app.get("/api/lab/cases/{key}")
    def draft(key: UUID):
        """返回维护者对 key 的原始标注，不公开参考实现与独立检查源码。"""
        with store.transaction() as db:
            item = get(db, "case", key)
            return dict(item["draft"], revision=item["revision"])

    @app.post("/api/lab/cases")
    def create(body: CaseDraft, previous: UUID | None = None, duplicate: bool = False):
        """核查 body 的登记来源。previous 指定编辑对象，duplicate 时生成同族副本。"""
        material = lab.plan.get("evaluation.dataset")(manager, body)
        with store.transaction() as db:
            old = get(db, "case", previous) if previous else None
            require(not old or (not old["archived"] and "builtin" not in old["artifacts"]), "归档或内置题不可编辑。")
            return public_case(register(db, body, material, previous=old, duplicate=duplicate))

    @app.post("/api/lab/cases/{key}/archive")
    def archive(key: UUID):
        """归档 key，保留已冻结实验对该版本的引用。"""
        with store.transaction() as db:
            return public_case(put(db, "case", dict(get(db, "case", key), archived=True)))

    @app.post("/api/lab/preflight")
    async def precheck(body: Selection):
        """在人工批准 body 范围后，只执行独立本地预检。"""
        require(body.approved, "请确认执行本地检查。")
        return await lab.precheck(body.cases)

    @app.post("/api/lab/experiments")
    def prepare(body: Protocol):
        """冻结 body 的实验方案，返回预算预览，用户另行决定是否排队。"""
        try:
            return lab.freeze(body)
        except ValueError as exc:
            raise TaskError("lab_configuration", "请核对模型、插件和预算配置。" + str(exc)[:200]) from exc

    @app.get("/api/lab/experiments/{key}")
    def report(key: UUID):
        """返回 key 的固定协议、试次与比较摘要。"""
        with store.transaction() as db:
            row = get(db, "batch", key)
        if row["status"] in {"queued", "running", "paused"}:
            row["summary"] = lab.plan.get("evaluation.metrics")(
                Protocol.model_validate(row["protocol"]), row["trials"]
            )
        return row

    @app.post("/api/lab/experiments/{key}")
    async def action(key: UUID, body: Action):
        """对 key 的预览执行 body 选定的唯一操作。"""
        if body.action in {"start", "resume"}:
            with store.transaction() as db:
                mode = get(db, "batch", key)["protocol"]["mode"]
            require(mode == "search" or body.confirmed, "请确认本次执行候选代码和登记检查。")
        return brief(lab.command(str(key), body.action, body.digest, body.confirmed, manager.jobs))

    @app.get("/api/lab/experiments/{key}/trials/{run}")
    def detail(key: UUID, run: UUID):
        """核对 run 确实属于 key 后返回脱离私有评分材料的试次证据。"""
        with store.transaction() as db:
            row = next((r for r in get(db, "batch", key)["trials"] if r["run_id"] == str(run)), None)
            require(row, "未找到已完成试次。")
            return dict(row, **content(db, row["detail"]))

    @app.get("/api/lab/experiments/{key}/download/{fmt}")
    def download(key: UUID, fmt: Literal["md", "json", "csv"]):
        """只导出 key 对应的格式 fmt 白名单字段。"""
        from .exports import export

        return Response(
            export(report(key), fmt),
            media_type="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="experiment-{key}.{fmt}"'},
        )

    @app.get("/api/lab/issues/{key}")
    def history(key: UUID):
        """关联 key 已有的检查、采纳与远端历史，不查询远端。"""
        return issue_history(manager, str(key))

    @app.post("/api/lab/studies")
    async def start(body: Selection):
        """将 body 内通过预检并有人工标注的候选冻结为同源的两套阅读材料。"""
        from .datasets import environment

        env = await asyncio.to_thread(environment)
        visible, families = {}, set()
        require(body.approved and len(body.cases) >= 2, "请确认至少两个独立题族的公开检查。")
        with TemporaryDirectory(prefix="reading-") as folder:
            for key in body.cases:
                item, bundle = await asyncio.to_thread(lab.load, key)
                cert = item["preflight"] or {}
                require(
                    item["family"] not in families
                    and item["mode"] == "validation"
                    and not item["archived"]
                    and item["draft"]["reviewed"]
                    and cert.get("valid")
                    and cert["environment"] == env
                    and not bundle.get("builtin"),
                    "须选用已复核、通过预检的不同真实候选。",
                )
                families.add(item["family"])
                visible[key] = {}
                for name in bundle["settings"]["commands"]:
                    if name != "hidden":
                        fact = await check(Path(folder), lab.config, bundle, bundle["candidate"], name)
                        require(fact["status"] in {"passed", "failed"}, "公开检查异常，不能开始审阅。")
                        visible[key][name] = fact["status"]
        with store.transaction() as db:
            return results(
                db, put(db, "study", dict(name=body.name, cases=body.cases, visible=visible, closed=False))
            )

    @app.post("/api/lab/studies/{key}/next")
    def next_case(key: UUID, body: Person):
        """返回 key 中分给 body 匿名编号的当前题，重载沿用原题。"""
        with store.transaction() as db:
            return allocate(db, get(db, "study", key), body.participant)

    @app.post("/api/lab/responses/{key}")
    def answer(key: UUID, body: Judgment):
        """为当前分派 key 保存 body 答复，禁止重复提交。"""
        with store.transaction() as db:
            return submit(db, key, body)

    @app.post("/api/lab/responses/{key}/annotation")
    def label(key: UUID, body: Annotation):
        """将 body 的独立复核追加到已封卷的 key。"""
        with store.transaction() as db:
            return annotate(db, key, body)

    @app.post("/api/lab/studies/{key}/close")
    def close(key: UUID):
        """终止 key 的领取与提交，开放独立复核。"""
        with store.transaction() as db:
            return results(db, put(db, "study", dict(get(db, "study", key), closed=True)))

    @app.get("/api/lab/studies/{key}")
    def results_for(key: UUID):
        """仅在 key 已封卷后提供逐题复核信息。"""
        with store.transaction() as db:
            return results(db, get(db, "study", key))
