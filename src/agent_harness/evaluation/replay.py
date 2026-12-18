"""本地回放命令。样例只访问本仓库历史和受控临时目录，不读取模型凭据。"""

import asyncio
from pathlib import Path

from agent_harness.schemas import RunConfig
from agent_harness.work.tasks import WorkStore
from .examples import install, experiment
from .exports import export
from .service import Lab


async def replay(root, output, modes, split):
    """将 modes 的 split 实验存入 root，在 output 生成三种脱敏报告。"""
    lab = Lab(WorkStore(root), RunConfig(tools=["read_file", "search_files"]))
    output.mkdir(exist_ok=True, parents=True)
    for mode in modes:
        items = install(lab.store, mode)
        certs = await lab.precheck([r["id"] for r in items])
        for i, item in enumerate(items):
            cert = certs[item["id"]]
            if not cert["valid"]:
                raise ValueError((i, item["title"], cert["reasons"], str(cert["facts"])[:650]))
        preview = lab.freeze(experiment(mode, items, split))
        queued = lab.command(preview["id"], "start", preview["digest"])
        result = await lab.run(queued["id"], queued["job"])
        for fmt in ("json", "md", "csv"):
            (output / f"{mode}.{fmt}").write_text(export(result, fmt), encoding="utf-8")
        print(export(result, "md"), flush=True)
        if any(not r["valid"] for r in result["trials"]) or result["status"] != "completed":
            raise ValueError("本轮存在无效试次，请核对详情")


def arguments(parser):
    """向 CLI 子命令 parser 登记受保护目录、导出目录、样本集与划分。"""
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--mode", choices=["search", "validation", "both"], default="both")
    parser.add_argument("--split", choices=["dev", "test"], default="test")


def command(args):
    """按 args 执行指定的本地对照，失败时转为公共命令行错误。"""
    from agent_harness.work.tasks import TaskError

    try:
        asyncio.run(
            replay(
                args.root,
                args.output,
                ["search", "validation"] if args.mode == "both" else [args.mode],
                args.split,
            )
        )
    except (OSError, ValueError, RuntimeError) as error:
        raise TaskError("replay_failed", "本地回放未完成，请核对预检或输出目录。" + str(error)[:500]) from error
    return 0
