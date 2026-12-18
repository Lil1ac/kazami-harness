"""自进化研究的公开快照。工作台与桌面端只读脱敏公告，绝不加载实验目录或执行研究脚本。"""

import csv
from hashlib import sha256
import io
import json
from math import comb, isclose
import re
from typing import Annotated, Literal

from pydantic import AfterValidator, Field

from agent_harness.schemas import DataModel
from ..versions import ROOT

PUBLIC = ROOT / "evals/evolution-v1/published.json"  # 唯一许可读取的文件，打包后随程序分发。
_LIMIT = 1024 * 1024  # 公告只有汇总和逐题布尔值，超过 1 MiB 按异常文件处理。
_QUESTIONS = 500  # SWE-bench Verified 题库总量，限制异常文件触发超大组合数计算。
_Count = Annotated[int, Field(ge=0, le=2**53 - 1)]  # 各类总量均须在浏览器的安全整数范围内。
_Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]  # 小写 SHA-256 十六进制摘要。
_Points = Annotated[float, Field(ge=-100, le=100, allow_inf_nan=False)]  # 百分点，不是比例。


def _plain(text: str) -> str:
    """返回非空的单行公开文字 text，拒绝控制字符，防止混入日志或改写报告结构。"""
    if not text.strip() or not text.isprintable():
        raise ValueError("公告文字必须是可显示的单行文本")
    return text


_Text = Annotated[str, Field(max_length=256), AfterValidator(_plain)]  # 仅接受受控标题、标签、原因。


class _Group(DataModel):
    """一组的留出结果与单列的开发消耗，禁止附带原始轨迹、账本或策略内容。"""

    id: Literal["A", "C"]  # A 为固定基线，C 为聚类进化。
    n: _Count  # 该组完成独立评分的留出题数。
    delivered: _Count  # 完整交付题数。
    correct: _Count  # 补丁正确的题数，包含完整交付。
    undelivered: _Count  # 补丁正确但未完整交付题数。
    triggered: _Count  # 实际触发策略的题数。
    calls: _Count  # 已结算的留出请求次数。
    tokens: _Count  # 留出请求消耗的总 Token 数。
    seconds: float = Field(ge=0, allow_inf_nan=False)  # 留出试次累计用时，秒。
    cost: _Count | None  # 留出费用，百万分之一点，未计价时为空。
    losses: _Count  # 相对 A 出现任一质量退化的题数，同一题只计一次。
    development_calls: _Count  # A 记录初始基线请求，C 记录提议及开发试验请求。
    development_tokens: _Count  # 开发阶段总 Token 数。
    development_cost: _Count | None  # 开发费用，百万分之一点，无计价时为空。
    policy: _Digest | None  # 留出前定版的策略摘要，沿用初始基线时为空。
    eligible: bool  # 是否通过与 A 比较的准入条件，本身不会启用策略。
    reasons: list[_Text]  # 阻止准入的公开理由。


class _Contrast(DataModel):
    """同题完整交付的唯一配对比较，方向为聚类进化减固定基线。"""

    name: Literal["C-A"]  # 衡量整套自进化流程相对固定基线的变化。
    delta: _Points  # 完整交付率差值。
    low: _Points  # 95% 配对 Bootstrap 区间下界。
    high: _Points  # 95% 配对 Bootstrap 区间上界。
    p: float = Field(ge=0, le=1, allow_inf_nan=False)  # 双侧精确 McNemar 检验的 p 值。
    wins: _Count  # 仅左侧交付的题数。
    losses: _Count  # 仅右侧交付的题数。


class _Case(DataModel):
    """只允许公开题号与 A、C 的交付布尔值，题号不允许含路径或表格公式前缀。"""

    id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")  # 唯一公开题号。
    A: bool  # 固定基线是否交付。
    C: bool  # 聚类进化是否交付。


class _Pattern(DataModel):
    """C 组开发集的失败模式计数，不能由留出试次补充。"""

    label: _Text  # 公开行为标签，未归组的样本另列。
    before: _Count  # 初始基线轨迹数。
    after: _Count  # 最后一轮实际开发轨迹数。


class _DisqualifiedRound(DataModel):
    """开发期间修改受保护测试而整代淘汰，仅公开进度和开销，不能携带路径或部分评分。"""

    number: int = Field(ge=1, le=3)  # 本次三代实验中的代次，按执行顺序排列。
    arm: Literal["baseline", "candidate"]  # 触碰保护文件的父策略或候选，不是留出分组。
    trials: int = Field(ge=1, le=2 * _QUESTIONS)  # 本代执行数，包含触发淘汰的那一次。
    microcredits: _Count  # 本代提议、纠错和实际执行合计微点，已计入 C 开发费用。


class _Study(DataModel):
    """只读公告白名单。独立验收未完成时只接受进度字段，四张结果表均须为空。"""

    title: _Text  # 研究标题。
    protocol: _Digest  # 冻结协议摘要。
    status: Literal["prepared", "running", "paused", "blocked", "completed"]  # 当前阶段。
    simulated: bool  # 是否使用预设响应验证流程。
    dev: _Count  # 冻结的开发题数。
    holdout: _Count  # 每组共用的留出题数。
    done: _Count  # 已完成的试次总数。
    max_trials: _Count  # 全程试次上限，提前停止允许少于该值。
    reason: _Text | None  # 脱敏后的提议诊断、停止原因和计分说明，没有说明时为空。
    spent_microcredits: _Count | None = None  # 全程已结算微点，不含预留。无账单时省略。
    disqualified_rounds: list[_DisqualifiedRound] = Field(default_factory=list, max_length=3)  # 触碰保护文件的各代。
    recovered_first_a: bool = False  # 仅结案时可标记复用了修订前中断的首题 A，补评无法证明完整交付。
    groups: list[_Group]  # 两组汇总，按 A、C 排序。
    contrasts: list[_Contrast]  # 仅允许一项 C-A 配对统计。
    cases: list[_Case]  # 留出题的同题两组交付明细。
    patterns: list[_Pattern]  # 开发失败模式变化。

    def check(self) -> None:
        """从逐题交付重算组计数、配对差值和精确检验，发现泄漏或矛盾抛 ValueError。"""
        # 初始基线一次，最多三代各比较父策略与候选，再分别运行两组留出题。提议不计入试次。
        expected_max = self.dev * (1 + 2 * 3) + 2 * self.holdout
        if (not self.dev or not self.holdout or self.dev + self.holdout > _QUESTIONS
                or self.max_trials != expected_max
                or self.done > self.max_trials or (self.status == "prepared" and self.done)):
            raise ValueError("研究题量或进度与协议不符")
        # 淘汰整代的费用已包含在总账中，不能另算一次。仅计量允许在留出成绩解封前公布。
        rejected = self.disqualified_rounds
        rejected_cost = sum(r.microcredits for r in rejected)
        numbers = [r.number for r in rejected]
        if rejected and (numbers != sorted(set(numbers)) or any(r.trials > 2 * self.dev for r in rejected)
                         or self.dev + sum(r.trials for r in rejected) > self.done
                         or self.spent_microcredits is None or rejected_cost > self.spent_microcredits):
            raise ValueError("开发淘汰记录与试次或费用不符")
        if self.recovered_first_a and (
            self.status != "completed" or self.simulated or len(self.cases) < 2 or self.cases[0].A
        ):
            raise ValueError("复用的首题 A 必须是实际结案的未交付试次，且应保留其他配对")
        if self.status != "completed":
            if self.groups or self.contrasts or self.cases or self.patterns:
                raise ValueError("研究完成前禁止公开结果")
            return
        n = self.holdout
        if (self.done < self.dev + 2 * n + sum(r.trials for r in rejected)
                or len(self.cases) != n or len({r.id for r in self.cases}) != n
                or [g.id for g in self.groups] != ["A", "C"] or len(self.contrasts) != 1):
            raise ValueError("研究题目、试次或比较组不完整")
        if self.spent_microcredits is not None:
            charges = [v for g in self.groups for v in (g.cost, g.development_cost)]
            if (None in charges or sum(charges) != self.spent_microcredits
                    or rejected_cost > self.groups[1].development_cost):
                raise ValueError("累计费用或淘汰开销与分组账单不符")
        if (len({r.label for r in self.patterns}) != len(self.patterns)
                or sum(r.before for r in self.patterns) > self.dev
                or sum(r.after for r in self.patterns) > self.dev):
            raise ValueError("开发失败模式计数不一致")
        base = self.groups[0]
        if base.losses or base.policy or base.eligible or base.reasons:
            raise ValueError("初始基线不能作为候选")
        for g in self.groups:
            delivered = sum(getattr(r, g.id) for r in self.cases)
            lost = sum(r.A and not getattr(r, g.id) for r in self.cases)
            if (g.n != n or g.delivered != delivered or g.correct != delivered + g.undelivered
                    or g.correct > n or not max(lost, base.correct - g.correct) <= g.losses <= n
                    or g.triggered > n or (not g.policy and g.triggered) or g.calls < n
                    or (g.cost is None) != (base.cost is None)):
                raise ValueError("组统计与同题交付或计量不一致")
            if g.id != "A" and g.eligible == bool(g.reasons):
                raise ValueError("准入结论与阻断原因不一致")
            if g.eligible and (not g.triggered or g.losses or g.delivered <= base.delivered
                               or g.calls > base.calls or g.tokens > base.tokens or (g.cost or 0) > (base.cost or 0)):
                raise ValueError("候选与准入结论不一致")
        c = self.contrasts[0]
        changes = [r.C - r.A for r in self.cases]
        wins, losses = changes.count(1), changes.count(-1)
        discordant = wins + losses
        tail = sum(comb(discordant, i) for i in range(min(wins, losses) + 1))
        exact = min(1.0, 2 * tail / (2 ** discordant))
        if (wins != c.wins or losses != c.losses or not isclose(c.delta, 100 * (wins - losses) / n)
                or not isclose(c.p, exact)
                or not 100 * min(changes) <= c.low <= c.delta <= c.high <= 100 * max(changes)):
            raise ValueError("同题配对结果不一致")


def _checked(data: dict) -> dict:
    """校验 data 的白名单及组间约束，返回只含公开字段的新字典，非法内容抛 ValueError。"""
    study = _Study.model_validate(data)
    study.check()
    # 缺少账本时不补零，未携带的可选字段不参与快照摘要。
    return study.model_dump(mode="json", exclude_unset=True)


def _encode(data: dict) -> bytes:
    """将 data 规范化为排序的 UTF-8 JSON 字节，使字典顺序不影响校验和。"""
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def snapshot(data: dict) -> bytes:
    """返回含 SHA-256 校验和的公告 data 字节，不写文件。无效或超限时抛 ValueError。"""
    payload = _checked(data)
    raw = _encode(dict(data=payload, sha256=sha256(_encode(payload)).hexdigest()))
    if len(raw) > _LIMIT:
        raise ValueError("公告超出大小限制")
    return raw


def _unique(pairs: list[tuple]) -> dict:
    """从 JSON 键值对 pairs 还原对象，重复键可能遮盖公开字段，拒绝读取。"""
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("公告存在重复字段")
    return obj


def read_public() -> dict | None:
    """只读取固定公告，缺失返回 None。重定向、格式与校验和异常抛 ValueError，磁盘错误透传。"""
    try:
        if PUBLIC.resolve() != PUBLIC.absolute():
            raise ValueError("公告路径不可重定向")
        with PUBLIC.open("rb") as stream:
            raw = stream.read(_LIMIT + 1)
    except FileNotFoundError:
        return None
    if len(raw) > _LIMIT:
        raise ValueError("公告超出大小限制")
    try:
        envelope = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except RecursionError as exc:
        raise ValueError("公告层级异常") from exc
    if not isinstance(envelope, dict) or envelope.keys() != {"data", "sha256"}:
        raise ValueError("公告封装不完整")
    data = _checked(envelope["data"])
    if envelope["sha256"] != sha256(_encode(data)).hexdigest():
        raise ValueError("公告校验和不匹配")
    return data


def _escape(text: str) -> str:
    """转义公开文字 text 的 Markdown 标记，避免表格错列、链接及内嵌 HTML。"""
    return re.sub(r"([\\|*_\x60\[\]()<>!&~#])", r"\\\1", text)


def _mean(value: float, count: int) -> str:
    """将总量 value 除以题数或交付数 count，保留两位小数，分母为零时留空。"""
    return f"{value / count:.2f}" if count else "—"


def _cost(amount: int | None, count: int = 1) -> str:
    """把百万分之一点的 amount 换算为点，默认返回总额，可按 count 均摊，未计价不能显示为零。"""
    if amount is None:
        return "未计价"
    return f"{amount / 1_000_000 / count:.6f}" if count else "—"


def _markdown(data: dict) -> str:
    """将已核验的 data 生成独立可读的 Markdown，开发与留出分列，失败消耗计入每次成功成本。"""
    conditions = ("离线模拟，使用预设响应和用量，仅供验证流程。" if data["simulated"] else
                  "SWE-bench Verified 的 Django 任务，统一请求 ecnu-plus。每次试验最多 60 轮模型请求、40 次工具调用、1200 秒。")
    rows = [
        f"# {_escape(data['title'])}", "", conditions, "",
        f"协议 SHA-256 为 {data['protocol']}。开发集 {data['dev']} 题，留出集 {data['holdout']} 题。"
        f"共完成 {data['done']} 次试验，上限 {data['max_trials']} 次。", "",
        "A 使用固定基线。C 聚类分析失败轨迹，最多迭代三代。策略定版后，两组在同一批留出题上比较。", "",
    ]
    if data["reason"]:
        rows.extend([_escape(data["reason"]), ""])
    if data.get("spent_microcredits") is not None:
        rows.extend([f"累计已结算 {_cost(data['spent_microcredits'])} 点。", ""])
    if data.get("disqualified_rounds"):
        rows.extend(["## 开发阶段整代淘汰", "", "修改受保护的测试后整代停止，所有试次均不用于择优。"
                     "本代费用含提议与纠错，已计入 C 组开发开销。", "",
                     "|代次|触发方|已执行试次|本代费用（点）|", "|---|---|---|---|"])
        for item in data["disqualified_rounds"]:
            policy = "父策略" if item["arm"] == "baseline" else "候选策略"
            rows.append(f"|{item['number']}|{policy}|{item['trials']}|{_cost(item['microcredits'])}|")
    rows.extend(["## 留出集结果", "",
                 "|组|完整交付|补丁正确|正确但未交付|策略触发|相对 A 质量退化|", "|---|---|---|---|---|---|"])
    for g in data["groups"]:
        n = g["n"]
        trigger = f"{g['triggered']}/{n}" if g["policy"] else "—"
        rows.append(f"|{g['id']}|{g['delivered']}/{n}（{g['delivered'] / n:.2%}）|"
                    f"{g['correct']}/{n}（{g['correct'] / n:.2%}）|{g['undelivered']}|{trigger}|{g['losses']}|")
    rows.extend(["", "质量退化包括交付、补丁或回归任一项退步。下表只比较完整交付，差值按 C 组减 A 组计算。", "",
                 "|比较|新增|退步|差值（百分点）|95% 配对 Bootstrap 区间（百分点）|双侧精确 McNemar p 值|",
                 "|---|---|---|---|---|---|"])
    c = data["contrasts"][0]
    rows.append(f"|{c['name']}|{c['wins']}|{c['losses']}|{c['delta']:+.2f}|"
                f"{c['low']:+.2f} 至 {c['high']:+.2f}|{c['p']:.6g}|")
    if data.get("recovered_first_a"):
        # 首题整对移除，仅作敏感性分析，主表和准入结论仍使用全部已登记配对。
        remaining = data["cases"][1:]
        delta = 100 * sum(r["C"] - r["A"] for r in remaining) / len(remaining)
        rows.extend(["", "首题 A 在协议修订前中断。复用该试次时只补评补丁，无法确认完整交付，按未交付计。"
                     f"敏感性分析排除首题整对后，剩余 {len(remaining)} 对的完整交付率差值（C-A）为 {delta:+.2f} 个百分点。"])
    explanation = ("A 与 C 的最终策略相同，两组差异无法归因于自进化。"
                   if data["groups"][0]["policy"] == data["groups"][1]["policy"]
                   else "C-A 衡量自进化相对固定基线的整体变化，无法单独估计聚类的贡献。")
    rows.extend(["", explanation + "区间包含零时，无法确认稳定提升。", "",
                 "## 留出集消耗", "", "每次成功按全组消耗除以完整交付数，包含未交付题的消耗。费用单位为点。", "",
                 "|组|请求数|Token|秒|费用|请求/题|Token/题|秒/题|平均费用/题|Token/交付|费用/交付|",
                 "|---|---|---|---|---|---|---|---|---|---|---|"])
    for g in data["groups"]:
        n, success = g["n"], g["delivered"]
        rows.append(f"|{g['id']}|{g['calls']}|{g['tokens']}|{g['seconds']:.2f}|{_cost(g['cost'])}|"
                    f"{_mean(g['calls'], n)}|{_mean(g['tokens'], n)}|{_mean(g['seconds'], n)}|"
                    f"{_cost(g['cost'], n)}|{_mean(g['tokens'], success)}|{_cost(g['cost'], success)}|")
    rows.extend(["", "## 开发消耗与定版策略", "", "初始基线计入 A，策略提议和开发试验计入 C。"
                 "通过准入仍需人工确认，本研究不会启用策略。", "",
                 "|组|开发请求|开发 Token|开发费用（点）|策略摘要|准入结论|", "|---|---|---|---|---|---|"])
    for g in data["groups"]:
        decision = "符合条件" if g["eligible"] else _escape(" ".join(g["reasons"])) or "基线"
        rows.append(f"|{g['id']}|{g['development_calls']}|{g['development_tokens']}|"
                    f"{_cost(g['development_cost'])}|{g['policy'] or '初始基线'}|{decision}|")
    if data["patterns"]:
        rows.extend(["", "## C 组开发集失败模式", "", "|模式|初始轨迹数|末轮轨迹数|", "|---|---|---|"])
        for item in data["patterns"]:
            rows.append(f"|{_escape(item['label'])}|{item['before']}|{item['after']}|")
    rows.extend(["", "## 逐题完整交付", "", "|题号|A|C|", "|---|---|---|"])
    for i, case in enumerate(data["cases"]):
        a = "已交付" if case["A"] else "未交付"
        if i == 0 and data.get("recovered_first_a"):
            a = "未交付（修订前中断）"
        rows.append(f"|{case['id']}|{a}|{'已交付' if case['C'] else '未交付'}|")
    return "\n".join(rows) + "\n"


def render(data: dict, fmt: str) -> bytes:
    """将已完成公告 data 导出为 fmt 指定的 md、json 或逐题 csv 字节，未完成或未知格式抛 ValueError。"""
    data = _checked(data)
    if data["status"] != "completed":
        raise ValueError("留出验收尚未结束")
    if fmt == "json":
        return _encode(data)
    if fmt == "md":
        return _markdown(data).encode()
    if fmt != "csv":
        raise ValueError("不支持的公告导出格式")
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    # 研究级元数据使用独立列，保留每行一对留出题，不把淘汰试次拼进成绩行。
    writer.writerow(("id", "A", "C", "simulated", "protocol", "A_interrupted_before_revision",
                     "study_spent_microcredits", "study_protected_test_disqualifications_json"))
    rejected = _encode(data.get("disqualified_rounds", [])).decode()
    for i, case in enumerate(data["cases"]):
        writer.writerow((case["id"], case["A"], case["C"], data["simulated"], data["protocol"],
                         i == 0 and data.get("recovered_first_a", False), data.get("spent_microcredits"), rejected))
    return stream.getvalue().encode("utf-8-sig")
