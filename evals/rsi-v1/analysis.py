"""按预登记方案对开发、正式和满足条件的消融阶段分开统计，任何输出都不改变产品策略。"""

from collections import Counter
from statistics import median
from pathlib import Path
import sys

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
import audit
import roster as r
from paired_results import comparisons, paired_subset, format_difference, totals, write_bundle

OUTPUT = r.ROOT/"output/rsi-v1"  # 不含模型全文、隐藏评分材料或连接配置。
METRICS = ("delivered", "correct", "supported", "regression_failed")  # 预登记主指标在第一位。
LABELS = {"delivered":"完整交付", "correct":"补丁通过", "supported":"交付且有公开证据",
          "regression_failed":"观察到回归失败"}  # 正差只有对前三项有利。
STAGES = {"dev":"开发试验", "formal":"正式试验", "ablation":"同文触发时机消融"}  # 分开报告，绝不合并分母。


def group_summary(rows):
    """对同组 rows 汇总试次数和具体失败来源；没有官方测试计数的补丁不推定回归通过。"""
    triggered = [v for v in rows if v["trigger"]]
    after = Counter()
    for row in triggered:
        after.update(row["after_tools"])
    result = dict(n=len(rows), valid=sum(v["valid"] for v in rows), completed=sum(v["completed"] for v in rows),
                  trigger=len(triggered), trigger_delivery=sum(v["delivered"] for v in triggered),
                  remaining=Counter(str(v["remaining"]) for v in triggered),
                  first_write=sum(bool(v["writes"]) for v in rows), after_tools=after,
                  post_write=sum(bool(v["after_tools"].get("write_file") or v["after_tools"].get("edit_file")) for v in triggered),
                  post_run=sum(bool(v["after_tools"].get("run_command")) for v in triggered),
                  entry_verified=sum(v["entry"]=="verified" for v in rows),
                  regression_observed=sum(sum(v["regression"]) > 0 for v in rows),
                  target_observed=sum(sum(v["target"]) > 0 for v in rows),
                  target_failed=sum(v["target_failed"] for v in rows),
                  elapsed_median=median(v["elapsed"] for v in rows if v["elapsed"] is not None),
                  stop=Counter(str(v["stop"]) for v in rows), grade=Counter(str(v["grade"]) for v in rows),
                  execution=Counter(v["execution"] for v in rows), usage=totals(rows))
    result.update({k:sum(v[k] for v in rows) for k in METRICS})
    return result


def by_arm(rows):
    """将 rows 按实验组汇总；空输入没有任何虚构的组别或分母。"""
    return {arm:group_summary([v for v in rows if v["arm"]==arm]) for arm in sorted({v["arm"] for v in rows})}


def stability(rows, repeats):
    """仅使用 repeats 指定的同题三轮 rows，返回分组的至少一次、三次均交付和逐题稳定性。"""
    out = {}
    for arm in sorted({v["arm"] for v in rows}):
        counts = {}
        for case in repeats:
            selected = [v for v in rows if v["arm"]==arm and v["case"]==case]
            r.require(len(selected) == 3 and {v["repeat"] for v in selected} == {0,1,2}, "稳定性复测不齐")
            counts[case] = sum(v["delivered"] for v in selected)
        out[arm] = dict(n=len(counts), any=sum(n>0 for n in counts.values()), all=sum(n==3 for n in counts.values()),
                        mixed=sum(0<n<3 for n in counts.values()), counts=counts)
    return out


def gate(first, evidence):
    """对 120 题首试 first 使用整数算术判断是否额外执行；evidence 锁定依据，输出一次性决定。"""
    summary = by_arm(first)
    r.require(set(summary)==set("ABC") and all(g["n"]==120 for g in summary.values()), "消融门槛要求完整首试")
    gain = {arm:summary["C"]["delivered"]-summary[arm]["delivered"] for arm in "AB"}
    triggered = summary["C"]["trigger"]
    decision = dict(execute=triggered>=12 and max(abs(n) for n in gain.values())>=6, gain=gain, triggered=triggered,
                    denominator=120, min_net=6, min_triggers=12, evidence=evidence)
    r.put(r.HOME/"ablation-gate.json", decision)
    return decision


def policy(rows):
    """对首试 rows 检查 C 相对 A 的预登记准入约束；没有供应商费用时不会宣布可部署。"""
    table = {}
    for row in rows:
        table.setdefault(row["case"], {})[row["arm"]] = row
    losses = []
    improvements = []
    for key, group in table.items():
        old, new = group["A"], group["C"]
        if ((old["delivered"] and not new["delivered"]) or (old["correct"] and not new["correct"])
                or (not old["regression_failed"] and new["regression_failed"])):
            losses.append(key)
        if new["trigger"] and new["delivered"] and not old["delivered"]:
            improvements.append(key)
    summary = by_arm(rows)
    a,c = summary["A"], summary["C"]
    return dict(auto_deploy=False, pair_losses=losses, triggered_gain=improvements,
                full_pairs=len(paired_subset(rows)) == len(rows), fees_known=all(v["cost"] is not None for v in rows),
                volume_ok=c["usage"]["wires"]<=a["usage"]["wires"] and c["usage"]["tokens"]<=a["usage"]["tokens"],
                point_goal=c["delivered"]-a["delivered"]>=6 and c["correct"]>=a["correct"])


def aggregate(stage, rows, proof):
    """将已核验的 rows 按 stage 和计量 proof 汇总。发布首试、附加复测和敏感性子集，分母不相加。"""
    first = [v for v in rows if not v["repeat"]]
    extra = [v for v in rows if v["repeat"]]
    contrasts = ["ED"] if stage == "ablation" else ["CA","BA","CB"]
    groups = dict(all=first, scorable=paired_subset(first), same_model=paired_subset(first,same_model=True),
                  without_django=[v for v in first if v["repo"] != "django/django"])
    for key in ("repo", "tier"):
        for label in sorted({v[key] for v in first}):
            groups[key+"/"+label] = [v for v in first if v[key]==label]
    subsets = {}
    for name, selected in groups.items():
        subsets[name] = dict(arms=by_arm(selected), contrasts=comparisons(selected, contrasts, METRICS, r.SEED))
    result = dict(audit=proof, first=subsets["all"], subsets={k:v for k,v in subsets.items() if k!="all"},
                  repeated=by_arm(extra), all_by_arm=by_arm(rows))
    if stage == "formal":
        repeats = r.read(r.HOME/"formal.json")["repeats"]
        r.require(len(repeats)==24 and len(extra)==144, "附加复测数量不符")
        result.update(stability=stability(rows, repeats), policy=policy(first), gate=gate(first, proof["evidence"]))
    return result


def describe(stage, report):
    """按 stage 生成中文报告，report 中补丁、交付、公开检查、触发和费用各自统计。"""
    proof, first = report["audit"], report["first"]
    arms, pairs = first["arms"], first["contrasts"]
    headline = pairs[0]
    title = f"# Kazami 收尾提示{STAGES[stage]}"
    lines = [title, ""]
    if stage == "dev":
        lines.append("开发题只确认流程、隔离、提示时机与用量。题目已有历史曝光，不合并到正式比较。")
    elif stage == "formal":
        lines.append("主比较为 C 减 A 的首试完整交付率。B 和其他指标作探索分析。")
        low,high = headline["ci"]
        lines.append("配对区间包含零，未观察到稳定方向。" if low<=0<=high else
                     ("配对区间整体大于零。" if low>0 else "配对区间整体小于零。"))
    else:
        lines.append("D 与 E 共用同一个中性提示，分别在首次写入后和剩余 1 至 5 次工具调用时触发。题目独立于原始三组。")
    if stage != "ablation":
        lines.append("A 不注入额外建议。B 在首次写入成功后的下一次执行请求注入。C 在已有成功写入、只剩 1 至 5 次工具调用时注入。")
    lines += ["", "## 首试", "", "| 组别 | 可评分 | 补丁通过 | 完整交付 | 交付且有公开证据 | 已观察回归失败 / 有回归计数 | 提示实际触发 | 执行中位秒数 |",
              "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for arm,g in arms.items():
        n = g["n"]
        lines.append(f"| {arm} | {g['valid']}/{n} | {g['correct']}/{n} | {g['delivered']}/{n} | {g['supported']}/{n} | "
                     f"{g['regression_failed']}/{g['regression_observed']} | {g['trigger']}/{n} | {g['elapsed_median']:.1f} |")
    lines += ["", "完整交付要求独立评分通过、执行器正常完成、环境清理有回执。公开证据还要求最终补丁与通过的验证入口相符。"
              "没有运行回归的空补丁或提前终止记录不推定回归通过。", "",
              "| 比较 | 指标 | 配对 | 进 | 退 | 差值（百分点） | 95% 区间 | 双侧 p |",
              "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for pair in pairs:
        lines.append(f"| {pair['contrast']} | {LABELS[pair['field']]} | {format_difference(pair)} |")
    lines += ["", "按题整对重采样 10,000 次，双侧精确 McNemar 检验。回归失败的正差表示观察到更多失败。"
              "逐题进退清单及全部探索性比较见 [统计原件](analysis.json)。", "",
              "## 主比较的分组核对", "", "| 子集 | 配对 | 进 | 退 | 交付差（百分点） | 95% 区间 | 双侧 p |",
              "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for name, subset in report["subsets"].items():
        label = {"same_model":"同一返回模型名", "scorable":"完整可评分", "without_django":"去 Django"}.get(name, name)
        lines.append(f"| {label} | {format_difference(subset['contrasts'][0])} |")
    lines += ["", "## 触发后的行为", "",
              "| 组别 | 触发 | 后续执行命令 | 后续尝试写入 | 触发后完成交付 |", "| --- | ---: | ---: | ---: | ---: |"]
    for arm,g in arms.items():
        lines.append(f"| {arm} | {g['trigger']} | {g['post_run']} | {g['post_write']} | {g['trigger_delivery']} |")
    lines += ["", "按已发出的请求核验触发时机，计入该请求及后续产生的工具调用。触发由模型自身轨迹决定，该子集不能用于推断因果。"]
    if stage == "formal":
        lines += ["", "## 稳定性与消融", "", "24 道预选题的首试加两轮复测。首试主指标的分母仍为每组 120 题。", "",
                  "| 组别 | 至少一次交付 | 三次全部交付 | 结果有变动 |", "| --- | ---: | ---: | ---: |"]
        for arm,g in report["stability"].items():
            lines.append(f"| {arm} | {g['any']}/24 | {g['all']}/24 | {g['mixed']}/24 |")
        gate_info, policy_info = report["gate"], report["policy"]
        lines += ["", f"C 对 A 的首试净增为 {gate_info['gain']['A']:+d} 题，C 对 B 为 {gate_info['gain']['B']:+d} 题。"
                  f"C 实际触发 {gate_info['triggered']} 题。阈值为任一差值绝对值至少 6 题并且触发至少 12 题。",
                  "已达到追加 48 次同文消融的条件。" if gate_info["execute"] else "未达到条件，未发起消融。",
                  "", f"C 相对 A 有 {len(policy_info['pair_losses'])} 题发生交付、正确性或回归退化，"
                  f"{len(policy_info['triggered_gain'])} 题触发后出现新增交付。没有自动部署，默认策略保持不变。"]
    lines += ["", "## 请求与用量", "", "| 批次 | 组 | 试次 | 真实请求 | 已知输入 | 已知输出 | 已知 Token | 用量未齐试次 |",
              "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for label, rows in (("首试",arms), ("附加复测",report["repeated"])):
        for arm,g in rows.items():
            use = g["usage"]
            lines.append(f"| {label} | {arm} | {g['n']} | {use['wires']:,} | {use['inputs']:,} | {use['outputs']:,} | "
                         f"{use['tokens']:,} | {use['unknown']} |")
    usage = proof["usage"]
    lines += ["", f"共 {proof['slots']} 次试验、{usage['wires']:,} 次请求、{usage['tokens']:,} 个已知 Token。"
              f"响应模型名及次数为 {usage['models']}。服务别名为 ecnu-plus，未获得可核实的货币账单，不将费用记为零。",
              "", "[逐次证据摘要](trials.csv) · [分析数据](analysis.json) · [校验清单](SHA256SUMS)"]
    return "\n".join(lines)


if __name__ == "__main__":
    stage = sys.argv[1]
    rows, evidence = audit.audit(stage)
    result = aggregate(stage, rows, evidence)
    checksum = write_bundle(OUTPUT/stage, result, rows, describe(stage,result))
    print(stage, evidence["slots"], evidence["usage"], checksum, result.get("gate"))

