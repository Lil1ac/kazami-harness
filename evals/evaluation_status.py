"""将已登记的本地账本整理成一次性进度快照。绝不启动模型、评分器、导出候选或显示尚未揭盲的效果。"""

import csv
from datetime import datetime, timezone, timedelta
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent/"rsi-v1"))
import roster as r

OUTPUT = r.ROOT / "output/issue-evaluation-20261215"  # 本次评测汇总入口。
ZONE = timezone(timedelta(hours=8))  # 用户所在地北京时间。
STAGES = (("issue-abc-v2", "formal", 36, "工单三组对照", 0),
          ("rsi-v1", "dev", 18, "收尾开发", 1),
          ("rsi-v1", "formal", 504, "收尾正式", 0),
          ("rsi-v1", "ablation", 48, "同文消融", 0))  # 最后一项为续跑前已完成数。


def pr():
    """从已核对的 PR 逐次明细读取全部与本轮增量，按原日程识别前 256 个已发送的审阅。"""
    old = r.read(r.HOME.parent/"pr-review-v1/formal.json")["slots"][:256]
    archived = {v["run"] for v in old}
    with (r.ROOT/"output/pr-review-v1/trials.csv").open(encoding="utf-8-sig") as file:
        rows = list(csv.DictReader(file))
    new = [v for v in rows if v["run"] not in archived]
    r.require(len(rows)==320 and len(new)==64, "审阅续跑边界不明")

    def count(selected, suffix):
        """对 selected 的主审和复核汇总 suffix 指定的请求数或 Token。"""
        return sum(int(v[prefix+suffix] or "0") for v in selected for prefix in ("review_", "judge_"))

    result = dict(ended=len(rows), requests=count(rows,"requests"), tokens=count(rows,"tokens"), active=0, unknown=0,
                  extra=count(new,"requests"), extra_tokens=count(new,"tokens"), name="PR 主审与复核",
                  state="完成", total=320, path="../pr-review-v1/report.md")
    r.require(result["requests"]==378 and result["tokens"]==392975 and result["extra"]==74, "审阅计量变化")
    return result


def scan(dataset, stage, total, name, prior):
    """读取 dataset 指定 stage 的终态账本，仅对 total 个槽位计数，name 为展示文本，prior 为已计费历史槽位数。"""
    home = r.HOME.parent/dataset
    plan = home/(stage+".json")
    rel = "../issue-abc-v2/report.md" if dataset=="issue-abc-v2" else "../rsi-v1/"+stage+"/report.md"
    info = dict(name=name, total=total, ended=0, requests=0, tokens=0, extra=0, extra_tokens=0, unknown=0,
                active=0, state="待签发", path=rel)
    if not plan.exists():
        if stage=="ablation":
            gate = home/"ablation-gate.json"
            info["state"] = ("待判定" if not gate.exists() else "已达门槛" if r.read(gate)["execute"] else "未达门槛")
        if (home/"frozen.pause").exists():
            info["state"] = "未启动，已暂停" if stage!="ablation" else "未启动，未判定门槛"
        return info
    slots = r.read(plan)["slots"]
    r.require(len(slots)==total, "槽位上限漂移")
    for i,item in enumerate(slots):
        folder = home/"trials"/item["run"]
        path = folder/"result.json"
        if not path.exists():
            info["active"] += int((folder/"started.json").exists())
            continue
        row = r.read(path)
        r.require(all(row[k]==v for k,v in item.items()) and not row.get("simulation"), "试次重复或混入模拟")
        calls = row["wire"] + int("intake_tokens" in row)
        tokens = (row["tokens"] or 0) + row.get("intake_tokens",0)
        info["ended"] += 1
        info["requests"] += calls
        info["tokens"] += tokens
        info["unknown"] += int(not row["measured"])
        if i>=prior:
            info["extra"] += calls
            info["extra_tokens"] += tokens
    info["state"] = ("完成" if (OUTPUT / rel).exists() and info["ended"]==total else
                     "待核验" if (home/"safety.pause").exists() else
                     ("仅收尾" if info["active"] else "已暂停") if (home/"frozen.pause").exists() else
                     "待验收" if info["ended"]==total else "已签发")
    return info


def main():
    """生成总表和本轮增量；时间为快照时刻，未结束请求不计入已知合计。"""
    stats = [pr(), *(scan(*v) for v in STAGES)]
    decisions = {v.stem:r.read(v)["status"] for v in (r.HOME/"checks-frozen").glob("*.json")}
    invalid = {k for k,v in decisions.items() if v=="rejected"}
    keys, _ = r.choose(r.read(r.ORDER), invalid)
    if (r.HOME/"formal.json").exists():
        keys = list(r.read(r.HOME/"formal.json")["checks"])
    checked = sum(decisions.get(k)=="passed" for k in keys)
    now = datetime.now(ZONE).strftime("%Y-%m-%d %H:%M:%S")
    lines = ["# 模型评测进度与计量", "", f"北京时间 {now} 的本地快照。", "",
             "| 实验 | 已结束 / 上限 | 已启动待核验 | 已结束请求 | 已知 Token | 用量未齐试次 | 状态 |",
             "| --- | ---: | ---: | ---: | ---: | ---: | --- |"]
    for item in stats:
        title = item["name"] if not (OUTPUT/item["path"]).exists() else f"[{item['name']}]({item['path']})"
        lines.append(f"| {title} | {item['ended']}/{item['total']} | {item['active']} | {item['requests']:,} | "
                     f"{item['tokens']:,} | {item['unknown']} | {item['state']} |")
    all_counts = {k:sum(v[k] for v in stats) for k in ("requests","tokens","extra","extra_tokens")}
    lines += ["", f"收尾正式候选中 **{checked}/120** 题完成原版和参考解的双向预检。"
              f"累计排除 {len(invalid)} 道候选，开发题不占 120 题名额。预检不调用模型。", "",
              f"上表合计 {all_counts['requests']:,} 次已结束试次中的真实请求，{all_counts['tokens']:,} 个已知 Token。"
              f"**本次续跑新增 {all_counts['extra']:,} 次请求，{all_counts['extra_tokens']:,} 个已知 Token。**",
              "", "续跑前已有 256 次 PR 审阅、48 次根因复核和 1 次收尾开发试验。已排除先前校准、历史其他实验与模拟联调。"
              "PR 试次数按主审计，复核请求另计入用量。工单理解请求计入工单组。"
              "不可评分的已结束试次保留在计划分母和用量中，未完成请求不列入合计。服务账单金额未知，不作零费用处理。",
              "", "[回到工单评测入口](README.md)"]
    (OUTPUT/"progress.md").write_text("\n".join(lines)+"\n",encoding="utf-8",newline="\n")
    r.put(OUTPUT/"progress.json",dict(at=now,zone="Asia/Shanghai",preflight=checked,excluded=len(invalid),
                                     batches=stats,counts=all_counts),update=True)
    print([(v["name"],v["ended"],v["active"],v["state"]) for v in stats],checked,all_counts)


if __name__=="__main__":
    main()

