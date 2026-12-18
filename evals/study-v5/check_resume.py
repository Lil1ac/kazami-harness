"""离线核验开发批次续跑位置。无模型、容器、解锁、重发或重评分逻辑。"""

from collections import Counter
import json
from pathlib import Path
import sys
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry as r
import batches as b
import dispatch as d
from agent_harness.evaluation.study_versions import publication


def check_changes(label):
    """逐字节核对 label 的前后归档和差异，返回归档涉及的文件数。只检查本轮内部候选。"""
    r.require(label in {"H1", "H2", "H3"}, "候选编号不符")
    manifest = r.read(r.HERE / f"{label}-changes.json")
    folder = r.HOME / "differences" / label
    r.require(set(manifest["evidence"]) == {"before.zip", "after.zip", "changes.diff"}
              and all(r.digest(folder / name) == stamp for name, stamp in manifest["evidence"].items()),
              "差异证据摘要变化")
    for stage, key in (("before", "previous"), ("after", "current")):
        expected = {k: info[key] for k, info in manifest["changes"].items() if info[key] is not None}
        with ZipFile(folder / f"{stage}.zip") as archive:
            r.require(set(archive.namelist()) == set(expected)
                      and all(r.sha(archive.read(k)) == stamp for k, stamp in expected.items()),
                      "候选差异与原件不符")
    return len(manifest["changes"])


def inspect_progress():
    """读登记批次、回执、账本及本地暂停状态，返回可公开的进度。遇到只发单未收卷的槽位抛错。"""
    specs = d.schedule()
    stage = next(reversed(specs))
    r.require(stage.startswith("dev") and specs[stage] == b.load_batch(stage), "仅适用于当前开发阶段")
    data, _ = publication()
    r.require(data.state in ("stopped", "ready", "complete") and data.protocol == r.digest(r.PLAN),
              "请在停止派发后检查")
    for label, digest in data.archives.items():
        r.mount(label, digest)
    finished, pending, calls = Counter(), [], 0
    for phase, spec in specs.items():
        for pos, slot in enumerate(spec["slots"], 1):
            root = r.TRIALS / slot["run"]
            count = d.count_sent(root)
            receipt = root / "result.json"
            if not receipt.exists():
                r.require(phase == stage and not count and not any((root / name).exists()
                          for name in ("requests.jsonl", "worker.json", "r")), "存在未知执行状态，不可重发")
                pending.append(pos)
                continue
            result = r.read(receipt)
            r.require(result["run"] == slot["run"] and count == result["public"]["calls"] == result["net"]["calls"]
                      and count > 0 and r.digest(root / "requests.jsonl") == result["net"]["request_sha256"],
                      "发单或回执出现差异")
            finished[phase] += 1
            calls += count
    r.require(sum(finished.values()) == data.started and calls == data.calls, "账本与公告分母不一致")
    r.require(not pending or data.state != "complete", "已结案研究不能有未执行的登记槽位")
    return dict(phase=stage, state=data.state, protocol=data.protocol, batch=r.digest(b.spec_path(stage)),
                safety=b.SAFETY.exists(), manual=b.MANUAL.exists(), started=data.started, calls=calls,
                completed=dict(finished), pending=pending, remaining_phase_calls=len(pending)*r.LIMITS["max_model_turns"],
                changes={label: check_changes(label) for label in sorted(data.archives) if label != "H0"})


if __name__ == "__main__":
    print(json.dumps(inspect_progress(), ensure_ascii=False, indent=2))

