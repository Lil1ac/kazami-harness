"""完全离线的协议演练。任务、得分和模型回执均为合成数据，使用真实筛选、配对、预算和报告代码。"""

import json
from tempfile import TemporaryDirectory

from agent_harness.evaluation.engine import fingerprint
from agent_harness.evaluation.evolution.evidence import record
from agent_harness.guidance import replay
from agent_harness.providers.base import ModelResponse

import prepare
from journal import Journal
from study import ORDERS, PATIENCE, ROUNDS, run_study


def fixture():
    """按正式试次规模构造互斥的虚构任务，不读取任何实际研究材料。"""
    return dict(dev=[f"demo-dev-{i}" for i in range(12)], test=[f"demo-blind-{i}" for i in range(24)])


async def proposal(messages):
    """从匿名 messages 读取 C 的代次，构造两种提议，第三次返回重复项以验证去重。"""
    facts = json.loads(messages[-1]["content"])
    text = "复查定位结果"
    if facts["generation"] > 1:
        text += "并复核边界"
    value = dict(name=text, hypothesis="核对遗漏的边界可以减少独立检查失败。",
                 strategy=dict(trigger=dict(event="start"), steps=[dict(action="hint", text=text)]))
    return ModelResponse(message=dict(role="assistant", content=json.dumps(value, ensure_ascii=False)),
                         tool_calls=[], finish_reason="stop", response_model="offline", usage=dict(total_tokens=24))


async def synthetic(*, slot, strategy, budget):
    """执行虚构 slot，依据 strategy 实际回放决定合成结果。逐请求经过 budget，不访问模型和评分服务。"""
    key, run_id = slot["case_id"], slot["run_id"]
    number = int(key.rsplit("-", 1)[1])
    steps = []
    for turn in (1, 2):
        budget.authorize(run_id, turn, "execution")
        budget.settle(run_id, turn, dict(total_tokens=16), "offline")
        steps.append(dict(event="model_request_started", seq=2 * turn - 1, run=run_id,
                          purpose="execution", remaining_tools=41 - turn))
        if turn == 1:
            steps.append(dict(event="tool_result", seq=2, run=run_id, name="search_files", ok=False))
    hits = replay(steps, strategy) if strategy else []
    text = strategy.steps[0].text if hits else ""
    # 人工定义合成通过数，只用于测试统计器，并非测量策略质量。
    cutoff = 3 + 2 * int(bool(hits)) + int("边界" in text)
    delivered, correct = number % 12 < cutoff, number % 12 <= cutoff
    trial = dict(**slot, valid=True, truth=correct, delivery=delivered, regression=True,
                 calls=2, tokens=32, cost=None, guidance_applied=bool(hits), elapsed=1.0, changed_check=False)
    evidence = None
    if key.startswith("demo-dev-"):
        reason = "" if delivered else "补丁正确但未交付" if correct else "独立检查失败"
        evidence = record(run_id, reason, steps, family=key, signals=dict(tokens=32, triggered=bool(hits)))
    return dict(trial=trial, record=evidence)


async def simulate(folder):
    """在独立 folder 生成带模拟标记的公告和三种报告，清理演练账本，绝不替换真实公告。"""
    from run import announce, limits

    plan = fixture()
    code = fingerprint(["offline", plan, ORDERS, ROUNDS, PATIENCE])
    cfg = prepare.config()
    folder.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=folder) as name:
        from pathlib import Path

        def progress(status, done, reason):
            """演练仅输出最终汇总，忽略中间状态 status、试次数 done 和原因 reason。"""

        def opened():
            """用同一隔离目录重建驱动，验证第二阶段只重放基线，不重复计量。"""
            return Journal(Path(name), plan, code, cfg, limits(1000, 100000, 600), synthetic, proposal, progress)

        await run_study(opened(), baseline_only=True)
        research = opened()
        result = await run_study(research, baseline_only=False)
        return announce(plan, code, "completed", research.done(), result=result, simulation=folder)
