"""使用独立 SWE-bench 解释器只在私有目录生成新开发题候选的官方规格，不访问 Docker。"""

from hashlib import sha256
import json
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent))  # -I 不引入当前工作区，仅加载同目录宿主辅助模块。
import materials as m


def build():
    """对全部预登记新开发候选生成官方脚本和公开计数；版本、材料或已冻结结果变化时拒绝。"""
    m.require(sys.flags.isolated and not m.ROSTER.exists() and not (m.HOME / "plan.json").exists()
              and not any((m.HOME / "trials").glob("*/requests.jsonl")), "必须在封存和推理前用 -I 运行")
    registered = m.selection()
    path = "src/agent_harness/evaluation/swe_worker.py"
    worker = m.HOME / "H0" / path
    m.require(m.digest(worker) == m.read(m.HOME / "H0.json")["files"][path], "评分桥与 H0 不一致")
    generate = runpy.run_path(str(worker))["main"]
    original = sys.argv
    facts = {}
    try:
        with TemporaryDirectory(dir=m.DATA) as tmp:
            for row in registered["candidates"]:
                key = row["instance_id"]
                tag = m.tag_for(key)
                folder = m.DATA / "cases" / key
                source = folder / "record.json"
                m.require(m.digest(source) == row["record_sha256"]
                          and m.digest(folder / "suite.json") == row["suite_sha256"], f"{key} 材料变化")
                record = m.read(source)
                target, regression = (json.loads(record[k]) for k in ("FAIL_TO_PASS", "PASS_TO_PASS"))
                m.require(target and record["patch"] and record["test_patch"] and
                          all(record[k] == row[k] for k in ("instance_id", "repo", "base_commit")), f"{key} 规格缺失")
                output = Path(tmp) / f"{key}.json"
                sys.argv = [str(worker), str(source), str(output)]
                generate()
                spec = m.read(output)
                m.require(spec["version"] == "4.1.0" and spec["image"] == tag, f"{key} 非指定评分版本或镜像")
                facts[key] = dict(image=tag, targets=len(target), regressions=len(regression),
                                  script=sha256(spec["script"].encode()).hexdigest(),
                                  spec_sha256=m.put(folder / "spec.json", spec))
    finally:
        sys.argv = original
    return m.put(m.DATA / "specs.json", facts), len(facts)


if __name__ == "__main__":
    print("新开发与候补题规格", build())

