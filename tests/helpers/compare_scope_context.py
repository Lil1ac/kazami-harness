"""在三个既有开发夹具中对照 hybrid 和 scoped，使用固定决策、真实工具和各题原有的独立评分。"""

import asyncio
from collections import Counter
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import mkdtemp
from uuid import uuid4

from agent_harness.evaluation.engine import context_profile
from agent_harness.providers.base import ModelResponse, ToolCall
from agent_harness.runtime.runner import run_task
from agent_harness.schemas import ContextPolicy, RunLimits, RunManifest, TaskSpec
from agent_harness.storage.runs import RunStore
from tests.helpers.models import configured_run


SUITE = Path(__file__).resolve().parents[2] / "evals/context-v1"  # 仅使用仓库已有的开发题及其评分器。
SOLUTIONS = {  # 对照时固定编辑决定，避免把解题能力的随机差异算作压缩收益。
    "textkit-unique": "return list(dict.fromkeys(items))",
    "textkit-counts": "from collections import Counter\n    return dict(Counter(items))",
    "ledger-balance": (
        "totals = {}\n    for row in rows:\n        account = row['account']\n"
        "        totals[account] = totals.get(account, 0) + row['amount']\n    return totals"
    ),
}


class FixedTrajectory:
    """在同题不同副本安排相同业务调用，另外计量子任务开闭独占轮次与合并到读取批次的成本。"""

    def __init__(self, case: dict, strategy: str, batched: bool) -> None:
        """按 case 和 strategy 构造轨迹；batched 为真时让范围控制与紧随的独立读取同批提交。"""
        steps: list[tuple[str, dict]] = []
        self.batches: list[list[tuple[str, dict]]] = []  # 每项对应一个模型回合，保留实际执行的工具顺序。
        self.sizes: list[int] = []  # 每次实际收到的 messages 与 tools 的 UTF-8 JSON 字节数。
        self.scope_id: str | None = None  # 从成功的开启回执取得，简单题不使用。
        self.solution = SOLUTIONS[case["id"]]  # 替换原文件占位语句的固定实现。
        long_input = case["category"] == "long_input"
        if long_input and strategy == "scoped":
            steps.append(("open_scope", {"title": "核对历史接口与当前要求"}))
        steps.append(("read_file", {"path": "README.md"}))
        if long_input:
            # 两组都抽查四段历史并复读首段一次，之后返回代码修改。重复次数属于本实验的轨迹设定。
            for start in (1, 51, 101, 151, 1):
                steps.append(("read_file", {"path": "history.txt", "start_line": start, "max_lines": 45}))
            if strategy == "scoped":
                steps.append(("close_scope", {"result": "旧接口已废弃，按当前 README 实现。"}))
        steps.extend([("read_file", {"path": "subject.py"}), ("write_file", {"path": "subject.py", "overwrite": True}),
                           ("read_file", {"path": "subject.py"})])
        for action in steps:
            if batched and self.batches and self.batches[-1][-1][0] in {"open_scope", "close_scope"}:
                self.batches[-1].append(action)
            else:
                self.batches.append([action])

    async def complete(self, messages: list[dict], tools: list[dict]) -> ModelResponse:
        """计量真实输入 messages 和 tools，从上一步可见回执取得编号或文件原文，返回固定决策。"""
        self.sizes.append(len(json.dumps({"messages": messages, "tools": tools}, ensure_ascii=False,
                                         separators=(",", ":"), allow_nan=False).encode("utf-8")))
        step = len(self.sizes) - 1
        last_batch = self.batches[step - 1] if step else []
        receipt = {}
        for (previous, _), result in zip(last_batch, messages[len(messages) - len(last_batch):], strict=True):
            receipt = json.loads(result["content"])
            assert receipt["ok"], receipt.get("error")
            if previous == "open_scope":
                self.scope_id = receipt["data"]["scope_id"]
        if step == len(self.batches):
            return ModelResponse({"role": "assistant", "content": "已修改 subject.py 并回读。"}, [], "stop", "fixed-trajectory")
        calls = []
        for index, (name, params) in enumerate(self.batches[step]):
            arguments = dict(params)
            if name == "close_scope":
                arguments["scope_id"] = self.scope_id
            if name == "write_file":
                original = receipt["data"]["content"]
                placeholder = 'raise NotImplementedError("待实现")'
                assert original.count(placeholder) == 1
                arguments["content"] = original.replace(placeholder, self.solution)
            calls.append(ToolCall(f"c{step:02}{index}", name, json.dumps(arguments, ensure_ascii=False)))
        message = {"role": "assistant", "content": "", "tool_calls": [
            {"id": call.call_id, "type": "function", "function": {"name": call.name, "arguments": call.arguments_json}}
            for call in calls]}
        return ModelResponse(message, calls, "tool_calls", "fixed-trajectory")


async def compare(root: Path) -> list[dict]:
    """在新建的 root 下运行三题，两个长任务另比同批开闭；返回逐试次测量，评分或轨迹不符抛错。"""
    cases = json.loads((SUITE / "suite.json").read_text(encoding="utf-8"))["cases"]
    records = []
    for case in (item for item in cases if item["id"] in SOLUTIONS):
        variants = [("hybrid", False), ("scoped", False)]
        if case["category"] == "long_input":
            variants.append(("scoped", True))
        for strategy, batched in variants:
            workspace = root / case["id"] / ("paired" if batched else strategy)  # 三种目录等长，避免路径字节干扰计量。
            shutil.copytree(SUITE / case["source"], workspace, ignore=shutil.ignore_patterns("__pycache__"))
            config = configured_run(local=True, tools=["read_file", "write_file"], limits=RunLimits(max_model_turns=16),
                                    context=ContextPolicy(max_input_bytes=65536, **context_profile(strategy)))
            manifest = RunManifest(run_id=uuid4(), config=config, task=TaskSpec(workspace=workspace, prompt=case["prompt"]))
            client = FixedTrajectory(case, strategy, batched)
            outcome = await run_task(manifest, root / "runs", "", model_client=client)
            assert outcome.result.execution_status == "completed", outcome.result.stop_reason
            grader = subprocess.run([sys.executable, "-B", str(SUITE / case["grader"]), str(workspace)],
                                    capture_output=True, timeout=20, check=True)
            history = RunStore.read(root / "runs", str(manifest.run_id))
            checks = [e.payload["input_bytes"] for e in history.events if e.type == "context_checked"]
            assert checks == client.sizes
            actions = Counter(e.payload["kind"] for e in history.events if e.type == "context_action")
            records.append({"case": case["id"], "strategy": strategy, "batched_scope_controls": batched, "run_id": str(manifest.run_id),
                            "grader_exit": grader.returncode, "model_turns": len(checks), "tool_calls": outcome.result.tool_calls,
                            "summary_calls": sum(e.type == "context_compaction_started" for e in history.events),
                            "input_bytes_by_request": checks, "total_input_bytes": sum(checks),
                            "peak_input_bytes": max(checks), "actions": dict(actions)})
    return records


def main() -> None:
    """创建独立目录运行对照，将逐轮字节及判分写入 report.json，打印可复核的绝对路径。"""
    output = SUITE.parents[1] / "output/scope-comparison"
    output.mkdir(parents=True, exist_ok=True)
    root = Path(mkdtemp(prefix="paired-", dir=output))
    report = {"measurement": "json_utf8_v1", "model": "offline_fixed_trajectory", "max_input_bytes": 65536,
              "max_model_turns": 16, "runs": asyncio.run(compare(root))}
    destination = root / "report.json"
    destination.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(destination)


if __name__ == "__main__":
    main()
