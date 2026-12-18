"""从冻结批次生成当前上下文策略相对关闭压缩的同题评测报告。"""

from pathlib import Path
import runpy

analysis = runpy.run_path(str(Path(__file__).with_name("analyze.py")))
OUT, old = analysis["OUT"], analysis["old"]


def render() -> None:
    """从快照逐题比较 off 和 scoped，输出报告及简历表述；仅读取评测记录，不发模型请求。"""
    analysis["analyze"]()
    data = old.read_json(OUT / "analysis.json")
    initial = data["initial"]["all"]
    baseline, current = initial["off"], initial["scoped"]
    assert baseline["n"] == current["n"]
    size_drop = 100 * (1 - current["bytes"] / baseline["bytes"])
    replay = (f"{current['n']} 道题从相同历史开始，首轮输入总字节减少 **{size_drop:.2f}%**，"
              f"首轮超限从 **{baseline['limit_rejects']} 题降至 {current['limit_rejects']} 题**。")
    report = ["# 当前上下文策略与关闭压缩的同题对照", "",
              "**对照条件**　同一 Agent、同一模型、同一段任务历史，基线关闭上下文压缩，当前策略启用混合压缩和子任务折叠。",
              "", replay]
    rows = data.get("trials", [])
    usable = {(r["case"], r["arm"]): r for r in rows if r["arm"] in {"off", "scoped"} and analysis["valid"](r)}
    paired_cases = sorted(case for case, arm in usable if arm == "off" and (case, "scoped") in usable)
    n = len(paired_cases)
    wording = (f"结合混合压缩与子任务折叠，归档长日志，支持按引用回读原文。在 6 个开源仓库的 {current['n']} 道维护题上回放相同历史，"
               f"相比关闭压缩，首轮输入总字节减少 {size_drop:.2f}%，首轮输入超限的题数从 "
               f"{baseline['limit_rejects']} 道降至 {current['limit_rejects']} 道。")
    report += ["", "## 简历表述", "", "**长上下文管理**　" + wording]
    outcomes = {}
    if n:
        report += ["", "## 真实模型续跑（小样本观察）", "",
                   f"两种设置都有有效结果的题共 {n} 道，每题每种设置运行一次。这组数据只描述已完成的配对题，交付率增益仍需更大样本验证。", "",
                   "| 指标 | 关闭压缩 | 当前策略 | 观察到的提升 |", "|---|---:|---:|---:|"]
        for key, title in (("delivered", "完整交付率"), ("patch_passed", "补丁测试通过率")):
            before = sum(usable[c, "off"][key] for c in paired_cases)
            after = sum(usable[c, "scoped"][key] for c in paired_cases)
            outcomes[key] = (before, after)
            delta = (after - before) / n * 100
            report.append(f"| {title} | {before}/{n}（{before/n:.2%}） | {after}/{n}（{after/n:.2%}） | {delta:+.2f} 个百分点 |")
        d0, d1 = outcomes["delivered"]
        p0, p1 = outcomes["patch_passed"]
        report += ["", "## 面试话术", "",
                   f"> 我把关闭压缩作为基线。回放 6 个开源仓库的 {current['n']} 道维护题，当前策略让首轮输入总字节减少了 "
                   f"{size_drop:.2f}%。再从相同历史续跑，在 {n} 道可配对题上，有 {p1} 道的补丁通过独立测试，基线是 {p0} 道。"
                   f"再要求 Agent 正常结束并交付答案，当前策略完成了 {d1} 道，基线完成了 {d0} 道。"]
    report += ["", "## 评测设计与复核", "",
               "题单来自 Click、CPython、Jinja、Marshmallow、pytest、Rich，按输入压力分成低压、临界和超限三档，每个仓库每档两题。"
               "使用同一 ECNU ecnu-max 别名，关闭思考，输入上限 256 KiB，每次任务最多 20 轮、40 次工具调用、300 秒。各组运行顺序交错，使用独立的源码副本。",
               "", f"**首轮输入**　对固定历史组装第一次请求，统计消息和工具声明的 UTF-8 字节，包含被门禁拦下的拟请求。"
               f"关闭压缩时合计 {baseline['bytes']:,} 字节，启用当前策略后为 {current['bytes']:,} 字节。[冻结协议](protocol.json) · [首轮记录](preflight.json)"]
    evidence_file = OUT / "evidence.json"
    if evidence_file.is_file():
        checked = [r for r in old.read_json(evidence_file) if r["arm"] == "scoped"]
        resolved = sum(all(a["resolved"] for a in r["evidence"]) for r in checked)
        report += ["", f"**证据保留**　当前策略下，{resolved}/{len(checked)} 道题的预登记证据可以直接定位或按引用读回。[逐题核验](evidence.json)"]
    if n:
        report += ["", "**评分与分母**　补丁通过指候选代码通过固定无网络 Docker 镜像中的独立测试。完整交付另要求有代码变更、给出最终答复、正常结束并完成清理。"
                   "保留输入超限与轮次耗尽的任务失败。任一侧发生服务故障、用量不完整，或该侧尚未执行时，该题不进入配对分母。",
                   "", "**配对结果**　比较同一题在两种设置下的得失。", ""]
        for title, table in (("完整交付", "paired"), ("补丁通过", "paired_patch")):
            pair = data[table]["off_scoped"]
            assert pair["pairs"] == n
            report.append(f"- {title}：当前策略独赢 {len(pair['wins'])} 道，独输 {len(pair['losses'])} 道，持平 {pair['ties']} 道。"
                          f"双侧精确 McNemar 检验 p={pair['exact_mcnemar_p']:.5g}，按仓库翻转的敏感性分析 p={pair['cluster_signflip_p']:.5g}。")
        wins = data["paired"]["off_scoped"]["wins"]
        if wins:
            case = wins[0]
            report += ["", f"**逐题样例**　{case} 在关闭压缩时以 `{usable[case,'off']['stop']}` 结束，"
                       f"启用当前策略时以 `{usable[case,'scoped']['stop']}` 结束，补丁通过测试并完整交付。"
                       f"[关闭压缩的评分](live/{case}/A/score.json) · [当前策略的评分](live/{case}/C/score.json)"]
        report += ["", f"**适用范围**　交付与补丁数字是这 {n} 道共同可评分题上的观察值。每题只跑一轮对照，且部分题因链路故障或预算门槛缺失。"
                   "简历保留题数与分母，方便复核。[配对统计与全部试次](analysis.json)"]
    if (OUT / "live.json").is_file():
        ledger = old.read_json(OUT / "live.json")
        budget = ledger["budget"]
        previous = old.read_json(OUT.parent / "prior-cost-only.json")
        remaining = (budget["limit_microcredits"] - budget["known_microcredits"] - budget["reserved_microcredits"]) / 1e6
        report += ["", "## 批次记录", "",
                   f"原实验全部条件合计已封账 {len(rows)}/108 次。关闭压缩执行 {sum(r['arm']=='off' for r in rows)} 次，"
                   f"当前策略执行 {sum(r['arm']=='scoped' for r in rows)} 次。"]
        if data["state"] == "batch_cost_limit":
            report += ["", f"停机时两批共用额度还剩 {remaining:,.2f} credits，下一次请求需预留 {budget['reservation_microcredits']/1e6:,.4f} credits。"
                       f"此前批次占用 {(previous['known_microcredits']+previous['reserved_microcredits'])/1e6:,.2f} credits，"
                       f"本批已回传用量按峰价估算 {data['known_credits']:,.2f}，未知费用预留 {data['reserved_credits']:,.2f}。"]
        report += ["", "[逐请求账本](live.json) · [盲测校准](grader-checks.json)"]
        if (OUT / "verification.json").is_file():
            report[-1] += " · [结案核验](verification.json)"
    (OUT / "report.md").write_text("\n".join(report) + "\n", encoding="utf-8")


if __name__ == "__main__":
    render()
