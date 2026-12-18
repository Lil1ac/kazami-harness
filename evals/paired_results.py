"""离线配对试验的共同统计函数。仅使用本地汇总记录，不加载工作台或连接服务。"""

from collections import Counter
from hashlib import sha256
from math import comb
from pathlib import Path
from random import Random
import csv
import json


def serialize(value):
    """将 value 规范化为 UTF-8 JSON，可比较整数键、计数器与磁盘回执。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def difference(rows, arm, control, field, seed):
    """在 rows 中按题配对计算 arm 减 control 的布尔 field 差异；seed 决定 10000 次题级重采样。

    每题每组只能有一条记录。返回完整配对数、进退题号、区间和精确双侧概率；没有配对时不编码为零。
    """
    table = {}
    for row in rows:
        if row["arm"] in {arm, control}:
            pair = table.setdefault(row["case"], {})
            if row["arm"] in pair or type(row[field]) is not bool:
                raise ValueError("重复试次或非布尔主指标")
            pair[row["arm"]] = row[field]
    shared = {k:v for k,v in sorted(table.items()) if len(v) == 2}
    plus = [k for k,v in shared.items() if v[arm] and not v[control]]
    minus = [k for k,v in shared.items() if not v[arm] and v[control]]
    n, flips = len(shared), len(plus) + len(minus)
    result = dict(contrast=f"{arm}-{control}", field=field, n=n, up=plus, down=minus,
                  both=sum(all(v.values()) for v in shared.values()), neither=sum(not any(v.values()) for v in shared.values()))
    if not n:
        return dict(**result, delta=None, ci=None, p=None)
    # 按题整对抽取，保持两组相关性。精确 McNemar 仅使用进退不一致的题。
    deltas = [int(v[arm])-int(v[control]) for v in shared.values()]
    rng = Random(seed)
    dist = sorted(sum(rng.choices(deltas, k=n)) for _ in range(10000))
    tail = sum(comb(flips, j) for j in range(min(len(plus),len(minus))+1))
    return dict(**result, delta=sum(deltas)/n, ci=[dist[249]/n,dist[9749]/n],
                p=min(1.0, 2*tail/(2**flips)))


def comparisons(rows, contrasts, metrics, seed):
    """按 contrasts 的组序对独立 rows 的 metrics 各算一次配对差；seed 固定，返回扁平记录。"""
    return [difference(rows, arm, base, field, seed) for arm,base in contrasts for field in metrics]


def paired_subset(rows, *, same_model=False):
    """从 rows 取组别齐全、均可评分的题；same_model 为真还要求每对仅一个一致的服务返回名。"""
    groups = {v["arm"] for v in rows}
    cases = {}
    for row in rows:
        cases.setdefault(row["case"], []).append(row)
    out = []
    for group in cases.values():
        if len(group) != len(groups) or not all(v["valid"] for v in group):
            continue
        models = {m for v in group for m in v["models"]}
        # 工单普通组还有一次单独的需求理解，服务端返回名也须和同题修复一致。
        models.update(v["intake_model"] for v in group if "intake_model" in v)
        if same_model and (len(models) != 1 or models == {"unknown"} or not all(v["models"] for v in group)):
            continue
        out.extend(group)
    return out


def totals(rows):
    """对 rows 汇总修复请求、额外理解请求和已知用量；缺失回执单独列数，不以零金额代替。"""
    aliases = Counter()
    for row in rows:
        aliases.update(row["models"])
        if row.get("intake_model"):
            aliases[row["intake_model"]] += 1
    return dict(trials=len(rows), wires=sum(v["wire"] for v in rows), calls=sum(v["calls"] for v in rows),
                tokens=sum(v["tokens"] or 0 for v in rows), inputs=sum(v["inputs"] for v in rows),
                outputs=sum(v["outputs"] for v in rows), intake_calls=sum("intake_tokens" in v for v in rows),
                intake_tokens=sum(v.get("intake_tokens", 0) for v in rows),
                unknown=sum(not v["measured"] for v in rows), models=dict(aliases), fee=None)


def percentage(delta):
    """将比例差 delta 转为百分点文字，None 表示无配对。"""
    return "无配对" if delta is None else f"{delta*100:+.2f}"


def format_difference(pair):
    """将单条配对结果 pair 转成 Markdown 表格后六列，保留进退、区间和精确双侧概率。"""
    if pair["n"] == 0:
        return "0 | — | — | — | — | —"
    lo,hi = map(percentage, pair["ci"])
    return (f"{pair['n']} | {len(pair['up'])} | {len(pair['down'])} | {percentage(pair['delta'])} | "
            f"[{lo}, {hi}] | {pair['p']:.4g}")


def write_bundle(output, results, rows, report):
    """在 output 发布统计 results、脱敏逐次 rows、报告 report 和校验清单，返回清单摘要。"""
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    (output/"analysis.json").write_text(json.dumps(results, ensure_ascii=False, indent=2, allow_nan=False)+"\n",
                                        encoding="utf-8", newline="\n")
    (output/"report.md").write_text(report.rstrip()+"\n", encoding="utf-8", newline="\n")
    columns = list(dict.fromkeys(k for row in rows for k in row))
    with (output/"trials.csv").open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            writer.writerow({k:serialize(v).decode() if isinstance(v, (list,dict)) else v for k,v in row.items()})
    sums = "".join(f"{sha256((output/name).read_bytes()).hexdigest()}  {name}\n"
                   for name in ("analysis.json", "trials.csv", "report.md"))
    (output/"SHA256SUMS").write_bytes(sums.encode())
    return sha256(sums.encode()).hexdigest()

