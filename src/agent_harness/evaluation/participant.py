"""可选的 Agent 实验。与离线检索、检查路径分开导入，所有模型请求共享批次账本。"""

from uuid import UUID, uuid4
import asyncio
import time

from agent_harness.config import prepare_task
from agent_harness.runtime.runner import AgentStopped, run_task
from agent_harness.schemas import GuidanceStamp, RunManifest, IssueSnapshot, RunConfig
from agent_harness.guidance import digest as guidance_digest
from agent_harness.storage.runs import RunStore
from agent_harness.review.analysis import ask
from agent_harness.tools.registry import ToolExecutor

from .budget import validate_billing_config, priced_usage, USD_PICOS
from .datasets import diff, validate_files
from .diagnostics import trace
from .engine import files_at, context_profile, trial_timing_evidence, fingerprint
from .grading import check
from .library import require


class TrialExecutor(ToolExecutor):
    """工单配对专用执行器。模型声明和实际分派共用交集，宿主插件不能为评测额外开放流程工具。"""

    def _enabled_names(self) -> list[str]:
        """在已授权工具中只保留冻结配置与其只读辅助工具，返回顺序不变的名称列表。"""
        # 目录读取和本段历史回读由插件按读取权限与压缩模式决定，不单独出现在 config.tools 中。
        allowed = {*self.config.tools, "list_files", "read_context"}
        if "delegate_readonly" in self.config.tools:
            allowed.update({"read_subagent", "wait_subagents"})
        return [name for name in super()._enabled_names() if name in allowed]


def configure_agent(config, arm):
    """将 arm 投影到 config 已许可的工具、模型和上下文范围，不加载动态技能与历史。"""
    data = config.model_dump()
    allowed = {"read_file", "search_files", "write_file", "edit_file", "list_files"}
    if arm.collaboration:
        require("delegate_readonly" in config.tools, "宿主未开放只读委派。")
        allowed.update({"delegate_readonly", "read_subagent", "wait_subagents"})
    require(allowed.intersection(config.tools) & {"write_file", "edit_file"}, "需要宿主允许文件修改工具。")
    data.update(
        tools=[t for t in config.tools if t in allowed],
        skills=[],
        skill_auto=False,
        skill_roots=[],
        mcp_tools=[],
        role_models={},
        auto_repair=False,
    )
    data["hooks"]["project_enabled"] = False
    data["memory"].update(use=False, capture=False)
    data["limits"]["max_http_attempts_per_turn"] = 1
    data["context"].update(context_profile(arm.context_policy))
    if arm.model:
        data["requested_model"] = arm.model
    cfg = RunConfig.model_validate(data)
    require(cfg.requested_model and cfg.provider, "请先配置模型和服务商。")
    return cfg


def validate(config, protocol):
    """核验 protocol 各组的模型与费率，返回以组名为键的可选计价表。"""
    tariffs = {}
    effective = set()
    for arm in protocol.groups:
        cfg = configure_agent(config, arm)
        key = fingerprint({**arm.model_dump(exclude={"id"}), "model": cfg.requested_model})
        require(key not in effective, "模型解析后，两组实际配置相同。")
        effective.add(key)
        tariff = None
        if protocol.max_cost_credits or protocol.max_cost_cents:
            tariff = validate_billing_config(cfg, credits=bool(protocol.max_cost_credits))
        tariffs[arm.id] = tariff
    return tariffs


class Guard:
    """跨主运行、摘要、委派及独立审阅的请求门禁。并发回执通过运行与轮次匹配。"""

    def __init__(self, protocol, batch, save, config, *, tariffs=None):
        """恢复 protocol 的 batch 计量。save 在预留与回执后持久化；未指定 tariffs 时按 config 核算各组费率。"""
        self.p = protocol  # 不可在批内提高上限。
        self.batch = batch  # 可恢复的运行进度。
        self.save = save  # 与试次共用事务检查点。
        self.tariffs = validate(config, protocol) if tariffs is None else tariffs  # 未请求费用预算时仅核算 token 与调用。
        self.limit = (protocol.max_cost_credits or 0) * 10**6 + (protocol.max_cost_cents or 0) * (
            USD_PICOS // 100
        )
        self.records = batch["ledger"]  # 包括未知消耗与未发送凭据。

    def authorize(self, run_id, turn, purpose):
        """预留 run_id 第 turn 次 purpose 请求。缺少结算、预算耗尽或达到时间上限时拒绝发送。"""
        self.save()
        tariff = self.tariffs[self.batch["active"]["strategy"]]
        reason = self.batch.get("reason")
        prior = self.batch.get("prior", {})  # 进化任务已结算的提议和更早批次；本批次恢复时只加一次。
        if any(r["status"] == "unknown" for r in self.records):
            reason = "unknown_usage"
        elif self.batch["seconds"] + prior.get("seconds", 0) >= self.p.max_seconds:
            reason = "batch_time_limit"
        elif len(self.records) + prior.get("calls", 0) >= self.p.max_model_calls:
            reason = "batch_model_limit"
        elif prior.get("tokens", 0) + sum(r.get("tokens", 0) for r in self.records) >= self.p.max_known_tokens:
            reason = "batch_known_token_threshold"
        elif tariff and (prior.get("charge", 0) + sum(r.get("charge", r["reserve"]) for r in self.records)
                         + tariff.reserve > self.limit):
            reason = "batch_cost_limit"
        if reason:
            self.batch["reason"] = reason
            self.save()
            raise AgentStopped("limit_exceeded", reason)
        self.records.append(
            dict(
                run_id=run_id,
                turn=turn,
                purpose=purpose,
                status="reserved",
                reserve=tariff.reserve if tariff else 0,
                unit=tariff.unit if tariff else None,
                slot=self.batch["active"]["run_id"],
                arm=self.batch["active"]["strategy"],
            )
        )
        self.save()

    def pending(self, run_id, turn):
        """查找 run_id 与 turn 共同标识的预留，禁止二次结算。"""
        records = [
            r for r in self.records if r["run_id"] == run_id and r["turn"] == turn and r["status"] == "reserved"
        ]
        require(len(records) == 1, "请求预留无法核对。")
        return records[0]

    def release_not_sent(self, run_id, turn, error_code):
        """对确认没有发出的 run_id、turn 释放费用，保留错误标识 error_code。"""
        self.pending(run_id, turn).update(status="not_sent", charge=0, error=error_code)
        self.save()

    def settle(self, run_id, turn, usage, model, error_code=None):
        """将 usage 回执结算到 run_id、turn；模型或用量无法核对时保留全额预留并返回停止原因。"""
        record = self.pending(run_id, turn)
        tariff = self.tariffs[record["arm"]]
        tokens = (usage or {}).get("total_tokens")
        price = priced_usage(usage, tariff) if tariff else None
        record.update(error=error_code, model=model)
        if (
            type(tokens) is not int
            or tokens < 0
            or (
                tariff
                and (not price or (tariff.response_ids and (model or "").lower() not in tariff.response_ids))
            )
        ):
            self.batch["reason"] = "unknown_usage"
            record["status"] = "unknown"
        else:
            record.update(status="settled", tokens=tokens)
            if price:
                record.update(charge=price[1])
                if price[1] > record["reserve"]:
                    self.batch["reason"] = "evaluation_rate_mismatch"
        if error_code:
            self.batch["reason"] = self.batch["reason"] or error_code
        self.save()
        return self.batch["reason"]


async def review(lab, cfg, arm, guard, item, files, bundle, failures):
    """仅向指定的 arm 审阅者提供公开题面、修改与公开失败，不向其提供参考解或独立检查。"""
    blocks = diff(bundle["source"], files)
    if arm.review == "rules":
        problems = [*failures]
        if not blocks:
            problems.append("没有形成改动")
        if any(b["file"].endswith(".py") and "test" in b["file"].lower() for b in blocks):
            problems.append("修改了测试，请复核")
        return dict(approve=not problems, findings=problems)
    require(lab.manager and lab.client is None, "独立模型审阅需要已配置的在线宿主。")
    key = str(uuid4())
    guard.authorize(key, 1, "review")
    try:
        response = await ask(
            lab.manager,
            cfg,
            '审阅修改，返回 {"approve":true,"findings":["具体问题"]}。',
            dict(prompt=item["draft"]["prompt"], changes=blocks, failed=failures),
        )
    except (Exception, asyncio.CancelledError):
        guard.settle(key, 1, None, None, "review_interrupted")
        raise
    guard.settle(key, 1, response["usage"], response["model"])
    data = response["data"]
    require(
        type(data.get("approve")) is bool
        and isinstance(data.get("findings"), list)
        and all(isinstance(f, str) for f in data["findings"]),
        "审阅回执格式错误。",
    )
    return dict(approve=data["approve"], findings=[f[:500] for f in data["findings"][:20]])


async def solve(lab, cfg, root, workspace, item, bundle, arm, slot, guard):
    """在 workspace 执行 slot。最多依据公开失败返修一次，返回可离线补评分的源码与运行摘要。"""
    draft = item["draft"]
    attempts, stages, reviews = [], [], []
    model_ms, tool_ms, first_write = 0, 0, None
    started = time.monotonic()
    feedback = ""
    for attempt in range(1 + int(arm.repair)):
        instruction = draft["prompt"]
        if arm.workflow == "plain":
            instruction += "\n" + "\n".join(
                [bundle["expected"], bundle["constraints"], *(c["text"] for c in bundle["criteria"])]
            )
        if arm.memory:
            instruction += "\n既有项目记录\n" + draft["history"]
        if feedback:
            instruction += "\n上一轮公开核对结果\n" + feedback
        task = prepare_task(
            instruction,
            workspace,
            python_paths=bundle["settings"]["paths"],
            python_executable=bundle["settings"]["interpreter"],
        )
        if arm.workflow == "issue":
            if arm.guidance:
                task.guidance = GuidanceStamp(strategy=arm.guidance, digest=guidance_digest(arm.guidance))
            task.issue = IssueSnapshot(
                verification_mode="strict",
                id=UUID(draft["issue"] or item["id"]),
                revision=bundle["revision"],
                description=draft["prompt"],
                actual=draft["prompt"],
                expected=bundle["expected"],
                criteria=bundle["criteria"],
                constraints=bundle["constraints"],
                commands={},
                timeout_seconds=bundle["settings"]["timeout"],
                environment_digest=fingerprint(bundle["settings"]),
            )
        run = uuid4() if attempt else UUID(slot["run_id"])
        manifest = RunManifest(run_id=run, task=task, config=cfg)
        lease = lab.manager.coordinator.lease if lab.manager else None
        secret = "" if lab.client is not None else lab.manager.api_key(cfg)
        offset = round((time.monotonic() - started) * 1000)
        outcome = await run_task(
            manifest,
            lab.store.root,
            secret,
            executor=TrialExecutor(workspace, lab.store.root, cfg, python_execution=task.python_execution),
            execution_lease=lease,
            model_request_guard=guard,
            model_client=lab.client,
            transport=lab.transport,
        )
        events = RunStore.read(lab.store.root, str(run)).events
        timing = trial_timing_evidence(events)
        model_ms += timing["model_seconds"] * 1000
        tool_ms += timing["tool_seconds"] * 1000
        for event in trace(events)["events"]:
            event.update(run=str(run), attempt=attempt + 1)
            stages.append(event)
            if first_write is None and event["stage"] == "修改" and event.get("ok"):
                first_write = offset + event["ms"]
        result = outcome.result
        completed = result.execution_status == "completed" and result.cleanup_status in {
            "complete",
            "not_needed",
        }
        files = validate_files(await asyncio.to_thread(files_at, workspace))
        failures = []
        attempts.append(
            dict(run=str(run), status=result.execution_status, stop=result.stop_reason, failed=failures)
        )
        if not completed or guard.batch["reason"]:
            break
        if arm.repair or arm.review != "off":
            for name in bundle["settings"]["commands"]:
                if name == "hidden" or (arm.validation == "regression" and name != "regression"):
                    continue
                fact = await check(root, cfg, bundle, files, name)
                if fact["status"] != "passed":
                    failures.append(name + " · " + fact["status"])
        if arm.review != "off":
            decision = await review(lab, cfg, arm, guard, item, files, bundle, failures)
            reviews.append(decision)
            if not decision["approve"]:
                failures.extend(decision["findings"] or ["审阅未通过"])
        if not failures or guard.batch["reason"]:
            break
        feedback = "\n".join(failures)[:3000]
    records = [r for r in guard.records if r["slot"] == slot["run_id"] and r["status"] != "not_sent"]
    cost = sum(r["charge"] for r in records) if all("charge" in r for r in records) else None
    return dict(
        files=files,
        evidence=dict(
            slot=slot["run_id"],
            attempts=attempts,
            reviews=reviews,
            approved=not reviews or reviews[-1]["approve"],
            completed=completed and not guard.batch["reason"],
            stop=None if completed else result.stop_reason or result.execution_status,
            trace=dict(events=stages),
            guidance_applied=any(e.get("guidance_applied") for e in stages),
            model_ms=model_ms,
            tool_ms=tool_ms,
            first_write_ms=first_write,
            cost=cost,
            calls=len(records),
            tokens=sum(r.get("tokens", 0) for r in records),
        ),
    )
