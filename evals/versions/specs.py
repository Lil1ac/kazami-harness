"""使用独立评分环境一次性核对全部题目的材料与官方测试规格，不运行仓库代码。"""

import hashlib
import json
from pathlib import Path
import runpy
import sys

ROOT = Path(__file__).resolve().parents[2]  # 固定项目根。
DATA = ROOT / ".runtime/v4"  # 只向私有目录写出评分脚本。
PLAN = Path(__file__).with_name("protocol.json")  # 已经冻结的题单。


def build():
    """由当前协议生成逐题规格，返回不含测试或答案的统计；材料或评分器异常直接中止。"""
    if not sys.flags.isolated:
        raise ValueError("评分解释器必须加 -I")
    worker = ROOT / "src/agent_harness/evaluation/swe_worker.py"
    generate = runpy.run_path(str(worker))["main"]
    facts = {}
    for item in json.loads(PLAN.read_bytes())["cases"]:
        key = item["instance_id"]
        folder = DATA / "cases" / key
        source, suite, spec = folder / "record.json", folder / "suite.json", folder / "spec.json"
        for path, field in ((source, "record_sha256"), (suite, "suite_sha256")):
            if hashlib.sha256(path.read_bytes()).hexdigest() != item[field]:
                raise ValueError(f"{key} 材料摘要不一致")
        record = json.loads(source.read_bytes())
        target, regression = (json.loads(record[k]) for k in ("FAIL_TO_PASS", "PASS_TO_PASS"))
        if (not target or not record["patch"] or not record["test_patch"] or
                any(record[k] != item[k] for k in ("instance_id", "repo", "base_commit"))):
            raise ValueError(f"{key} 缺少可验证目标或基线不符")
        sys.argv = [str(worker), str(source), str(spec)]
        generate()
        result = json.loads(spec.read_bytes())
        facts[key] = dict(image=result["image"], targets=len(target), regressions=len(regression),
                          script=hashlib.sha256(result["script"].encode()).hexdigest())
    return facts


if __name__ == "__main__":
    data = build()
    (DATA / "specs.json").write_text(json.dumps(data, indent=2), encoding="utf8")
    print(len(data), "specs")
