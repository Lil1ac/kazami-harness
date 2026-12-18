"""只读单项开发实验。只接收固定发布目录的脱敏数据，运行中的请求不接触试次原件。"""

from hashlib import sha256
import json
from typing import Annotated, Literal

from pydantic import Field, FiniteFloat

from agent_harness.schemas import DataModel
from .study_versions import Digest, Publication, compare, group_summary
from .versions import ROOT

STUDY = "abc-v1"  # 本次单项实验，与旧三组协议、外部基线分开。
SEAL = "1cf24ed3686e8d57f90f9e3201b94607d0e93321fd385ab9a481cef22739b5b0"  # 运行前封存的完整登记。
ARMS = ["H0", "A", "B", "C"]  # 只对同期 H0 作配对比较。
Cases = Annotated[int, Field(ge=0, le=12)]  # 每组至多十二道开发题。


class Mechanism(DataModel):
    """每组按试次计数，某项设计不适用时返回空值。"""

    arm: Literal["H0", "A", "B", "C"]  # 按冻结顺序展示。
    reproduced: Cases  # 曾有效复现。
    verified_valid: Cases  # 入口复验通过且官方结果可判。
    false_verified: Cases  # 上述子集中官方失败。
    budget_exit: Cases  # 工具耗尽或超额整批拒绝。
    triggered: Cases | None  # 候选机制实际生效的试次，H0 无该指标。
    reviewed: Cases | None  # A 的复查建议。
    supplemented: Cases | None  # A 的实际追加验证。
    offloaded: Cases | None  # B 的旧回执归档。
    reserved: Cases | None  # C 实际留出交付额度。
    rejected: Cases | None  # C 超出额度整批退回并终止。


class Cost(DataModel):
    """与同期 H0 配对，变化为候选减基线，比例的单位是百分数。"""

    arm: Literal["A", "B", "C"]  # 候选名称。
    n: Cases  # 两边均可评分的配对数。
    usage_n: Cases  # 在可评分配对中两边用量均完整的配对数。
    input_delta_pct: FiniteFloat | None  # 输入总量相对变化，缺测或分母为零时为空。
    uncached_delta_pct: FiniteFloat | None  # 未命中缓存的输入总量相对变化。
    seconds_delta_pct: FiniteFloat | None  # 运行阶段耗时中位数相对变化。
    rereads_delta: int | None  # 同一版本同一页重复读取次数的总差。


class Effects(DataModel):
    """离线按真实事件统计的摘要，只允许与同一份已解封公告一起展示。"""

    publication: Digest  # 已解封公告原始字节的 SHA-256。
    groups: list[Mechanism] = Field(min_length=4, max_length=4)  # 各组独立计数。
    pairs: list[Cost] = Field(min_length=3, max_length=3)  # 三个候选各自对照同期 H0。


def _read(name: str) -> bytes | None:
    """读取固定文件名 name，返回原始字节。不存在时返回 None，越界路径和非常规文件报错。"""
    path = ROOT / "evals" / STUDY / name
    if path.resolve() != path or path.is_symlink():
        raise ValueError("发布路径异常")
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
        raise ValueError("发布文件异常")
    return path.read_bytes()


def _check(data: Publication, cases: list[str]) -> None:
    """用登记 cases 校验 data 的计量、阶段与试次一一对应关系。封存期发现逐项内容直接拒绝。"""
    batch, = data.batches
    if (len(set(cases)) != len(cases) or len(cases) != 12 or data.max_trials != 48 or data.max_calls != 2880
            or data.active not in (None, "single") or batch.id != "single" or batch.kind != "development"
            or batch.arms != ARMS or batch.planned != 12 or batch.eligible != 12 or batch.repeats != 1 or batch.stable
            or not batch.finished <= batch.started == data.started <= 48
            or not data.started <= data.calls <= data.started * 60 or (data.state == "complete") != data.unsealed):
        raise ValueError("单项实验计数或范围错误")
    if not data.unsealed:
        if data.trials:
            raise ValueError("提前发布单项结果")
        return
    if (data.active or batch.finished != 48 or len(data.trials) != 48
            or len({t.report for t in data.trials}) != 48 or sum(t.calls for t in data.trials) != data.calls
            or {(t.arm, t.case) for t in data.trials} != {(a, k) for a in ARMS for k in cases}):
        raise ValueError("回执重复、错位或遗漏")
    for t in data.trials:
        if (t.batch != batch.id or t.repeat != 1 or t.calls > 60 or t.tools > 40 or t.verified is None
                or t.delivered and not t.resolved or t.resolved and not t.valid or (t.verified or t.resolved) and not t.patch
                or sum(t.responses.values()) > t.calls or (t.cached is None) != (t.uncached is None)
                or (t.cached or 0) + (t.uncached or 0) > t.tokens):
            raise ValueError("回执质量关系或额度不符")


def _effects(raw: bytes, data: Publication, pairs: list[dict]) -> dict | None:
    """校验公告原件 raw、结构化结果 data 与配对 pairs，返回同版统计。未发布时返回 None。"""
    payload = _read("mechanisms.json")
    if payload is None:
        return None
    result = Effects.model_validate_json(payload, strict=True)
    if (result.publication != sha256(raw).hexdigest() or [g.arm for g in result.groups] != ARMS
            or [p.arm for p in result.pairs] != ARMS[1:]):
        raise ValueError("机制统计引用的公告或分组有误")
    for g in result.groups:
        rows = [t for t in data.trials if t.arm == g.arm]
        verified = [t for t in rows if t.valid and t.verified]
        if (len(verified) != g.verified_valid or sum(not t.resolved for t in verified) != g.false_verified
                or sum(t.stop in ("max_tool_calls", "batch_rejected") for t in rows) != g.budget_exit
                or (g.triggered is None) != (g.arm == "H0")
                or (g.reviewed is not None) != (g.arm == "A") or (g.supplemented is not None) != (g.arm == "A")
                or (g.offloaded is not None) != (g.arm == "B") or (g.reserved is not None) != (g.arm == "C")
                or (g.rejected is not None) != (g.arm == "C")):
            raise ValueError("机制观测与试次不符")
    for p, pair in zip(result.pairs, pairs, strict=True):
        if p.n != pair["matched"] or p.usage_n != pair["cost_matched"]:
            raise ValueError("质量或用量配对分母不符")
    return result.model_dump()


def read_single() -> dict | None:
    """构造四组实验只读视图。无公告时返回 None，证据不符时抛出异常，不回退到历史实验。"""
    raw = _read("published.json")
    if raw is None:
        return None
    seal, protocol = _read("seal.json"), _read("protocol.json")
    if not seal or not protocol or sha256(seal).hexdigest() != SEAL:
        raise ValueError("单项实验登记有误")
    frozen = json.loads(seal)
    data = Publication.model_validate_json(raw, strict=True)
    if not (data.protocol == frozen["protocol"] == sha256(protocol).hexdigest() and data.archives == frozen["archives"]):
        raise ValueError("公告未绑定本次协议")
    _check(data, json.loads(protocol)["cases"]["single"])
    batch, = data.batches
    groups, pairs, effects = [], [], None
    if data.unsealed:
        groups = [group_summary(arm, data.trials, False) for arm in ARMS]
        pairs = [compare(arm, "H0", data.trials, False) for arm in ARMS[1:]]
        effects = _effects(raw, data, pairs)
    result = data.model_dump()
    result["batches"] = [dict(**batch.model_dump(), sealed=not data.unsealed, groups=groups, comparisons=pairs)]
    result["effects"] = effects
    return result

