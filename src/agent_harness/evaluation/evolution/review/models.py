"""审阅任务的来源、晋升容忍度和策略提议边界。"""

from uuid import UUID
from typing import Annotated

from pydantic import Field, model_validator

from agent_harness.review.strategy import ReviewStrategy
from ..models import Limits, Proposal


class ReviewPlan(Limits):
    """开发和留出选择使用样本编号，来源只能是通过可见性核对的开发报告。"""

    reports: list[Annotated[UUID, Field(strict=False)]] = Field(min_length=1, max_length=24)  # 一至二十四份报告。
    tolerance: int = Field(default=0, ge=0, le=10)  # 允许精确率或召回率下降的百分点，不能豁免误放。
    overhead: int = Field(default=20, ge=0, le=100)  # 允许两组审阅含复核的总 Token 和已计价费用相对增长百分比。
    min_families: int = Field(default=3, ge=2, le=100)  # 留出集独立题族数下限，未达到只作探索。

    @model_validator(mode="after")
    def unique_reports(self):
        """返回已验证的配置，重复来源会歪曲失败频次，直接拒绝。"""
        if len(set(self.reports)) != len(self.reports):
            raise ValueError("来源报告不能重复")
        return self


class ReviewMutation(Proposal):
    """只允许生成审阅策略和一段便于决策的假设。"""

    strategy: ReviewStrategy  # 宿主编译为审阅指令，不能影响裁判或发布条件。
