"""复用任务数据库的回放服务。CLI 和作业队列都只调用这一套批次状态机。"""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

from agent_harness.composition import resolve
from agent_harness.work.tasks import TaskError, now
from .datasets import environment, policy
from .engine import trial_schedule, fingerprint
from .executors import composition
from .grading import preflight
from .library import content, get, initialize, put, require, save_content, unpack
from .protocol import CaseDraft, Protocol

DETAILS = {
    "blocks",
    "trace",
    "checks",
    "hits",
    "targets",
    "conditions",
    "deviations",
    "reviews",
    "attempts",
}  # 单次展开读取。


def schedule(protocol):
    """按 protocol 的固定种子平衡组间先后。四组使用循环排列，避免首组总是先运行。"""
    if len(protocol.groups) < 4:
        return trial_schedule(protocol.cases, protocol, True)
    import random

    rng = random.Random(protocol.seed)
    positions = [(c, i) for i in range(protocol.repeats) for c in protocol.cases]
    rng.shuffle(positions)
    order = protocol.group_ids
    rng.shuffle(order)
    return [
        dict(case_id=case, repeat=number, strategy=order[(index + j) % len(order)], run_id=str(uuid4()))
        for index, (case, number) in enumerate(positions)
        for j in range(len(order))
    ]


class Lab:
    """承载一次宿主会话，数据库中的冻结协议和试次才是续跑依据。"""

    def __init__(self, store, config, plan=None, manager=None):
        """绑定 store、配置上限 config 和可选的插件 plan、网页 manager；初始化缺失的表。"""
        self.store = store  # 宿主保护区。
        self.config = config  # 启动时授权。
        self.plan = plan or resolve(config, "evaluation")  # 当前宿主的实验服务。
        self.manager = manager  # 本地示例和 CLI 可为空。
        self.client = manager._model_client if manager else None  # 提议和执行共用宿主注入的离线模型，正常运行按配置创建。
        self.transport = manager._transport if manager else None  # 可选的 HTTP 测试传输，覆盖同一实验的全部模型请求。
        initialize(store)

    def load(self, key):
        """按 key 读取受保护材料并重新核对项目授权，返回题目和内容。"""
        with self.store.transaction() as db:
            item = get(db, "case", key)
            bundle = unpack(db, item)
        permit = self.config.permission_policy
        require(permit.read == "allow" and "." in permit.read_roots, "需要项目读取权限。")
        if item["mode"] == "validation":
            require(permit.verification != "deny", "项目检查已停用。")
        if not bundle.get("builtin"):
            require(self.manager, "项目题目需要原登记宿主。")
            require(
                fingerprint(policy(self.manager, CaseDraft.model_validate(item["draft"])))
                == fingerprint(bundle["settings"]),
                "检查环境变化，请重新制题。",
            )
        return item, bundle

    async def precheck(self, keys):
        """逐个预检 keys，返回每题独立证书或错误；单题不可用时仍处理剩余题目。"""
        env = await asyncio.to_thread(environment)
        result = {}
        with TemporaryDirectory(prefix="preflight-") as folder:
            for key in keys:
                try:
                    item, bundle = await asyncio.to_thread(self.load, key)
                    require(not item["archived"], "题目已归档。")
                    result[key] = await preflight(Path(folder), self.config, item, bundle, env)
                except (TaskError, OSError, ValueError, RuntimeError) as exc:
                    result[key] = dict(
                        valid=False,
                        reasons=[str(exc) if isinstance(exc, TaskError) else type(exc).__name__],
                        facts={},
                        environment=env,
                        certificate=None,
                    )
                with self.store.transaction() as db:
                    put(db, "case", dict(get(db, "case", key), preflight=result[key]))
        return result

    def bindings(self, cases, split, mode, env, *, memory=False):
        """核对 cases 在环境 env 下的分区 split、模式 mode 和预检证书，返回题目快照。memory 为真时要求冻结历史。"""
        bindings, families = {}, set()
        for key in cases:
            item, bundle = self.load(key)
            cert = item["preflight"] or {}
            require(item["split"] == split and not item["archived"], "已归档或分区不一致。")
            require((item["mode"] == "search") == (mode == "search"), "题目与实验类型不匹配。")
            require(
                cert.get("valid")
                and cert["environment"] == env
                and cert["certificate"] == fingerprint([item["revision"], env, cert["facts"]]),
                "请先通过当前版本预检。",
            )
            require(item["family"] not in families, "同一批次每个题族只可选择一个版本。")
            families.add(item["family"])
            require(not memory or item["draft"]["history"].strip(), "该题没有冻结历史。")
            bindings[key] = dict(
                revision=item["revision"],
                certificate=cert["certificate"],
                family=item["family"],
                base=bundle["base"],
                title=item["title"],
                builtin=bool(bundle.get("builtin")),
            )
        return bindings

    def build(self, protocol):
        """按 protocol 校验组装与独立题，返回尚未入库的批次，供普通实验和进化任务使用。"""
        env = environment()
        bindings = self.bindings(protocol.cases, protocol.split, protocol.mode, env,
                                 memory=any(g.memory for g in protocol.groups))
        plans = {a.id: composition(self.config, a, protocol.mode) for a in protocol.groups}
        if protocol.mode == "agent":
            from .participant import validate

            validate(self.config, protocol)
        frozen = dict(
            protocol=protocol.model_dump(mode="json"),
            environment=env,
            bindings=bindings,
            plans=plans,
            services=self.plan.snapshot()["services"],
            schedule=schedule(protocol),
        )
        return dict(
            **frozen, digest=fingerprint(frozen), evolution_id=None, status="ready", trials=[], seconds=0,
            created=now(), control=None, active=None, saved=None, reason=None, job=None, ledger=[],
            summary=self.plan.get("evaluation.metrics")(protocol, []),
        )

    def freeze(self, protocol):
        """冻结普通实验 protocol，不允许从开放实验接口提交模型生成的策略，返回待确认的批次。"""
        require(not any(g.guidance for g in protocol.groups), "策略配对须从自进化任务启动。")
        batch = self.build(protocol)
        with self.store.transaction() as db:
            return put(db, "batch", batch)

    def command(self, key, action, digest, confirmed=False, queue=None):
        """对 key 的 digest 执行 action，在线须 confirmed；存在 queue 时同一事务内登记作业。"""
        with self.store.transaction() as db:
            batch = get(db, "batch", key)
            require(not batch["evolution_id"], "请在对应自进化任务控制全部试次。")
            require(batch["digest"] == digest, "协议指纹不一致。")
            state = batch["status"]
            if action in {"pause", "cancel"}:
                require(
                    state in {"ready", "running", "queued", "paused", "blocked"}
                    and (action == "cancel" or state in {"running", "queued"}),
                    "当前无法执行此操作。",
                )
                if state in {"running", "queued"}:
                    require(batch["control"] != "cancel", "已请求取消。")
                    batch["control"] = action
                else:
                    batch.update(status="cancelled", control=None)
            else:
                require(
                    action in {"start", "resume"} and state == ("ready" if action == "start" else "paused"),
                    "批次状态已变化，请刷新。",
                )
                require(batch["protocol"]["mode"] != "agent" or confirmed, "需要明确确认模型调用。")
                require(
                    not any(r["status"] in {"reserved", "unknown"} for r in batch["ledger"]),
                    "存在未结算模型请求，不能重新发单。",
                )
                batch.update(status="queued", control=None, reason=None, job=str(uuid4()))
                if queue:
                    self.enqueue(db, queue, batch, action, batch["protocol"]["name"])
            result = put(db, "batch", batch)
        if queue:
            queue.kick()
        return result

    def enqueue(self, db, queue, record, action, title, *, evolution=False):
        """在事务 db 将 record 对应的 action 交给 queue，title 为作业名，evolution 为真时由进化任务管理子批次。"""
        job = dict(id=record["job"], kind="evaluation", lab_id=record["id"], operation=action,
                   project_id="evaluation", project_label="评测", title=title, source_path=str(self.store.root),
                   session_id=None, run_id=None, status="queued", validation_status="unverified",
                   execution_status=None, created_at=now(), error=None)
        if evolution:
            job["evolution_id"] = record["id"]
            job["evolution_target"] = record["plan"]["target"]  # 队列可直接跳转到对应策略的详情页。
        job["resources"] = queue.scope(job)
        queue.save(job, db)

    async def run_job(self, job):
        """执行队列 job，将已暂停和已终止的批次状态同步回该作业。"""
        queue = self.manager.jobs
        job.update(status="running", started_at=now())
        queue.save(job)
        if job.get("evolution_id"):
            from .evolution.runner import run
            result = await run(self, job["evolution_id"], job["id"])
        else:
            result = await self.run(job["lab_id"], job["id"])
        failed = result["status"] == "blocked"
        job.update(
            status="failed" if failed else "completed",
            finished_at=now(),
            error=result["reason"] if failed else None,
            execution_status=result["status"],
        )
        queue.save(job)

    def reconcile(self, db, job):
        """用队列的终止 job 修复 db 中未关闭的批次，未知费用或未保存的在线产物不可重发。"""
        if job.get("evolution_id"):
            from .evolution.service import reconcile
            reconcile(db, job)
            return
        batch = get(db, "batch", job["lab_id"], False)
        if not batch or job["id"] != batch["job"] or batch["status"] not in {"running", "queued"}:
            return
        dangerous = batch["active"] and batch["protocol"]["mode"] == "agent" and not batch["saved"]
        unknown = any(r["status"] in {"reserved", "unknown"} for r in batch["ledger"])
        state = "blocked" if dangerous or unknown else "paused"
        if batch["control"] == "cancel" or job["status"] == "cancelled":
            state = "cancelled"
        put(db, "batch", dict(batch, status=state, reason="队列中断，保留原试次与账本。", control=None))

    async def run(self, key, job_id):
        """只消费与 key 绑定的 job_id。逐试次落盘，崩溃后按固定编号跳过所有已结算记录。"""
        with self.store.transaction() as db:
            batch = get(db, "batch", key)
            require(batch["job"] == job_id and batch["status"] == "queued", "批次已有消费者。")
            batch = put(db, "batch", dict(batch, status="running"))
        protocol = Protocol.model_validate(batch["protocol"])
        start, previous = time.monotonic(), batch["seconds"]
        # 自进化的每轮试次共用总时间，暂停期间不计时。
        available_seconds = protocol.max_seconds - batch.get("prior", {}).get("seconds", 0)

        def save():
            """合并外部暂停或取消请求，保留单一作业的结算进度。"""
            batch["seconds"] = previous + time.monotonic() - start
            batch["updated"] = now()
            with self.store.transaction() as db:
                current = get(db, "batch", key)
                require(current["job"] == job_id and current["status"] == "running", "批次执行权已变化。")
                batch["control"] = current["control"]
                put(db, "batch", batch)

        def checkpoint(value):
            """先按内容保存 value，再记录本试次待补评分的凭据。"""
            with self.store.transaction() as db:
                current = get(db, "batch", key)
                require(current["job"] == job_id and current["status"] == "running", "作业已失去执行权。")
                batch["control"] = current["control"]
                batch["saved"] = save_content(db, value)
                batch["seconds"] = previous + time.monotonic() - start
                put(db, "batch", batch)

        fixed = {k: batch[k] for k in ("protocol", "environment", "bindings", "plans", "services", "schedule")}
        require(
            batch["digest"] == fingerprint(fixed)
            and batch["environment"] == await asyncio.to_thread(environment),
            "评测环境或协议变化，不能续跑。",
        )
        arms = {g.id: g for g in protocol.groups}
        require(
            batch["plans"] == {k: composition(self.config, v, protocol.mode) for k, v in arms.items()},
            "模型或插件配置变化，不能续跑。",
        )
        guard = None
        if protocol.mode == "agent":
            from .participant import Guard

            guard = Guard(protocol, batch, save, self.config)
        finished = {r["run_id"] for r in batch["trials"]}
        with TemporaryDirectory(prefix="experiment-") as folder:
            for slot in batch["schedule"]:
                if slot["run_id"] in finished:
                    continue
                save()
                if batch["control"] or batch["seconds"] >= available_seconds or batch["reason"]:
                    break
                item, bundle = await asyncio.to_thread(self.load, slot["case_id"])
                require(item["revision"] == batch["bindings"][item["id"]]["revision"], "题目版本不符。")
                batch["active"] = slot
                saved = None
                if batch["saved"]:
                    with self.store.transaction() as db:
                        saved = content(db, batch["saved"])
                    require(saved["evidence"]["slot"] == slot["run_id"], "补评分产物不属于本次试验。")
                save()
                began = time.monotonic()
                try:
                    row = await self.plan.get("evaluation.executor")(
                        self,
                        Path(folder),
                        item,
                        bundle,
                        arms[slot["strategy"]],
                        protocol.mode,
                        slot,
                        guard,
                        saved,
                        checkpoint,
                    )
                except (ValueError, RuntimeError, OSError, TaskError) as exc:
                    row = dict(
                        slot,
                        valid=False,
                        error=type(exc).__name__,
                        title=item["title"],
                        cost=0 if not guard else None,
                    )
                    if guard:
                        batch["reason"] = "在线执行异常，已停止发单。"
                        if batch["saved"] and not any(
                            r["status"] in {"reserved", "unknown"} for r in batch["ledger"]
                        ):
                            batch.update(status="paused", reason="产物已保存，续跑只补评分。")
                            save()
                            return batch
                row["ms"] = round((time.monotonic() - began) * 1000, 2)
                row["deviations"] = self.plan.get("evaluation.diagnostics")(row)
                row["failure"] = row["deviations"][0]["reason"] if row["deviations"] else None
                with self.store.transaction() as db:
                    row["detail"] = save_content(db, {k: row.pop(k) for k in DETAILS if k in row})
                batch["trials"].append(row)
                batch.update(active=None, saved=None)
                save()
                if batch["reason"]:
                    break
        batch["summary"] = await asyncio.to_thread(
            self.plan.get("evaluation.metrics"), protocol, batch["trials"]
        )
        save()
        if batch["control"] == "cancel":
            batch.update(status="cancelled", reason="用户取消")
        elif batch["reason"]:
            batch.update(status="blocked")
        elif len(batch["trials"]) == len(batch["schedule"]):
            batch.update(status="completed")
        elif batch["seconds"] >= available_seconds:
            batch.update(status="blocked", reason="达到批次时间上限")
        else:
            batch.update(status="paused")
        save()
        return batch
