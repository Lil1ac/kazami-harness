"""审阅效果的两段评分。只用已冻结的坐标找候选边，未确认的语义关系不计入正误。"""

from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from agent_harness.schemas import DataModel


class Span(DataModel):
    """一段人工标注或审阅意见，坐标以 Git 文件内容为准。"""

    path: str = Field(min_length=1, max_length=400)  # 仓库内相对路径，区分大小写；不用于直接读文件。
    side: Literal["before", "after"]  # 改动前或候选侧，删除行不能命中新侧。
    start: int = Field(ge=1, le=10**7)  # 1 起算，包含本行。
    end: int = Field(ge=1, le=10**7)  # 包含尾行；单个区间至多 80 行。
    text: str = Field(min_length=1, max_length=1600)  # 人工确认的根因或审阅者的具体问题。

    @model_validator(mode="after")
    def validate_span(self):
        """返回有界且非空的区间；不允许整文件笼统命中或只写空白。"""
        if not self.path.strip() or not self.text.strip() or not 0 <= self.end - self.start < 80:
            raise ValueError("请填写具体根因，起止行须在连续 80 行以内。")
        return self


class Gold(DataModel):
    """从维护者已核对的行为题建立不可变审阅样本。"""

    case_id: UUID = Field(strict=False)  # 精确题目而非可能被修订的题族。
    revision: str = Field(max_length=100)  # 用户标注时看到的材料指纹。
    reviewed: bool  # 显式确认标注完整，空数组由此表示无缺陷样本。
    defects: list[Span] = Field(max_length=24)  # 一条对应一个应当指出的问题，顺序即本样本内部编号。


class ScoreRequest(DataModel):
    """导入意见或独立生成意见；只要涉及模型就需要本次明确确认。"""

    request_id: UUID = Field(strict=False)  # 同一请求只允许一次付费尝试。
    findings: list[Span] | None = Field(default=None, max_length=30)  # None 表示调用审阅者，空数组表示已审阅且无意见。
    policy: Literal["baseline", "active"] = "active"  # 模型独立审阅时选项目当前策略或显式基础版本。
    judge: bool = False  # 是否对位置重叠的意见使用独立语义复核。
    confirmed: bool = False  # 用户知悉将发送脱敏材料且可能产生费用。


class Findings(DataModel):
    """不允许审阅模型自报分数，独立调用仅接收意见列表。"""

    findings: list[Span] = Field(max_length=30)  # 允许空结果，结构不符不得当作无意见。


class Verdict(DataModel):
    """Judge 对唯一候选配对的解释，禁止其修改位置或范围。"""

    pair: int = Field(ge=0)  # 宿主枚举的配对序号，从零起算。
    verdict: Literal["same", "different", "unknown"]  # 相同根因、不同根因、证据不足。
    reason: str = Field(min_length=1, max_length=600)  # 判定依据，供人工复核。


class Judgments(DataModel):
    """一批独立判定，超过上限转人工，避免隐式分批增加费用。"""

    verdicts: list[Verdict] = Field(max_length=64)  # 每条候选关系必须且只能回应一次。


def overlaps(defects: list[dict], findings: list[dict]) -> list[tuple[int, int]]:
    """从 findings 和 defects 取同文件、同侧的闭区间交集，排除越界意见，两个编号均从零起算。"""
    return [
        (i, j) for i, item in enumerate(findings) for j, label in enumerate(defects)
        if item.get("valid_position", True) and item["path"] == label["path"] and item["side"] == label["side"]
        and item["start"] <= label["end"] and label["start"] <= item["end"]
    ]


def matching(edges: list[tuple[int, int]]) -> dict[int, int]:
    """对 edges 作确定性最大二分匹配，返回缺陷到意见的单射，避免贪心选错或重复计分。"""
    choices = {}
    for finding, defect in edges:
        choices.setdefault(finding, []).append(defect)
    taken = {}

    def place(index: int, seen: set[int]) -> bool:
        """为意见 index 寻找增广路径，seen 为本次已访问缺陷；找到时更新占位并返回真。"""
        for target in choices[index]:
            if target in seen:
                continue
            seen.add(target)
            if target not in taken or place(taken[target], seen):
                taken[target] = index
                return True
        return False

    for finding in choices:
        place(finding, set())
    return taken


def unresolved(edges: list[tuple[int, int]], hits: dict[int, int]) -> tuple[set[int], set[int]]:
    """在未排除的关联 edges 中，找出可能通过重新配对增加命中的意见和缺陷编号。

    hits 已是明确同因的最大匹配。从未占用的意见出发，沿候选边到缺陷，遇到已命中的缺陷
    就转向占用它的意见。若能到达未命中缺陷，路径上至少有一次未决判断，两个端点都需等待。
    """
    choices: dict[int, list[int]] = {}  # 只沿未被当前匹配使用的边从意见走向缺陷。
    for finding, defect in edges:
        if hits.get(defect) != finding:
            choices.setdefault(finding, []).append(defect)
    pending_f, pending_d = set(), set()
    for start in set(choices).difference(hits.values()):
        todo, visited = [start], {start}
        while todo:
            for target in choices.get(todo.pop(), ()):
                if target not in hits:
                    pending_f.add(start)
                    pending_d.add(target)
                elif hits[target] not in visited:
                    visited.add(hits[target])
                    todo.append(hits[target])
    return pending_f, pending_d


def score(defects: list[dict], findings: list[dict], verdicts: dict[tuple[int, int], str]) -> dict:
    """依据位置及 verdicts 统计去重命中、误报、漏报与待复核项，并返回每条意见和标注的判定。

    defects 为人工确认的完整标签，findings 是独立输出。已命中根因的多余意见作为重复误报，
    缺少结论时还需考虑已有匹配可以调整的情况，避免提前给出错误归因。
    """
    edges = overlaps(defects, findings)
    hits = matching([pair for pair in edges if verdicts.get(pair) == "same"])
    used = {index: target for target, index in hits.items()}
    pending_f, pending_d = unresolved([pair for pair in edges if verdicts.get(pair) != "different"], hits)
    return {
        "metrics": dict(
            defects=len(defects), findings=len(findings), location_hits=len(matching(edges)), root_hits=len(hits),
            false_positives=len(findings) - len(used) - len(pending_f),
            false_negatives=len(defects) - len(hits) - len(pending_d),
            pending_findings=len(pending_f), pending_defects=len(pending_d),
        ),
        "findings": [dict(f, result="hit" if i in used else "pending" if i in pending_f else "false_positive",
                          defect=used.get(i)) for i, f in enumerate(findings)],
        "defects": [dict(d, result="hit" if j in hits else "pending" if j in pending_d else "false_negative",
                         finding=hits.get(j)) for j, d in enumerate(defects)],
    }
