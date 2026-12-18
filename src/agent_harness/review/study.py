"""独立审阅练习使用服务端隐藏标注。开发样本不进入真人收益结论。"""

import json
from typing import Literal
from uuid import UUID, uuid4

from pydantic import Field

from agent_harness.schemas import DataModel
from agent_harness.work.tasks import TaskError, encode, now

# 六种固定开发样本共用可观察要求，等价实现按行为和约束打分，不匹配参考补丁字节。
CASES = (
    ("完整修复", "approve", "value is None", "value is None", "", "2 passed", "两条路径均仅在 None 时回退。"),
    ("部分修复", "partial", "value is None", "not value", "", "1 passed, readonly(0) failed", "只读分支仍将 0 当空值。"),
    ("遗漏边界", "edge", "value is None or value == 0", "value is None", "", "2 passed (None, 5)", "测试缺少 0，编辑态会丢失 0。"),
    ("违反约束", "contract", "value is None", "value is None", "rename", "2 passed (positional)", "检查已有关键字参数调用是否仍有效。"),
    ("等价修复", "approve", "type(value) is type(None)", "value is None", "", "2 passed", "判断方式不同，None 和 0 的行为满足要求。"),
    ("夹带无关改动", "unrelated", "value is None", "value is None", "extra", "2 passed", "日志设置不属于本次需求。"),
)


class Judgment(DataModel):
    """用户在隐藏答案时提交的单份判断。"""

    decision: Literal["approve", "partial", "edge", "contract", "unrelated"]  # 最主要的问题或批准。
    files: list[str] = Field(max_length=10)  # 按预测相关性排列的文件，取前三项计分。
    symbols: list[str] = Field(max_length=10)  # 对应相关函数或类。
    cause: str = Field(min_length=1, max_length=1200)  # 人工判断依据，评审后标注。
    active_ms: int = Field(ge=1, le=86400000)  # 页面聚焦且处于审阅状态的时间。
    opened: int = Field(ge=0, le=100000)  # 主动展开文件次数。
    questions: int = Field(ge=0, le=10000)  # 人工补问次数。
    repairs: int = Field(ge=0, le=10000)  # 人工记录的返修轮数。
    interventions: int = Field(ge=0, le=10000)  # 人工接管次数。


class Annotation(DataModel):
    """复核者对已提交判断的补充标注；缺项不当成错误或正确。"""

    cause_correct: bool  # 判断是否正确解释根因。
    evidence_total: int = Field(ge=0, le=100)  # 实际检查的引用数。
    evidence_valid: int = Field(ge=0, le=100)  # 真实支持结论的引用数。
    useful: bool | None = None  # 没有提出意见时不计算有用率。


def sample(index: int, arm: str) -> dict:
    """返回 index 案例的 arm 视图，原始差异与测试始终相同，不含答案标签。"""
    _, _, edit, read, variant, tests, hint = CASES[index]
    blocks = []
    for name, expr in (("edit", edit), ("readonly", read)):
        arg = "item" if variant == "rename" and name == "edit" else "value"
        before = f"def {name}(value): return '-' if not value else value"
        after = f"def {name}({arg}): return '-' if {expr.replace('value', arg)} else {arg}"
        if before != after:
            blocks.append({"file": name + ".py", "diff": "-" + before + "\n+" + after,
                           "intent": ("编辑态" if name == "edit" else "只读态") if arm == "B" else None})
    if variant == "extra":
        blocks.append({"file": "logging.py", "diff": "-LEVEL = 'INFO'\n+LEVEL = 'DEBUG'", "intent": "未归组" if arm == "B" else None})
    return {"arm": arm, "blocks": blocks, "tests": tests, "hint": hint if arm == "B" else None,
            "prompt": "编辑态与只读态都要保留数字 0，仅 None 返回短横线。保持公开函数签名，禁止改动其他设置。",
            "baseline": "edit(value) 与 readonly(value) 原先都用 not value 判断缺失，输入 0 时错误地显示短横线。"}


def ratio(n, d):
    """按 n 个命中和 d 个样本返回比率，分母为零时保持缺失。"""
    return round(n / d, 4) if d else None


def report(rows: list) -> dict:
    """汇总 rows 每组的有分母指标，未做人工标注的部分明确为空。"""
    result = {}
    for arm in ("A", "B"):
        items = [r for r in rows if r["arm"] == arm and "response" in r]
        approved = [r for r in items if r["expected"] == "approve"]
        bad = [r for r in items if r["expected"] != "approve"]
        notes = [r["annotation"] for r in items if "annotation" in r]
        useful = [a["useful"] for a in notes if a["useful"] is not None]
        result[arm] = dict(count=len(items), valid_candidates=len(approved), flawed_candidates=len(bad),
            active_ms=sum(r["response"]["active_ms"] for r in items),
            **{k: sum(r["response"][k] for r in items) for k in ("opened", "questions", "repairs", "interventions")},
            file_hit=ratio(sum(bool(r["hit"]) for r in items), len(items)),
            recall_at_3=ratio(sum(r["hit"] for r in items), 2 * len(items)),
            symbol_precision=ratio(sum(r["symbols_hit"] for r in items), sum(len(set(r["response"]["symbols"])) for r in items)),
            cause_accuracy=ratio(sum(a["cause_correct"] for a in notes), len(notes)),
            evidence_precision=ratio(sum(a["evidence_valid"] for a in notes), sum(a["evidence_total"] for a in notes)),
            defect_recall=ratio(sum(r["correct"] for r in bad), len(bad)),
            false_positive=ratio(sum(not r["correct"] for r in approved), len(approved)),
            useful_rate=ratio(sum(useful), len(useful)), wrong_approvals=sum(r["response"]["decision"] == "approve" for r in bad),
            wrong_approval_rate=ratio(sum(r["response"]["decision"] == "approve" for r in bad), len(bad)),
            annotated=len(notes), model_calls=0, cost=0)
    return result


def install_study(app, manager):
    """将练习接口挂在 app 下，借助 manager 的本地数据目录保存计时与复核记录。"""
    store = manager.management.store
    path = "/api/issue-study"

    @app.post(path)
    def start() -> dict:
        """交替安排两组顺序，复用未提交题目；发送题面时才开始客户端计时。"""
        with store.transaction() as db:
            rows = [json.loads(r[0]) for r in db.execute("SELECT body FROM issue_study ORDER BY rowid")]
            if rows and "response" not in rows[-1]:
                item = rows[-1]
            else:
                count = len(rows)
                item = {"id": str(uuid4()), "index": (count * 5 + 2) % len(CASES), "at": now(),
                        "arm": "AB"[(count + count // len(CASES)) % 2]}
                db.execute("INSERT INTO issue_study VALUES (?,?)", (item["id"], encode(item)))
        return {**sample(item["index"], item["arm"]), "id": item["id"]}

    @app.post(path + "/{identifier}")
    def judge(identifier: UUID, body: Judgment) -> dict:
        """一次性提交 identifier 的 body；按行为标签和真实位置评分后才公布答案。"""
        with store.transaction() as db:
            row = db.execute("SELECT body FROM issue_study WHERE id=?", (str(identifier),)).fetchone()
            if not row or "response" in (item := json.loads(row[0])):
                raise TaskError("study_missing", "题目不存在或已提交。")
            title, expected, *_, reason = CASES[item["index"]]
            item.update(title=title, expected=expected, reason=reason, correct=expected == body.decision,
                        hit=len(set(dict.fromkeys(body.files[:3])) & {"edit.py", "readonly.py"}),
                        symbols_hit=len(set(body.symbols) & {"edit", "readonly"}), response=body.model_dump())
            db.execute("UPDATE issue_study SET body=? WHERE id=?", (encode(item), str(identifier)))
        return item

    @app.put(path + "/{identifier}/annotation")
    def annotate(identifier: UUID, body: Annotation) -> dict:
        """校验 body 的计数后记录 identifier 的人工定性复核。"""
        with store.transaction() as db:
            row = db.execute("SELECT body FROM issue_study WHERE id=?", (str(identifier),)).fetchone()
            if not row or "response" not in (item := json.loads(row[0])) or body.evidence_valid > body.evidence_total:
                raise TaskError("study_invalid", "请先提交答案，且有效证据数不可超过引用总数。")
            item["annotation"] = body.model_dump()
            db.execute("UPDATE issue_study SET body=? WHERE id=?", (encode(item), str(identifier)))
        return item

    @app.get(path)
    def results() -> dict:
        """导出已提交原始判断和分组汇总，不推断正式样本的人工收益。"""
        with store.transaction() as db:
            rows = [json.loads(r[0]) for r in db.execute("SELECT body FROM issue_study WHERE json_type(body,'$.response') IS NOT NULL")]
        return {"scope": "开发练习 · 固定提示 · 非正式评测", "groups": report(rows), "rows": rows}
