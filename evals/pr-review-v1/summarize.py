"""核对已封卷 PR 审阅和校准计量，按原工单聚类发布不含代码、密钥或审阅正文的结果。"""

from collections import Counter, defaultdict
import csv
from hashlib import sha256
import json
from pathlib import Path
import random
import statistics

ROOT = Path(__file__).resolve().parents[2]  # 项目根，读取原始实验归档。
RAW = ROOT / ".runtime/pr-review-v1"  # 本机逐项回执和原始标签。
OUT = ROOT / "output/pr-review-v1"  # 只输出汇总、候选编号和脱敏统计。
SEED = 20261215  # 仅用于题族重采样，固定后可复算。


def load(file, digest=None):
    """读入 JSON 文件 file，指定 digest 时验证冻结 SHA256，不匹配则停止。"""
    raw = file.read_bytes()
    if digest and sha256(raw).hexdigest() != digest:
        raise ValueError("原件已改变：" + file.name)
    return json.loads(raw)


def require(cond):
    """cond 为计量或样本一致性约束，未满足时阻止发布。"""
    if not cond:
        raise ValueError("正式样本身份、回执或计量不可核对")


def rows(stage):
    """从已核验的 stage 生成候选和关系级记录，同步核对请求摘要与原有两次未发送尝试。"""
    receipt = load(RAW / f"{stage}-verified.json")
    plan = load(RAW / f"{stage}.json", receipt["sha"])
    require(receipt["sha"] == load(Path(__file__).parent / f"{stage}-seal.json")["sha"])
    original = {r["run"]: r for r in load(RAW / "recovery/prewire-20261215/evidence.json")}
    results, calibration = [], []
    for s in plan["slots"]:
        path = RAW / "trials" / s["run"]
        record = load(path / "result.json", receipt["results"][s["run"]])
        require(s == record["slot"])
        ref = plan["refs"][s["key"]]
        sample = load(RAW / "cases" / (s["key"] + ".json"), ref["sha"])
        require(len(sample["defects"]) <= 1)
        row = dict(arm=s["arm"], repeat=s["repeat"]+1, family=ref["family"], kind=ref["kind"],
                   candidate=s["key"], run=s["run"], positive=int(bool(sample["defects"])),
                   untransmitted_before=int(s["run"] in original))
        for phase in ("review", "judge"):
            response = record[phase]
            fmt = "absent"
            if response:
                acc = response["account"]
                lines = (path / phase / "requests.jsonl").read_bytes()
                require(acc["ledger"] == sha256(lines).hexdigest() and acc["complete"])
                fmt = next((e["format"] for e in map(json.loads, lines.splitlines()) if "format" in e), "missing")
                if phase == "review" and s["run"] in original:
                    require(acc["sha"] == original[s["run"]]["request"])
            row[phase+"_format"] = fmt
            row[phase+"_requests"] = int(bool(response))
            row[phase+"_error"] = int(bool(response and response["error"]))
            row[phase+"_tokens"] = response["account"]["usage"]["total_tokens"] if response else 0
            row[phase+"_seconds"] = response["account"]["seconds"] if response else 0
        if stage == "calibrate":
            mapped = {(v["finding"], v["defect"]):v["verdict"] for v in (record["judge"]["data"] or [])}
            for i, gold in enumerate(sample["calibration"]):
                calibration.append((gold["expected"], mapped.get((i, 0), "missing")))
        else:
            metrics = record["metrics"]
            require(bool(row["review_error"]) == (metrics is None))
            row.update(valid=int(metrics is not None), **(metrics or {}))
            if metrics:
                row["empty_bad"] = int(metrics["defects"] > 0 and not metrics["findings"])
                row["flag_good"] = int(not metrics["defects"] and metrics["findings"] > 0)
                row["bad_missed"] = int(metrics["defects"] > 0 and not metrics["root_hits"] and not metrics["pending_defects"])
                row["outside"] = sum(not f["valid_position"] for f in record["review"]["data"])
        results.append(row)
    require(len(results) == len(receipt["results"]) and len({v["run"] for v in results}) == len(results))
    require(sum(t["review_tokens"] + t["judge_tokens"] for t in results) == receipt["stats"]["tokens"])
    return results, calibration


def ratio(a, b):
    """返回数值 a/b，分母 b 为零时返回 None，不把未定义指标写成零。"""
    return a/b if b else None


def totals(records):
    """汇总 records 的微平均分数；只将可确定的意见和缺陷纳入已判定分母，同时列全量上下界。"""
    valid = [r for r in records if r["valid"]]
    c = Counter()
    for r in valid:
        c.update({k:v for k,v in r.items() if isinstance(v, int)})
    tp, fp, fn = c["root_hits"], c["false_positives"], c["false_negatives"]
    count = c["findings"]+c["defects"]
    require(tp+fp+c["pending_findings"] == c["findings"] and tp+fn+c["pending_defects"] == c["defects"])
    return dict(n=len(records), valid=len(valid), families=len({x["family"] for x in records}),
                invalid=len(records)-len(valid), precision=ratio(tp,tp+fp), recall=ratio(tp,tp+fn),
                f1=ratio(2*tp,2*tp+fp+fn), low=ratio(2*tp,count), high=ratio(2*(tp+c["pending_defects"]),count),
                location_f1=ratio(2*c["location_hits"], count), hits=tp, fp=fp, fn=fn,
                pending=c["pending_defects"], pending_findings=c["pending_findings"],
                positives=c["positive"], negatives=len(valid)-c["positive"], duplicates=c["duplicate"],
                invalid_positions=c["outside"], empty_bad=c["empty_bad"], missed=c["bad_missed"], flag_good=c["flag_good"],
                raw=sum(x["review_format"]=="raw_json" for x in records),
                review_calls=len(records), judge_calls=sum(x["judge_requests"] for x in records),
                judge_errors=sum(x["judge_error"] for x in records),
                tokens=sum(x["review_tokens"]+x["judge_tokens"] for x in records),
                seconds=sum(x["review_seconds"]+x["judge_seconds"] for x in records),
                median_review_seconds=statistics.median(x["review_seconds"] for x in records))


def group(records):
    """按 A/B 分组计算 records 的分数，保持同一候选及两轮顺序不变。"""
    return {a:totals([r for r in records if r["arm"] == a]) for a in "AB"}


def paired(records):
    """将 records 的同一候选同一轮配对，按原题族重采样 10000 次得到 B 减 A 的 F1 差区间。"""
    valid = Counter((r["candidate"],r["repeat"]) for r in records if r["valid"])
    pairs = [r for r in records if valid[r["candidate"],r["repeat"]] == 2]
    blocks = defaultdict(lambda:[0]*4)  # 每个位置保存组内 F1 的分子和分母。
    for r in pairs:
        k = 0 if r["arm"]=="A" else 2
        total = blocks[r["family"]]
        total[k] += 2*r["root_hits"]
        total[k+1] += 2*r["root_hits"]+r["false_negatives"]+r["false_positives"]
    both = group(pairs)
    rng, values = random.Random(SEED), []
    for _ in range(10000):
        a,b,c,d = map(sum,zip(*rng.choices(list(blocks.values()), k=len(blocks))))
        if b and d:
            values.append(c/d-a/b)
    values.sort()
    return dict(pairs=len(pairs)//2,families=len(blocks),groups=both,
                delta=both["B"]["f1"]-both["A"]["f1"],draws=len(values),
                interval=[values[int(frac*(len(values)-1))] for frac in (0.025,0.975)])


def summarize():
    """复算正式两组、首轮和复测、题族敏感性、独立校准，返回可发布汇总和逐次匿名记录。"""
    records,_ = rows("formal")
    cal, matrix = rows("calibrate")
    require(len(records)==320 and len(matrix)==60)
    real = [r for r in records if r["kind"]=="real"]
    controls = [r for r in records if r["kind"]=="control"]
    families = Counter(r["family"] for r in real)
    common = [key for key,count in families.items() if count==max(families.values())]
    subset = [x for x in real if x["family"] not in common]
    comparison = dict(real=group(real),controlled=group(controls),all=group(records),paired=paired(real),
                      first=group([x for x in real if x["repeat"]==1]),repeat=group([x for x in real if x["repeat"]==2]),
                      excluded_top=common,without_top=group(subset),without_top_paired=paired(subset),
                      calibration=dict(n=len(matrix),parsed=sum(b!="missing" for _,b in matrix),
                         agree=sum(a==b for a,b in matrix),confusion=Counter(f"{a}/{b}" for a,b in matrix),
                         tokens=sum(x["judge_tokens"] for x in cal)))
    return comparison, records


def main():
    """保存匿名 CSV 与 JSON，打印经脱敏的主指标，不改动原始试次或冻结协议。"""
    result, records = summarize()
    OUT.mkdir(exist_ok=True,parents=True)
    (OUT/"analysis.json").write_text(json.dumps(result,indent=2,ensure_ascii=False)+"\n",encoding="utf8")
    with (OUT/"trials.csv").open("w",encoding="utf-8-sig",newline="") as f:
        writer=csv.DictWriter(f,fieldnames=list(dict.fromkeys(k for row in records for k in row)))
        writer.writeheader()
        writer.writerows(records)
    print("real",result["real"])
    print("paired",{k:v for k,v in result["paired"].items() if k!="groups"})


if __name__ == "__main__":
    main()
