"""追加式试次账本。一次只接受一个持锁驱动，恢复逐项重放，未结算调用永不重发。"""

import asyncio
import json
from pathlib import Path
import time
from uuid import NAMESPACE_URL, uuid5

from agent_harness.evaluation.campaign_budget import atomic_json
from agent_harness.evaluation.engine import fingerprint
from agent_harness.evaluation.evolution.generator import messages_for, parse, retryable
from agent_harness.evaluation.participant import Guard
from agent_harness.guidance import Strategy
from agent_harness.providers.base import ModelError
from agent_harness.runtime.runner import AgentStopped

from analysis import costs
from service_meter import ServiceGuard, tariff


class Paused(Exception):
    """在试次间收到人工暂停，已完成的请求和评分保持不变。"""


def checked(path):
    """校验并读取 path 下的账本或试次，发现损坏则停止，禁止当成未运行。"""
    obj = json.loads(path.read_bytes())
    if obj["digest"] != fingerprint(obj["value"]):
        raise ValueError("研究账本校验失败")
    return obj["value"]


def persist(path, value):
    """将 value 和内容摘要原子落盘到 path，写入失败不允许发出后续请求。"""
    atomic_json(path, dict(value=value, digest=fingerprint(value)))


def receipts(root: Path, state: dict):
    """从 root 按照 state 的签发顺序核对结算记录，逐条返回完整试次。"""
    for index, expected in enumerate(state["hashes"]):
        entry = checked(root / "entries" / f"{index:04}.json")
        if fingerprint(entry) != expected:
            raise ValueError("研究试次与冻结索引不符")
        yield entry


def billable(state, entries):
    """汇总 state 的历史开销与新 entries，首题 A 补评后以正式试次替代原预记费用，禁止重复。"""
    slots = {e["slot"]["run_id"]: e for e in entries}
    if len(slots) != len(entries):
        raise ValueError("发现重复试次，禁止继续")
    rows = list(entries)
    for charge in state.get("carry", []):
        key = charge["slot"]["run_id"]
        if key not in slots:
            rows.append(charge)
            slots[key] = charge
        elif (charge["phase"] != "test" or not slots[key].get("recovery_sha256")
              or any(slots[key].get(k) != v for k, v in charge.items())):
            raise ValueError("历史试次重复或补评账单与原件不一致")
    return rows


def disqualified_rounds(entries):
    """从按顺序签发的 entries 提取整代淘汰及实付微点。仅取本轮提议和开发，不含旧研究的预记账单。"""
    summaries = []
    number, trials, spent = 0, 0, 0
    for entry in entries:
        if entry["phase"] == "generate":
            number, trials, spent = number + 1, 0, 0
        elif entry["phase"] == "dev":
            if not number or (summaries and summaries[-1]["number"] == number):
                raise ValueError("开发执行缺少提议或在整代淘汰后继续发单")
            trials += 1
        else:
            continue
        spent += costs(entry["ledger"])["cost"] or 0
        if "disqualified" in entry:
            summaries.append(dict(number=number, arm=entry["slot"]["strategy"], trials=trials, microcredits=spent))
    return summaries


def verify_rejection(entry, phase):
    """核对 phase 下的整代淘汰证据，仅开发试次可提交该类 entry，不能与正常评分或轨迹并存。"""
    import worker

    if (phase != "dev" or entry.get("phase") != phase or entry.get("arm") != "C"
            or entry.get("disqualified") != "protected_check" or "trial" in entry
            or entry["slot"]["strategy"] not in {"baseline", "candidate"} or entry["record"] is not None):
        raise ValueError("只能对保护路径证据完整的开发试次执行整代淘汰")
    worker.verify_disqualification(entry)


def usage(root: Path, state: dict):
    """从 root 的 state 统计已知消耗与待核实预留。保留未计价空值，不公开中间得分。"""
    rows = billable(state, list(receipts(root, state)))
    current = (state["active"] or {}).get("batch", {})
    ledger = [r for row in rows for r in row["ledger"]] + current.get("ledger", [])
    unresolved = [r for r in ledger if r["status"] not in {"settled", "not_sent"}]
    settled = costs([r for r in ledger if r["status"] == "settled"])
    return dict(calls=settled["calls"], tokens=settled["tokens"], microcredits=settled["cost"],
                seconds=round(sum(row["seconds"] for row in rows) + current.get("seconds", 0), 3),
                unresolved=len(unresolved), reserved=sum(r["reserve"] for r in unresolved))


class Journal:
    """阶段预算包含已发生的用量。每个执行或提议由唯一序号、输入摘要和不可变输出绑定。"""

    def __init__(self, root: Path, plan, protocol, config, caps, execute, complete, publish):
        """在 root 载入 plan 的 protocol。config 为运行配置，caps 为两阶段独立限额。
        execute 和 complete 分别负责单次真实执行与提议，publish 仅接收进度，不接触未解封的成绩。
        """
        self.root = root  # 隔离研究目录。
        self.plan = plan  # 开发及留出题号。
        self.protocol = protocol  # 题目、代码、模型和环境的冻结指纹。
        self.config = config  # 两组使用同一运行配置。
        self.caps = caps  # 按基线和后续研究分开批准。
        self.execute = execute  # 执行一题的异步适配器。
        self.complete = complete  # 无工具提议的异步适配器。
        self.publish = publish  # 向工作台发布不含明细的进度。
        self.cursor = 0  # 当前重放位置，恢复从头验证，不从头发单。
        self.index = root / "journal.json"  # 当前索引与未决请求预留共用同一事务文件。
        self.tariff = tariff(config) if caps.max_cost_credits else None  # 仅计价研究采用按时段结算。
        self.state = checked(self.index) if self.index.exists() else dict(protocol=protocol, hashes=[], active=None)
        if self.state["protocol"] != protocol:
            raise ValueError("实验代码、题集、预算或配置已变更")
        self.entries = list(receipts(root, self.state))  # 可重放的已结算前缀，含提议与试次。
        self.first = None  # 仅中断后接续的研究含一条已付费、待补评分的首题。
        if "carry" in self.state:
            from structured_origin import APPROVAL

            origin = json.loads((root / "continuation.json").read_bytes())
            charges = self.state["carry"]
            if (origin["origin"]["approval"] != APPROVAL or origin["carry"] != fingerprint(charges)
                    or len(charges) != 3 or charges[-1]["phase"] != "test"
                    or charges[-1]["slot"]["case_id"] != plan["test"][0] or charges[-1]["arm"] != "A"):
                raise ValueError("已付费试次来源不符")
            self.first = charges[-1]
            billable(self.state, self.entries)
        self.sources = self.state.get("inherited", [])  # 按顺序保留基线和已封存开发代的签发协议。
        if (not isinstance(self.sources, list) or len(self.sources) > len(self.entries)
                or any(not isinstance(code, str) or len(code) != 64 for code in self.sources)):
            raise ValueError("导入的历史试次不完整，禁止重发")
        active = self.state["active"]
        # 首次预留之前可能缺失镜像或磁盘空间。只有空账本可以尝试重建完全相同的槽位。
        # 执行适配器还将独立检查运行目录和已有结果，任何已发送或未知用量一律阻断。
        if (active and active["batch"]["ledger"]) or self.path(len(self.entries)).exists():
            raise ValueError("存在中断的试次或未核实的用量，禁止重发")

    def path(self, index):
        """返回从零开始的 index 对应的私有试次文件名。"""
        return self.root / "entries" / f"{index:04}.json"

    def done(self):
        """返回已完成并入账的执行数，提议不计作任务执行。"""
        return sum(e["phase"] != "generate" for e in self.entries)

    async def propose(self, arm, number, facts):
        """对 arm 第 number 代只发送匿名 facts，返回已校验提议及逐次脱敏诊断，格式错误照常计量。"""
        entry = await self.perform("generate", arm, number, "", "generator", facts)
        return entry["proposal"], entry["diagnostics"]

    async def trial(self, phase, arm, number, key, name, policy):
        """按 phase、arm、第 number 代和 key 固定试次，name 为组别，policy 为空时运行基线。"""
        split = "test" if phase == "test" else "dev"
        if key not in self.plan[split] or (phase == "test" and not (self.root / "winners.json").is_file()):
            raise ValueError("阶段或题目与冻结分区不符")
        if phase == "test":
            from study import signature

            frozen = json.loads((self.root / "winners.json").read_bytes())
            if (frozen["protocol"] != self.protocol or not frozen["signatures"]["C"]
                    or frozen["signatures"].get(arm) != signature(policy) or number != 0):
                raise ValueError("缺少已定版的差异化策略，禁止留出执行")
        return await self.perform(phase, arm, number, key, name, policy)

    async def generate(self, facts, guard, batch, run_id, seconds):
        """按匿名 facts 生成提议。guard 管理 batch 的每次预留，run_id 绑定回执，seconds 是此前累计秒数。"""
        diagnostics = []  # 仅保存固定错误码和许可字段，原始生成内容不落盘。
        for turn in (1, 2):
            messages = messages_for(self.config, facts, diagnostics[-1] if diagnostics else None)
            guard.authorize(run_id, turn, "evolution")
            try:
                remaining = self.caps.max_seconds - seconds - batch["seconds"]
                async with asyncio.timeout(min(self.config.limits.model_turn_timeout_seconds, remaining)):
                    response = await self.complete(messages)
            except (Exception, asyncio.CancelledError) as exc:
                guard.settle(run_id, turn, exc.usage if isinstance(exc, ModelError) else None,
                             exc.response_model if isinstance(exc, ModelError) else None, "generation_interrupted")
                raise
            if guard.settle(run_id, turn, response.usage, response.response_model):
                raise AgentStopped("limit_exceeded", batch["reason"])
            proposal, detail = parse(response)
            diagnostics.append(detail)
            batch["diagnostics"] = diagnostics
            guard.save()
            if proposal is not None or turn == 2 or not retryable(detail) or (self.root / "pause").exists():
                break
        return dict(proposal=proposal, diagnostics=diagnostics)

    def append(self, entry):
        """先封存 entry 再提交索引，最后发布已完成数。未正式提交的试次禁止自动重发。"""
        persist(self.path(self.cursor), entry)
        self.state["active"] = None
        self.state["hashes"].append(fingerprint(entry))
        persist(self.index, self.state)
        self.entries.append(entry)
        self.cursor += 1
        self.publish("running", self.done(), None)
        return entry

    async def perform(self, phase, arm, number, key, name, value):
        """核对 phase、arm、number、key、name 和输入 value；只有完全未执行的新槽位才允许发单。"""
        # 提议和父子策略配对仅属于 C，冻结之后两组都只能进入自己的测试槽位。
        if not ((phase == "baseline" and arm == name == "A" and number == 0 and value is None)
                or (phase == "generate" and arm == "C" and name == "generator")
                or (phase == "dev" and arm == "C" and name in {"baseline", "candidate"})
                or (phase == "test" and arm == name and arm in {"A", "C"} and (arm != "A" or value is None))):
            raise ValueError("试次阶段和实验组不符")
        # 经核验接续的前缀保留原始签发身份和运行号，只在重放时读取；新试次一律按当前协议签发。
        source = self.sources[self.cursor] if self.cursor < len(self.sources) else self.protocol
        identity = fingerprint([source, phase, arm, number, key, name, value])
        run_id = str(uuid5(NAMESPACE_URL, identity))
        slot = dict(case_id=key, run_id=run_id, strategy=name, repeat=0)
        recovery = self.first if phase == "test" and arm == "A" and key == self.plan["test"][0] else None
        if recovery:
            identity, slot = recovery["identity"], recovery["slot"]
        if self.cursor < len(self.entries):
            entry = self.entries[self.cursor]
            if entry["identity"] != identity or entry["slot"] != slot:
                raise ValueError("历史试次与重建的输入不符")
            if "disqualified" in entry:
                verify_rejection(entry, phase)
            self.cursor += 1
            return entry
        if (self.root / "pause").exists():
            raise Paused
        active = self.state["active"]
        if (active and (active["identity"] != identity or active["batch"]["active"] != slot
                        or active["batch"]["ledger"])) or self.path(self.cursor).exists():
            raise ValueError("上一试次仍待核对")
        if recovery:
            # 原请求不受剩余预算影响，也绝不退回普通执行路径。只在定版后读取首题的封存补丁。
            import recover_trial

            if active:
                raise ValueError("首题补评不能含待核对的新请求")
            data = await recover_trial.recover(self.protocol)
            entry = dict(data, **recovery)
            recover_trial.verify(entry)
            return self.append(entry)
        # 两次旧提议和首题 A 从导入起即占用额度，首题恢复后不重复记账。
        rows = billable(self.state, self.entries)
        prior = costs([r for e in rows for r in e["ledger"]])
        seconds = sum(e["seconds"] for e in rows)
        if (prior["calls"] >= self.caps.max_model_calls or prior["tokens"] >= self.caps.max_known_tokens
                or seconds >= self.caps.max_seconds or (self.tariff and
                (prior["cost"] or 0) + self.tariff.reserve > self.caps.max_cost_credits * 10**6)):
            raise ValueError("累计研究预算已用完，禁止发单")
        batch = dict(active=slot, ledger=[], seconds=0, reason=None,
                     prior=dict(calls=prior["calls"], tokens=prior["tokens"], seconds=seconds,
                                charge=prior["cost"] or 0))
        started = time.monotonic() - (active["batch"]["seconds"] if active else 0)

        def save():
            """同步写入预留与用量，进程中断时保留 active 区分尚未开始的下一次。"""
            batch["seconds"] = time.monotonic() - started
            self.state["active"] = dict(identity=identity, phase=phase, batch=batch)
            persist(self.index, self.state)

        guard_type = ServiceGuard if self.tariff else Guard
        guard = guard_type(self.caps, batch, save, self.config, tariffs={name: self.tariff})
        if phase == "generate":
            data = await self.generate(value, guard, batch, run_id, seconds)
        else:
            strategy = Strategy.model_validate(value) if value is not None else None
            save()
            data = await self.execute(slot=slot, strategy=strategy, budget=guard)
            if phase == "test" and data.get("record") is not None:
                raise ValueError("留出试次不得提取生成证据")
            if "disqualified" not in data and (not data["trial"]["valid"] or data["trial"].get("changed_check")):
                raise ValueError("独立评分无效或检查被修改，不能据此择优")
        if batch["reason"]:
            raise AgentStopped("limit_exceeded", batch["reason"])
        settled = costs(guard.records)
        if not settled["calls"] or any(not r.get("model") for r in guard.records if r["status"] == "settled"):
            raise ValueError("缺少可核验的模型回执")
        if phase != "generate" and "disqualified" not in data:
            trial = data["trial"]
            if (any(trial[k] != slot[k] for k in slot)
                    or any(trial[k] != settled[k] for k in ("calls", "tokens", "cost"))
                    or (phase != "test" and (not data.get("record") or data["record"]["run"] != run_id))):
                raise ValueError("评分、请求或轨迹身份不符")
        entry = dict(data, identity=identity, phase=phase, arm=arm, slot=slot,
                     ledger=guard.records, seconds=time.monotonic() - started)
        if "disqualified" in entry:
            verify_rejection(entry, phase)
        return self.append(entry)
