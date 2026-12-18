"""评测与实际工单共用的审阅策略。模型只选择检查步骤，输出协议和判断权限由宿主固定。"""

from hashlib import sha256
from typing import Literal

from pydantic import Field, model_validator

from agent_harness.schemas import DataModel

Dimension = Literal["requirement_coverage", "boundary_conditions", "regression", "hardcoding",
                    "exceptions", "state_consistency"]  # 顺序就是执行优先级。
Reasoning = Literal["trace_execution", "construct_counterexample", "compare_behavior", "verify_root_cause"]
STEPS = {
    "requirement_coverage": "逐项对照工单要求和实际覆盖路径",
    "boundary_conditions": "检查边界输入和空值",
    "regression": "检查原有行为及调用方回归",
    "hardcoding": "检查针对特定样例的硬编码",
    "exceptions": "检查异常分支与资源清理",
    "state_consistency": "检查状态转换、幂等和并发一致性",
    "trace_execution": "沿调用路径推演关键分支",
    "construct_counterexample": "构造能触发缺陷的最小反例",
    "compare_behavior": "对比相同输入修改前后的可观察行为",
    "verify_root_cause": "核对所指代码是否直接导致后果",
}  # 固定词表防止模型通过键名注入原题。
GUIDES = (
    "空输入", "重复请求", "并发写入", "失败重试", "异常退出", "提前返回", "边界切换", "状态恢复",
    "取消操作", "资源释放", "权限变化", "顺序变化", "部分成功", "旧调用方", "正常路径", "缺省参数",
)  # 允许拼接成通用自然语言经验，不接受任意命令、路径或特定样本结论。


class ReviewStrategy(DataModel):
    """独立 Reviewer 的检查顺序、推理动作与证据约束，不携带模型配置或评分参数。"""

    dimensions: list[Dimension] = Field(min_length=1, max_length=6)  # 按优先级选择一至六个检查维度。
    reasoning: list[Reasoning] = Field(max_length=4)  # 可为空，保留基础提示的直接审阅方式。
    evidence: list[Literal["trigger", "cause", "impact"]] = Field(max_length=3)  # 需要在意见正文解释的依据。
    deduplicate: bool  # 同一根因是否合并为单条意见。
    suppress_speculation: bool  # 无明确复现路径时是否抑制推测。
    guidance: str = Field(max_length=60)  # 可为空，否则只接受两个已知场景组成的核对建议。

    @model_validator(mode="after")
    def validate_actions(self):
        """拒绝重复动作及词表之外的指导语，规范化无序证据后返回策略。"""
        for values in (self.dimensions, self.reasoning, self.evidence):
            if len(set(values)) != len(values):
                raise ValueError("审阅步骤不能重复")
        if self.guidance and not any(self.guidance == f"在{a}时复查{b}。" for a in GUIDES for b in GUIDES if a != b):
            raise ValueError("请使用允许的场景组合")
        self.evidence.sort()
        return self


BASELINE = ReviewStrategy(dimensions=["boundary_conditions", "regression"], reasoning=[], evidence=[],
                          deduplicate=False, suppress_speculation=False, guidance="")  # 未发布时采用的固定基线。


def compile_review(strategy: ReviewStrategy) -> str:
    """将已校验的 strategy 编译为两条审阅链路共用的检查要求，返回不含输出格式的指令。"""
    checks = "；".join(STEPS[key] for key in strategy.dimensions + strategy.reasoning)
    parts = ["你是独立代码审阅者。只报告有依据的问题，不得自行批准。按顺序" + checks + "。"]
    if strategy.evidence:
        names = {"trigger": "触发条件", "cause": "代码根因", "impact": "具体影响"}
        parts.append("每条问题必须说明" + "、".join(names[key] for key in strategy.evidence) + "。")
    if strategy.deduplicate:
        parts.append("同一根因只报告一次，选择最相关的区间。")
    if strategy.suppress_speculation:
        parts.append("无法指出实际触发路径时不要猜测。")
    return "".join(parts) + strategy.guidance


def digest(strategy: ReviewStrategy) -> str:
    """按 strategy 的实际指令计算稳定摘要，忽略提议名称及假设，避免同义配置重复试验。"""
    return sha256(compile_review(strategy).encode()).hexdigest()


def project_stamp(manager, project: str, *, baseline=False) -> dict:
    """为 project 读取 manager 本机已启用的审阅快照。baseline 为真时显式固定基础版本。"""
    from agent_harness.evaluation.evolution.state import active_stamp, current

    with manager.lab.store.transaction() as db:
        if not baseline and current(db, project, "review")["stack"]:
            path = manager.issue_book.preset(project).path
            stamp = active_stamp(db, project, path, "review")
            if stamp:
                return stamp
    return dict(strategy=BASELINE.model_dump(), digest=digest(BASELINE), epoch=0, evolution=None)


def block_position(blocks: list[dict], item: dict) -> dict:
    """把 item 的文件侧与行区间映射到唯一真实代码块。无行号时允许整块或条件意见，错位抛出异常。"""
    anchor = item["anchor"]
    if not any(key in item for key in ("path", "side", "start", "end")):
        return dict(anchor=anchor)
    start, end = item["start"], item["end"]
    if type(start) is not int or type(end) is not int or start < 1 or not 0 <= end - start < 80:
        raise ValueError
    side = {"before": "old", "after": "new"}[item["side"]]
    matches = [b for b in blocks if not b["binary"] and (not anchor or anchor == b["anchor"])
               and b["old_path" if side == "old" else "path"] == item["path"]
               and b[side] <= start <= end < b[side] + b[side + "_count"]]
    if len(matches) != 1:
        raise ValueError
    return dict(anchor=matches[0]["anchor"], side=side, line=start, end=end)
