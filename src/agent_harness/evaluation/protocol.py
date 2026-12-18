"""工单回放协议。公开题面、受保护源码和独立评分依据分开保存。"""

from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator
from agent_harness.schemas import DataModel
from agent_harness.guidance import Strategy
from .models import Experiment, EvaluationGroup


class CaseDraft(DataModel):
    """描述一个候选的来源。浏览器只能指定登记项目、真实对象编号和已有检查名。"""

    title: str = Field(min_length=1, max_length=240)  # 题库显示名。
    family: str = Field(min_length=1, max_length=100)  # 同一根因的题目只能处于同一划分。
    split: Literal["dev", "test"] = "dev"  # 开发题不得事后晋升为留出题。
    category: str = Field(default="行为缺陷", max_length=64)  # 缺陷类别。
    difficulty: Literal["easy", "medium", "hard"] = "medium"  # 用于盲评分层。
    project: str = Field(min_length=1, max_length=128)  # 登记的项目，不是磁盘路径。
    issue: UUID | None = Field(default=None, strict=False)  # 关联工单，可以尚未发布。
    run: UUID | None = Field(default=None, strict=False)  # 待复盘的历史候选，可失败。
    base: str = Field(default="", pattern=r"^([0-9a-f]{7,40})?$")  # 无工单时指定原版提交。
    reference: str = Field(default="", pattern=r"^([0-9a-f]{7,40})?$")  # 修复提交，留空采用候选。
    candidate: str = Field(default="", pattern=r"^([0-9a-f]{7,40})?$")  # 单独指定待检提交，空时采用参考解。
    history: str = Field(default="", max_length=4000)  # 经人工核对的公开历史，不注入其他目录记忆。
    prompt: str = Field(default="", max_length=8000)  # 人工核对过的公开题面。
    checks: list[str] = Field(default_factory=list, max_length=12)  # 公开的验收检查。
    hidden: str = Field(default="", max_length=120)  # 独立检查名，脚本从参考版本提取。
    marker: str = Field(default="AssertionError", min_length=1, max_length=240)  # 预期失败原文。
    query: str = Field(default="", max_length=150)  # 两个检索组使用同一标识符。
    targets: list[str] = Field(default_factory=list, max_length=30)  # 人工确认的文件或 path:line。
    symbols: list[str] = Field(default_factory=list, max_length=30)  # 独立标注的符号。
    cause: str = Field(default="", max_length=2000)  # 仅复核者可读的根因。
    defects: list[str] = Field(default_factory=list, max_length=24)  # 标准缺陷编号，用于意见复核。
    revision: str = ""  # 编辑时的原版指纹，创建时为空。
    reviewed: bool = False  # 人工确认候选的缺陷标注是否完整。


class Arm(EvaluationGroup):
    """冻结单个实验组的有效策略，沿用原评测执行器和上下文配置。"""

    context_policy: Literal["off", "window", "masking", "hybrid", "scoped"] = "hybrid"  # 上下文策略。
    search: Literal["text", "python"] = "text"  # 实际检索提供者。
    workflow: Literal["plain", "issue"] = "issue"  # 同题面是否结构化投影。
    validation: Literal["regression", "criteria"] = "criteria"  # 是否额外检查用户要求。
    review: Literal["off", "rules", "model"] = "off"  # 独立审阅方式。
    repair: bool = False  # 允许一次基于公开失败证据的返修。
    memory: bool = False  # 仅允许题集预先冻结的公开历史片段。
    collaboration: bool = False  # 是否启用受许可的子 Agent。
    model: str = Field(default="", max_length=150)  # 空表示宿主当前模型。
    guidance: Strategy | None = None  # 完整的进化策略，空值表示默认工单流程。


class Protocol(Experiment):
    """继承现有预算、重复与随机种子约束，另行固定题目和比较轴。"""

    name: str = Field(min_length=1, max_length=100)  # 报告名称。
    kind: Literal["issue"] = "issue"  # 区分旧的上下文及记忆题集。
    mode: Literal["search", "validation", "agent"]  # 前两种模式不创建模型客户端。
    cases: list[str] = Field(min_length=1, max_length=100)  # 已预检的题库版本编号。
    groups: list[Arm] = Field(min_length=2, max_length=4)  # 实际参与配对的各组。
    repeat_offset: Literal[0] = 0  # 新批次从第一组开始，续跑复用原始计划。
    max_seconds: int = Field(default=1800, ge=1, le=86400)  # 批次可用执行秒数，不含用户暂停。

    @model_validator(mode="after")
    def comparable(self):
        """拒绝未执行的实验变量和重复条件，返回已核对的实验协议。"""
        if len(self.cases) != len(set(self.cases)) or len(self.cases) * len(self.groups) * self.repeats > 500:
            raise ValueError("题目重复或计划超过 500 个试次")
        for group in self.groups:
            if group.guidance and (self.mode != "agent" or group.workflow != "issue"):
                raise ValueError("策略候选只在结构化工单的模型试次生效")
            if group.executor != "agent_harness":
                raise ValueError("外部执行器请使用已有仓库评测")
            if self.mode != "agent":
                default = Arm(id=group.id)
                for key in self.changes(group, default):
                    if key != self.mode:
                        raise ValueError("离线实验只能变更当前比较项")
        if any(not self.changes(a, b) for i, a in enumerate(self.groups) for b in self.groups[i + 1 :]):
            raise ValueError("对照组实际策略必须不同")
        return self

    @staticmethod
    def changes(a, b):
        """返回 a、b 两个组除显示名以外的配置差异。"""
        other = b.model_dump()
        return [k for k, v in a.model_dump().items() if k != "id" and v != other[k]]


class Judgment(DataModel):
    """盲评参与者提交的判断，不携带题号与正确答案。"""

    approve: bool  # 是否建议接受该候选。
    files: list[str] = Field(default_factory=list, max_length=20)  # 主动定位的文件，顺序表示排名。
    symbols: list[str] = Field(default_factory=list, max_length=20)  # 判断涉及的符号。
    cause: str = Field(min_length=1, max_length=2000)  # 本次判断依据。
    findings: list[str] = Field(default_factory=list, max_length=30)  # 每条意见分别复核。
    active_ms: int = Field(ge=1, le=86400000)  # 前台实际阅读时间，以毫秒计。
    opened: int = Field(ge=0, le=10000)  # 文件展开次数。


class Annotation(DataModel):
    """独立复核的结论，意见与标准缺陷匹配关系可重查。"""

    correct: bool | None = None  # 根因是否正确，分歧时未判定。
    matches: list[str] = Field(default_factory=list, max_length=30)  # 按意见顺序填入缺陷编号或留空。
    useful: list[bool | None] = Field(default_factory=list, max_length=30)  # 逐条是否对开发有帮助。
    reason: str = Field(min_length=1, max_length=1500)  # 复核依据。
    reviewer: str = Field(min_length=1, max_length=64)  # 匿名复核者编号。
