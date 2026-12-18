"""版本工作台的开发集发布契约。只读宿主导出的受限字段，不接受模型正文或任意目录。"""

from collections import Counter
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

ModelName = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9./_-]{0,79}$")]  # 禁止响应正文和公式进入 CSV。
ResponseCount = Annotated[int, Field(ge=1, le=60)]  # 该名称的实际响应次数，不包含建连重试。


class DevelopmentTrial(BaseModel):
    """按独立报告编号标识的单条公开统计；入口、正常结束和外部评分分别保留。"""

    model_config = ConfigDict(extra="forbid", strict=True)  # 阻止无意公开额外字段。
    batch: Literal["dev", "diagnosis", "supplement", "paired"]  # 校准、单项诊断、故障补测、优化对照。
    case: str  # 必须是原题单的开发题，加载时检查。
    arm: Literal["A", "B", "C", "D"]  # B 的诊断与补测含角色适配，界面显示为 B′。
    repeat: int = Field(ge=1, le=3)  # 组内轮次从 1 起，校准与补测不拼接。
    report: str = Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")  # 评分回执。
    model: ModelName | None  # 引擎终态记录的响应名，不能据此断言所有请求后端相同。
    responses: dict[ModelName, ResponseCount]  # 从每个模型响应独立取名计数，未报告名称时不计入。
    valid: bool  # 是否具有完整评分、用量与清理回执。
    resolved: bool  # 独立官方测试通过。
    delivered: bool  # 官方通过且执行器正常结束。
    verified: bool  # 最终补丁与通过入口复验的补丁一致；mini 没有入口协议。
    stop: str = Field(pattern=r"^[a-z][a-z0-9_]{0,64}$")  # 引擎结束原因码，不回传异常正文。
    calls: int = Field(ge=1, le=60)  # 原始 HTTP 尝试数，评测每轮至多一次。
    reconnects: int | None = Field(ge=0, le=120)  # 独立重连次数，历史数据未观测时为 null。
    tools: int = Field(ge=0, le=40)  # 按执行器账本统计，含启动前被拦截的已接纳工具。
    tokens: int = Field(ge=0)  # 已知总用量，缺失时为下限。
    complete: bool  # 全部逻辑请求用量是否完整。
    peak: int | None = Field(ge=0)  # 单轮输入 token 峰值，无完整回执时留空。
    cached: int | None = Field(ge=0)  # 已命中缓存的输入，缺失时留空。
    uncached: int | None = Field(ge=0)  # 未命中缓存的输入，缺失时留空。
    rereads: int | None = Field(ge=0)  # 重读同文件同版本已覆盖范围，mini 无文件工具时为 null。
    seconds: float = Field(ge=0, allow_inf_nan=False)  # 执行器阶段耗时，排除准备与外部评分。


class DevelopmentReport(BaseModel):
    """只发布成组复核后的开发实验，校准与正式题的对照互不占用分母。"""

    model_config = ConfigDict(extra="forbid", strict=True)  # 其他顶层字段拒绝展示。
    protocol: str = Field(pattern=r"^[a-f0-9]{64}$")  # 原始题单摘要。
    base: str = Field(pattern=r"^[a-f0-9]{64}$")  # 12 月 11 日冻结的 C 源码。
    candidate: str | None = Field(pattern=r"^[a-f0-9]{64}$")  # 完成配对后发布 D 源码摘要。
    requested: Literal["ecnu-plus"]  # 本批固定模型别名。
    trials: list[DevelopmentTrial]  # 经过发布器逐条校验的开发试次。


def published_development(path: Path, protocol: str, plan: dict) -> dict | None:
    """核对 path 内记录与 protocol 和 plan 的题目、版本及唯一槽位；尚未发布返回 None。"""
    if not path.is_file():
        return None
    data = DevelopmentReport.model_validate_json(path.read_bytes())
    if data.protocol != protocol or data.base != plan["archives"]["C"]:
        raise ValueError("开发回执与协议或源码不符")
    keys = {c["instance_id"] for c in plan["cases"] if c["split"] == "dev"}
    counts = Counter((t.batch, t.case, t.arm, t.repeat) for t in data.trials)
    expected = {("dev", key, arm, 1) for key in keys for arm in "ABC"}
    expected.update(("supplement", t.case, t.arm, 1) for t in data.trials if t.batch == "dev" and not t.valid)
    expected.add(("diagnosis", "django__django-16661", "B", 1))
    if data.candidate:
        expected.update(("paired", key, arm, n) for key in keys for arm in "CD" for n in (1, 2, 3))
    if (set(counts) != expected or any(n != 1 for n in counts.values()) or
            len({t.report for t in data.trials}) != len(data.trials)):
        raise ValueError("开发试次缺失、重复或越界")
    for t in data.trials:
        if sum(t.responses.values()) > t.calls:
            raise ValueError("响应名计数超过请求总量")
        if ((t.delivered and not t.resolved) or (t.valid and not t.complete) or
                (t.cached is None) != (t.uncached is None) or (t.cached or 0) + (t.uncached or 0) > t.tokens):
            raise ValueError("交付或计量矛盾")
    return data.model_dump()
