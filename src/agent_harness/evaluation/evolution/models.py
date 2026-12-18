"""自进化服务的请求边界。权限与评测配置归宿主，生成模型只能返回 Mutation。"""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from agent_harness.guidance import Strategy
from agent_harness.schemas import DataModel


class Source(DataModel):
    """失败证据来自同项目的一组可见工单，或一份完成的开发批次。"""

    issue_id: UUID | None = Field(default=None, strict=False)  # 原始工单，与开发批次二选一。
    # 额外选择的同项目工单，单次复盘最多八张，同一工单的多轮仍只计一个题族。
    related: list[Annotated[UUID, Field(strict=False)]] = Field(default_factory=list, max_length=7)
    proof: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")  # 预览返回的本地证据摘要。
    batch_id: UUID | None = Field(default=None, strict=False)  # 已结束、可核验的开发集 Agent 实验。

    @model_validator(mode="after")
    def single(self):
        """核对证据来源唯一，返回合法选择。"""
        if bool(self.issue_id) == bool(self.batch_id):
            raise ValueError("请选择工单或一组开发实验")
        if self.batch_id and (self.related or self.proof):
            raise ValueError("开发实验不能混入工单证据")
        if self.issue_id in self.related or len(set(self.related)) != len(self.related):
            raise ValueError("复盘工单不能重复")
        return self


class Limits(DataModel):
    """维护者授权的完整试验边界。每代最多一次提议、一次格式纠错和一组开发配对，最终只验收一次。"""

    dev_cases: list[str] = Field(min_length=1, max_length=100)  # 每代使用同一组已预检的开发题。
    test_cases: list[str] = Field(min_length=1, max_length=100)  # 仅最终候选可使用的独立题。
    rounds: int = Field(default=3, ge=1, le=12)  # 包括无效提议在内的最大代数。
    patience: int = Field(default=2, ge=1, le=12)  # 仅统计开发配对中实际触发却连续未保留新策略的代数。
    repeats: int = Field(default=1, ge=1, le=10)  # 每组每题重复数，开发和留出使用相同设置。
    max_model_calls: int = Field(default=320, ge=1, le=20000)  # 含策略生成和所有配对的请求总上限。
    max_known_tokens: int = Field(default=4000000, ge=1)  # 已结算 token 的停止线，单次请求可能跨线。
    max_seconds: int = Field(default=3600, ge=1, le=86400)  # 各阶段累计执行秒数，暂停和队列等待不计。
    max_cost_cents: int | None = Field(default=None, ge=1)  # 可选美元分上限，与点数互斥。
    max_cost_credits: int | None = Field(default=None, ge=1)  # 可选计费点数上限，未填写时不推定费用。

    @model_validator(mode="after")
    def bounded(self):
        """核对题号唯一、单批次数与费用单位，返回完整设置。"""
        ids = self.dev_cases + self.test_cases
        if len(ids) != len(set(ids)) or any(not value.strip() or len(value) > 100 for value in ids):
            raise ValueError("开发题与留出题必须有效且互不重复")
        if max(len(self.dev_cases), len(self.test_cases)) * self.repeats * 2 > 500:
            raise ValueError("单批最多 500 次试验")
        if self.max_cost_credits and self.max_cost_cents:
            raise ValueError("费用上限只允许一种单位")
        return self


class Plan(Limits):
    """修复策略从工单或开发批次的失败中提议。"""

    source: Source  # 只读失败事实，生成模型看不到原始对话和补丁。


class Proposal(DataModel):
    """唯一接受的模型输出，名称和假设只用于审阅，实际执行仅使用 strategy。"""

    name: str = Field(min_length=1, max_length=64)  # 解释候选意图的简短名称。
    hypothesis: str = Field(min_length=1, max_length=480)  # 要检验的问题、改动理由与潜在代价。

    @field_validator("name", "hypothesis")
    @classmethod
    def readable(cls, value: str) -> str:
        """去掉 value 两端空格，拒绝空白和控制字符，返回可供审阅的单行文字。"""
        if not value.strip() or not value.strip().isprintable():
            raise ValueError("需要可读的名称和假设")
        return value.strip()


class Mutation(Proposal):
    """修复模型只生成已登记的工具约束动作。"""

    strategy: Strategy  # 不带代码和工具参数的受限动作序列。


class Command(DataModel):
    """维护者对冻结任务的版本化操作，不接受替换预算、计划或分数。"""

    version: int = Field(ge=1)  # 用户查看的最新状态版本，防止多标签页重复提交。
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")  # 创建预览时的方案指纹。
    action: Literal["start", "pause", "resume", "cancel", "activate", "reject", "rollback"]  # 单次操作。
    confirmed: bool = False  # 开始或继续前明确同意本计划的模型调用、代码执行与预算。
    note: str = Field(default="", max_length=800)  # 启用、拒绝和回滚都须说明依据。
