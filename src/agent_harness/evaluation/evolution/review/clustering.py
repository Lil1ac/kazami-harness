"""只从确定的审阅关系归纳失败。生成器不接触源码、原始意见、人工标签与题目标识。"""

from collections import defaultdict
import re

from ...review_scoring import overlaps
from ..state import winner

TOPICS = {
    "边界输入": r"边界|为空|空值|负数|越界|上限|下限|bound|empty|null|none|zero",
    "状态一致性": r"状态|竞态|并发|重试|重复请求|事务|幂等|race|state|retry",
    "异常处理": r"异常|报错|中断|清理|释放|失败|exception|error|fail",
    "样例硬编码": r"硬编码|特判|常量|hardcod",
    "回归风险": r"回归|原有|旧版|兼容|regress",
}  # 只向提议模型披露分类词，不拼接自由文本。


def signals(report):
    """从已评分 report 的一对一配对提取错误类型和涉及的代码结构，未决关系不归入正误。"""
    labels, findings = report["defects"], report["findings"]
    result = []

    def add(reason, row):
        """为 row 记录 reason 与脱敏特征，保留行区间规模及新旧侧供分组。"""
        topic = next((name for name, regex in TOPICS.items() if re.search(regex, row["text"], re.I)), "需求与逻辑")
        size = "单行" if row["start"] == row["end"] else "跨行"
        result.append(dict(reason=reason, topic=topic, location=row["side"] + "/" + size))

    for label in labels:
        if label["result"] == "false_negative":
            add("漏报", label)
    if labels and not findings:
        add("错误放行", labels[0])
    if not labels and findings:
        add("无缺陷样本误报", findings[0])
    edges = {i for i, _ in overlaps(labels, findings)}
    same = {v["finding"] for v in report["decisions"] if v["verdict"] == "same"}
    wrong = {v["finding"] for v in report["decisions"] if v["verdict"] == "different"}
    for index, finding in enumerate(findings):
        if finding["result"] != "false_positive":
            continue
        add("误报", finding)
        if not finding["valid_position"]:
            add("定位越界", finding)
        elif index in same:
            add("重复报告", finding)
        elif index in wrong:
            add("根因错误", finding)
        elif labels and index not in edges:
            add("位置未命中", finding)
    return result


def record(report, family):
    """按 family 合并题族时使用 report 的匿名特征和定量结果，来源仅限开发分区。"""
    m = report["metrics"]
    return dict(family=family, signals=signals(report), hits=m["root_hits"], missed=m["false_negatives"],
                extra=m["false_positives"], clean=not m["defects"])


def profile(records):
    """按 records 内的结局、主题和代码侧聚类，按独立题族排序，重复运行不增加覆盖数。"""
    groups = defaultdict(set)
    families = set()
    for row in records:
        families.add(row["family"])
        for signal in row["signals"]:
            groups[signal["reason"], signal["topic"], signal["location"]].add(row["family"])
    clusters = [dict(reason=k[0], topic=k[1], location=k[2], families=len(v)) for k, v in groups.items()]
    # 先按独立题族数降序，同频的失败类型按名称排序。
    return dict(families=len(families), clusters=sorted(clusters, key=lambda g: (-g["families"], g["reason"])))


def proposal_inputs(item, records, analysis):
    """为 item 构造白名单输入，按题族选 records 的正反例和 analysis 统计，严格排除独立验收材料。"""
    recent = []
    for row in item["rounds"][-3:]:
        result = row.get("comparison")
        # 名称和假设仅供人工阅读，后续提议只能看到通过词表校验的动作。
        previous = row["proposal"]["strategy"] if row["proposal"] else None
        recent.append(dict(previous=previous, status=row["status"], reason=row["reason"],
                           totals=result["totals"] if result else None))
    samples = []
    seen = set()
    for entry in reversed(records):
        failed = bool(entry["signals"])
        key = entry["family"], failed
        if key in seen or sum(kind == failed for _, kind in seen) >= (10 if failed else 4):
            continue
        seen.add(key)
        samples.append(dict(observations=entry["signals"][:5], clean=entry["clean"], hits=entry["hits"],
                            missed=entry["missed"], extra=entry["extra"]))
    return dict(parent=winner(item, "review"), previous=recent, clusters=analysis["clusters"][:16], examples=samples)
