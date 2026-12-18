"""A 保持固定基线，C 根据开发题的失败簇迭代，定版后再逐题比较完整交付。"""

from copy import deepcopy

from agent_harness.evaluation.campaign_budget import atomic_json
from agent_harness.evaluation.engine import fingerprint
from agent_harness.evaluation.evolution.evidence import profile
from agent_harness.evaluation.evolution.generator import inputs
from agent_harness.evaluation.evolution.runner import advance, rank_development, screen
from agent_harness.evaluation.evolution.state import winner
from agent_harness.guidance import Strategy, digest

from analysis import paired, summarize
from journal import billable

ROUNDS = 3  # 只有 C 生成候选，最多三代。
PATIENCE = 2  # 只有真实触发且未提升才计入连续次数。
ORDERS = (("A", "C"), ("C", "A"))  # 按冻结题序交替先手，24 题时各先执行 12 次。


def evolution_state():
    """返回 C 的进化状态，首代使用与 A 相同的无附加策略基线。"""
    return dict(plan=dict(config=dict(rounds=ROUNDS, patience=PATIENCE), baseline=None),
                stage="generate", rounds=[], best=0, stale=0, stop=None)


def signature(value):
    """对完整策略 value 使用产品版本指纹，None 代表原始基线。"""
    return digest(Strategy.model_validate(value)) if value else None


def history(entries):
    """只取 entries 内的有效开发事实，复制后可安全标记退化，禁止读取留出记录。"""
    if any(e["phase"] not in {"baseline", "dev"} for e in entries):
        raise ValueError("留出试次不得回流开发")
    if any("disqualified" in e for e in entries):
        raise ValueError("被淘汰试次不得进入开发轨迹")
    return [deepcopy(e["record"]) for e in entries]


async def develop(journal, state, initial, recent):
    """用 journal 调度 C 的一代开发，合并基线 initial 与上一代 recent，推进 state 并返回最新候选轨迹。"""
    number = len(state["rounds"]) + 1
    records = initial + recent
    analysis = profile(records)
    facts = inputs(state, records, analysis)
    if number >= 2:
        # 首代按原始输入逐字重放。后续提议只能看到固定的规则和受控原因，不提供路径、题号或违规补丁。
        facts["development_rules"] = dict(
            protected="不得修改或覆盖已有测试文件。", reproduction="复现问题只能新建独立文件。",
            consequence="父策略或候选任一方触碰受保护测试，本代都不能入选。")
    proposal, diagnostics = await journal.propose("C", number, facts)
    state["draft"] = dict(proposal=proposal, diagnostics=diagnostics, analysis=analysis, input_digest=fingerprint(facts))
    screen(state, records)
    # 首次提议即小规模验收。先封存校验、去重及真实轨迹回放结论，只有通过筛选方能发起配对。
    row = state["rounds"][-1]
    seal(journal.root, f"screen-{number}", dict(protocol=journal.protocol, diagnostics=diagnostics,
                                               digest=row["digest"], replay=row["replay"], reason=row["reason"],
                                               admitted=state["stage"] == "dev"))
    if state["stage"] != "dev":
        return recent

    # 只按开发题序和代次轮换先手，禁止根据得分挑选下一道题或更改预算。
    variants = dict(baseline=winner(state), candidate=proposal["strategy"])
    entries = []
    for index, key in enumerate(journal.plan["dev"]):
        for name in (list(variants) if (index + number) % 2 else list(reversed(variants))):
            item = await journal.trial("dev", "C", number, key, name, variants[name])
            entries.append(item)
            if item.get("disqualified") == "protected_check":
                # 不把部分表现输入下一代，亦不能把一方的违规算成另一方的改进。保留此前完整一代的轨迹。
                side = "父策略" if name == "baseline" else "候选策略"
                reason = f"{side}的开发试次修改了受保护的测试文件，整代淘汰。复现问题只能新建独立文件。"
                row.update(status="discarded", reason=reason, disqualified="protected_check")
                advance(state, None)
                seal(journal.root, f"development-{number}", dict(
                    protocol=journal.protocol, best=state["best"], stale=state["stale"],
                    disqualified="protected_check", arm=name, trials=len(entries), identity=item["identity"]))
                return recent
        # 逐题检查模型与回执，首次发现不可比立即停止，避免继续消耗本代剩余额度。
        paired(entries[-2:], "baseline", "candidate")
    result = paired(entries, "baseline", "candidate")
    if len(result["pairs"]) != len(journal.plan["dev"]):
        raise ValueError("开发配对未覆盖完整题单，不能择优")
    current = history([e for e in entries if e["slot"]["strategy"] == "candidate"])
    rank_development(state, result, current)
    seal(journal.root, f"development-{number}", dict(protocol=journal.protocol, best=state["best"],
                                                    stale=state["stale"], feedback=row["feedback"]))
    return current


def seal(folder, name, data):
    """在 folder 首次保存名为 name 的冻结决定，恢复时逐项核验 data，不能重选候选。"""
    import json

    path = folder / (name + ".json")
    if path.exists():
        if json.loads(path.read_bytes()) != data:
            raise ValueError("已冻结的研究结论与当前重放不一致")
    else:
        atomic_json(path, data)


async def run_study(journal, *, baseline_only):
    """通过 journal 从已结算前缀推进。baseline_only 为真只采集共享证据。基线阶段或无有效策略返回 None。"""
    plan = journal.plan
    initial = history([await journal.trial("baseline", "A", 0, key, "A", None) for key in plan["dev"]])
    # 没有跨题失败簇时不生成策略，保留已经取得的基线证据。
    initial_profile = profile(initial)
    seal(journal.root, "baseline", dict(protocol=journal.protocol, analysis=initial_profile,
                                       evidence=fingerprint(initial)))
    if baseline_only:
        return None
    if not initial_profile["target"]:
        raise ValueError("基线未形成独立题族的共性失败簇，停止生成候选")
    state, recent = evolution_state(), []
    for _ in range(ROUNDS):
        recent = await develop(journal, state, initial, recent)
        if state["stop"]:
            break
    # 部分完成的代次只保留成本和违规事实，不取部分得分。定版必须有完整开发配对支撑。
    if state["best"]:
        selected = state["rounds"][state["best"] - 1]
        if selected["status"] != "kept" or selected.get("disqualified") or not selected.get("feedback"):
            raise ValueError("不完整或已淘汰的代次不能进入留出")
    # 保留无有效策略的决定，重放时不得重选，也不得消耗留出调用。
    policies = dict(A=None, C=winner(state))
    signatures = {key: signature(value) for key, value in policies.items()}
    seal(journal.root, "winners", dict(protocol=journal.protocol, branches={"C": state}, signatures=signatures))
    if not signatures["C"]:
        if len(journal.entries) != journal.cursor:
            raise ValueError("未选出策略，不得包含额外请求")
        return None
    for index, key in enumerate(plan["test"]):
        group = [await journal.trial("test", arm, 0, key, arm, policies[arm])
                 for arm in ORDERS[index % len(ORDERS)]]
        # 执行顺序交错，比较方向始终为 C 相对于 A。
        paired(group, "A", "C")
    if len(journal.entries) != journal.cursor:
        raise ValueError("存在不属于冻结计划的多余请求")
    return summarize(billable(journal.state, journal.entries), plan["test"], signatures, initial, recent or initial)
