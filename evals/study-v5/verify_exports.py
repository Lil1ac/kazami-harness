"""在隔离服务中只读核对真实公开试次与三种工作台导出。不会发起模型请求、控制调度或解封批次。"""

import asyncio
import csv
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry as r
from verify import verify_phase
from agent_harness.evaluation import study_versions as study
from agent_harness.schemas import RunConfig
from agent_harness.web.api import create_app
from agent_harness.web.config import WebConfig


def reject_model(request):
    """模型 request 若意外发生即抛错，不转发也不落盘。"""
    raise AssertionError("复核导出不允许调用模型")


async def downloads(root):
    """在临时工程 root 的进程内服务执行四次 GET，返回接口视图和各格式原文。"""
    config = WebConfig(project_dir=root, frontend_dist=root / "dist", worktrees_root=root / "trees")
    app = create_app(config, RunConfig(), root / "runs", transport=httpx.MockTransport(reject_model))
    url = "/api/lab/versions/study"
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        view = (await client.get(url)).raise_for_status().json()
        raw = {fmt: (await client.get(f"{url}/download/{fmt}")).raise_for_status().text
               for fmt in ("csv", "md", "json")}
    return view, raw


def check_rows(rows, exports, protocol):
    """逐项检查 API rows 与 exports 的记录、顺序、标志及协议 protocol。差异立即抛错。"""
    tabular = list(csv.DictReader(io.StringIO(exports["csv"].lstrip("\ufeff"))))
    markdown = [line.split("|")[1:-1] for line in exports["md"].splitlines()
                if line.startswith("|") and line.split("|")[1] in r.PHASES]
    r.require(len(rows) == len(tabular) == len(markdown), "工作台逐次分母不一致")
    labels = {True: "是", False: "否", None: "—"}
    for row, record, line in zip(rows, tabular, markdown, strict=True):
        fields = {k: "" if v is None else str(v) for k, v in row.items() if k != "responses"}
        r.require(json.loads(record.pop("responses")) == row["responses"] and
                  record == dict(fields, protocol=protocol), "CSV 与接口明细不同")
        flags = [labels[row[k]] for k in ("valid", "delivered", "resolved", "verified")]
        tokens = ("" if row["complete"] else "≥") + fields["tokens"]
        r.require(line == [row["batch"], row["case"], row["arm"], fields["repeat"], *flags,
                           row["stop"], fields["calls"], tokens, row["report"]], "Markdown 明细不同")


def verify_public():
    """重算已公开原件，核验各阶段进度、请求和导出。返回可公开的汇总，运行中拒绝比较不完整快照。"""
    data, groups = study.publication()
    r.require(data.state in ("stopped", "complete", "ready") and data.started == len(data.trials),
              "仍有执行中或封存的试次")
    totals = {}
    for batch in data.batches:
        if batch.id in study.BLIND and not data.unsealed:
            continue
        result = verify_phase(batch.id, allow_incomplete=True)
        r.require(result["totals"].get("started", 0) == batch.finished == batch.started == len(groups[batch.id]),
                  "批次分母与原件不符")
        totals[batch.id] = result["totals"]
    r.require(data.calls == sum(row.calls for row in data.trials), "请求量不符")
    with TemporaryDirectory(prefix="study-export-", dir=r.ROOT / ".tmp") as root:
        view, raw = asyncio.run(downloads(Path(root)))
    r.require(not view.pop("control")["enabled"] and json.loads(raw["json"]) == view
              and view["trials"] == [row.model_dump() for row in data.trials]
              and view["protocol"] == data.protocol, "公开接口未隔离或 JSON 回执不一致")
    check_rows(view["trials"], raw, data.protocol)
    return dict(protocol=data.protocol, state=data.state, started=data.started, calls=data.calls,
                totals=totals, exports={fmt: r.sha(text.encode()) for fmt, text in raw.items()})


if __name__ == "__main__":
    print(json.dumps(verify_public(), indent=2, ensure_ascii=False))
