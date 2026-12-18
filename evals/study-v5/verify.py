"""只读核验登记、源文件、HTTPS 证据、评分与工作台投影；没有联网和模型入口。"""

import argparse
from collections import Counter
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry as r
import batches as b
import receipts as rc
from agent_harness.evaluation.study_versions import BLIND, publication


def verify_phase(phase, *, allow_incomplete=False):
    """按 phase 复核全批，返回不含正文的统计。allow_incomplete 允许仅复核已公布的终结行。"""
    b.validate_plan()
    current = publication()
    r.require(current is not None, "还没有可验证的公告")
    data, groups = current
    r.require(phase not in BLIND or data.unsealed and data.state == "complete", "盲测尚未解封")
    r.require(phase in groups, "批次尚未公布明细")
    spec = r.read(b.spec_path(phase))
    info, slots = r.design(phase, spec["details"]["arms"], r.read(r.PLAN)["cases"])
    r.require(spec["details"] == info and spec["slots"] == slots and spec["protocol"] == data.protocol
              and spec["note"] == r.digest(r.HERE / (phase + ".md")), "批次身份不符")
    for label, stamp in spec["digests"].items():
        r.mount(label, stamp)
        r.require(data.archives[label] == stamp, "发布版本与签发快照不符")
    for stamp in spec["driver"].values():
        r.require(r.digest(r.HOME / "drivers" / stamp) == stamp, "原驱动副本变化")
    if phase in b.AMENDED:
        b.amendment_for(phase)
    summary = Counter()
    responses = Counter()
    index = {(row.case, row.arm, row.repeat): row for row in groups[phase]}
    for item in slots:
        slot = r.TRIALS / item["run"]
        key = item["case"], item["arm"], item["repeat"]
        if key not in index:
            r.require(allow_incomplete, "回执未收齐")
            continue
        result = r.read(slot / "result.json")
        worker = r.read(slot / "worker.json")
        r.require(worker["mode"] == "https_counted" and result["run"] == item["run"], "缺少宿主 HTTPS 证明")
        row = index[key]
        observed = rc.collect(item, spec)
        # 后续新机制允许增加诊断列；不把这些列追补成历史行为。
        r.require(result["public"] == observed["public"] == row.model_dump() and result["net"] == observed["net"]
                  and all(observed["stats"].get(k) == v for k, v in result["stats"].items()), "原件重算结果不同")
        summary.update(dict(started=1, valid=int(row.valid), delivered=int(row.delivered), resolved=int(row.resolved),
                            calls=row.calls, complete=int(row.complete), reconnects=row.reconnects or 0,
                            known_tokens=row.tokens, tools=row.tools, fingerprints=result["stats"].get("fingerprint_count", 0)))
        responses.update(row.responses)
    r.require(summary["started"] == len(index), "发布行数不符")
    return dict(phase=phase, registered=len(slots), totals=dict(summary), responses=dict(responses),
                protocol=spec["protocol"], batch=r.digest(b.spec_path(phase)))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("phase", choices=r.PHASES)
    cli.add_argument("--published-only", action="store_true", help="只核验已发布的终态，未解封的批次仍不可读")
    args = cli.parse_args()
    print(json.dumps(verify_phase(args.phase, allow_incomplete=args.published_only), ensure_ascii=False, indent=2))
