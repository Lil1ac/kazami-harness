"""仅对固定清单做零模型预检。下载镜像必须显式指定 --pull，不删除任何镜像或替换任务。"""

import argparse
import asyncio
from contextlib import contextmanager
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from uuid import UUID

from filelock import FileLock

from agent_harness.config import load_config
from agent_harness.evaluation.engine import evaluate
from agent_harness.evaluation.models import Experiment, preset_groups
from agent_harness.evaluation.preflight import verify_certificate
from agent_harness.schemas import RunConfig

import roster as r


MODEL = "ecnu-plus"  # A/B/C 共用的请求模型，正式执行还会保留逐请求响应模型名。
RESPONSE_IDS = frozenset({"qwen4", "qwen4-35b-a3b"})  # 本实验允许的两种回执名，不推断部署相同。
ENDPOINT = "https://chat.ecnu.edu.cn/open/api/v1/chat/completions"  # 只接受这一已登记接口。
LIMITS = dict(max_model_turns=60, max_tool_calls=40, max_http_attempts_per_turn=1,
              model_turn_timeout_seconds=120, command_timeout_seconds=30,
              run_timeout_seconds=1200, model_max_output_tokens=4096)  # 每试次限额，另受研究总账限制。
GIB = 2**30  # 主机磁盘容量门槛以二进制 GiB 表示。


def config() -> RunConfig:
    """只组装统一仓库配置，不读取日常项目或任何密钥，关闭跨题能力、外部插件和额外重试。"""
    provider = dict(name="华东师范大学（ECNU）", base_url=ENDPOINT.removesuffix("/chat/completions"),
                    api_key_env="CHATECNU_API_KEY", default_model=MODEL)
    cfg = load_config(None, dict(
        provider="custom-ecnu", requested_model=MODEL, custom_providers={"custom-ecnu": provider},
        tools=["read_file", "search_files", "write_file", "edit_file", "run_command"],
        limits=LIMITS, memory=dict(use=False, capture=False), auto_repair=False, skill_auto=False,
        skills=[], skill_roots=[], mcp_tools=[], role_models={}, hooks=dict(project_enabled=False),
        permission_policy=dict(command="allow", verification="allow"),
    ))
    r.require(cfg.custom_providers[cfg.provider].endpoint == ENDPOINT and cfg.requested_model == MODEL
              and not cfg.generation.request_fields(), "研究连接与标准配置不一致")
    return cfg


def material(plan: dict, key: str) -> Path:
    """逐字核对 plan 的 key 及材料摘要，返回当前研究内的套件路径，禁止目录跳转。"""
    r.require(r.KEY.fullmatch(key) and key in plan["catalog"], "题号未入选")
    folder = r.HOME / "cases" / key
    for part in ("record", "suite"):
        r.require(r.digest(folder / (part + ".json")) == plan["catalog"][key][part], "单题材料摘要已改变")
    return folder / "suite.json"


def capacity() -> None:
    """检查工作盘、系统盘剩余空间；余量不足时停止准备和执行，不触发自动清理。"""
    r.require(shutil.disk_usage(r.ROOT).free >= 10 * GIB, "工作盘不足 10 GiB，请核对磁盘空间")
    if Path("C:/").is_dir():
        r.require(shutil.disk_usage("C:/").free >= 7 * GIB, "系统盘不足 7 GiB，请核对 Docker 存储")


def tag(key: str) -> str:
    """只将合法的 Django 题号 key 映射到官方 SWE-bench 评测镜像标签。"""
    r.require(r.KEY.fullmatch(key), "非法镜像名")
    return "swebench/sweb.eval.x86_64." + key.replace("__", "_1776_") + ":latest"


def image_id(key: str) -> str | None:
    """查本机 key 的不可变镜像编号。仅明确不存在返回 None，权限或引擎异常必须中断。"""
    proc = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", tag(key)],
                          capture_output=True, timeout=60)
    if proc.returncode and any(word in proc.stderr.lower() for word in (b"no such image", b"no such object")):
        return None
    proc.check_returncode()
    identity = proc.stdout.decode("ascii").strip()
    r.require(re.fullmatch(r"sha256:[0-9a-f]{64}", identity), "镜像标识异常")
    return identity


@contextmanager
def workspace():
    """分配一次性短路径工作区，退出时只清理由该上下文本次创建的临时副本。"""
    root = r.HOME / "w"
    r.require(root.resolve() == root, "研究目录不得重定向")
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="w", dir=root) as folder:
        path = Path(folder)
        r.require(path.resolve() == path and path.parent == root, "工作目录越界")
        yield path


def report_folder(report: str) -> Path:
    """将规范 UUID report 定位到本研究评测报告目录，避免复用其他实验的证书。"""
    r.require(str(UUID(report)) == report, "非法报告编号")
    folder = r.RUNS / ".evaluations" / report
    r.require(folder.resolve() == folder, "报告目录不得重定向")
    return folder


def finish_exports(report: str, key: str) -> None:
    """回收本次新建的 report 中 key 的三个可重建归档，保留原始评分、日志、协议与全部镜像。"""
    r.require(r.KEY.fullmatch(key), "非法题号")
    folder = report_folder(report) / "environments" / key
    # 只有刚刚由当前进程成功生成的报告会进入这里，不能批量清理目录或复用旧报告。
    for name in ("source.tar", "baseline.git.tar", "image-files.tar"):
        path = folder / name
        r.require(path.resolve() == path, "导出归档不可经链接回收")
        path.unlink(missing_ok=True)


def decision(key: str) -> dict:
    """离线重验 key 的零调用证书、双向评分原件、当前执行环境与摘要，返回预检凭据。"""
    plan = r.registry()
    suite = material(plan, key)
    path = r.HOME / "checks" / (key + ".json")
    r.require(path.is_file(), f"缺少当前研究预检证书：{key}")
    row = r.read(path)
    r.require(row["case"] == key and row["status"] == "passed", "预检未通过或题号不符")
    cert_file = report_folder(row["report"]) / "preflight-certificate.json"
    cert = r.read(cert_file)
    r.require(row["certificate"] == r.digest(cert_file) and cert["external_model_requests"] == 0
              and row["report"] == cert["report_id"], "证书发生变化或存在外部调用")
    case, = r.read(suite)["cases"]
    frozen = [dict(case, record=r.read(suite.with_name("record.json")))]
    report = verify_certificate(r.RUNS, cert, frozen, config().freeze_models().model_dump(mode="json"))
    env = report["environments"][key]
    r.require(env["image"] == tag(key) and env["image_id"] == row["image"] and env["network"] == "none"
              and env["grader"] == "swebench==4.1.0", "镜像、网络或评分器与预检记录不一致")
    return row


async def preflight(plan: dict, key: str, image: str) -> dict:
    """在指定本地 image 上验证 plan 中的 key，返回凭据；无效题或基础设施问题均保留原报告并停止。"""
    exp = Experiment(split=plan["catalog"][key]["split"], groups=preset_groups(["hybrid_budgeted"]))
    with workspace() as work:
        report = await evaluate(material(plan, key), config(), exp, r.RUNS, work, "",
                                preflight_only=True, swe_python=r.SWE, local_images_only=True)
    rid = report["id"]
    r.require(report["mode"] == "preflight" and not report["trials"] and not report.get("active_trial")
              and not (report.get("budget") or {}).get("calls_admitted", 0), "预检越过无模型边界")
    r.require(report["state"] == "preflight_passed",
              f"预检失败，停止并保留原题：{key} {report.get('stop_reason')} 报告 {rid}")
    cert = report_folder(rid) / "preflight-certificate.json"
    r.require(report["environments"][key]["image_id"] == image, "预检期间镜像发生变化")
    finish_exports(rid, key)
    return dict(case=key, status="passed", report=rid, image=image, certificate=r.digest(cert))


def check(key: str, *, pull: bool = False) -> dict:
    """为 key 创建或核验预检凭据。仅显式 pull=True 时拉取缺失镜像，已有镜像不更新，不删除。"""
    plan = r.registry()
    material(plan, key)
    folder = r.HOME / "checks"
    folder.mkdir(parents=True, exist_ok=True)
    with FileLock(str(folder / (key + ".lock")), timeout=0):
        image = image_id(key)
        if image is None and pull:
            capacity()
            subprocess.run(["docker", "pull", tag(key)], check=True, timeout=1200)
            image = image_id(key)
        r.require(image, f"本机没有所需镜像：{tag(key)}")
        path = folder / (key + ".json")
        if not path.exists():
            capacity()
            r.put(path, asyncio.run(preflight(plan, key, image)))
        row = decision(key)
        r.require(row["image"] == image, "本机镜像编号与预检不一致")
        return row


def prepare(split: str, pull: bool, limit: int) -> dict:
    """按 split 与冻结顺序逐题准备，返回已通过/缺镜像/待处理题号。limit 限制新增题数，pull 明确授权拉取。"""
    r.require(1 <= limit <= 36 and split in {"dev", "test", "all"}, "预检范围不合法")
    plan = r.registry()
    selected = plan["dev"] + plan["test"] if split == "all" else plan[split]
    summary = dict(passed=[], missing=[], waiting=[])
    for key in selected:
        material(plan, key)
        missing = image_id(key) is None
        if missing and not pull:
            summary["missing"].append(key)
            continue
        if missing or not (r.HOME / "checks" / (key + ".json")).exists():
            if not limit:
                summary["waiting"].append(key)
                continue
            limit -= 1
        check(key, pull=pull)
        summary["passed"].append(key)
    return summary


def main() -> None:
    """命令行仅允许库存预检和显式下载两类操作，打印汇总，未处理或缺失题均不签发证书。"""
    parser = argparse.ArgumentParser(description="按冻结题单执行本机原版与参考解预检，无模型请求")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--local-only", action="store_true", help="只使用本地镜像，跳过缺失项")
    group.add_argument("--pull", action="store_true", help="允许按需下载入选题目的官方镜像，不回收")
    parser.add_argument("--split", choices=["all", "dev", "test"], default="all", help="默认核对两区全部题")
    parser.add_argument("--limit", type=int, default=36, help="新增预检或拉取的题数上限，默认 36")
    args = parser.parse_args()
    result = prepare(args.split, args.pull, args.limit)
    print(f"预检通过 {len(result['passed'])}；缺少镜像 {len(result['missing'])}；待处理 {len(result['waiting'])}")
    for key in result["missing"]:
        print("缺少", tag(key))


if __name__ == "__main__":
    main()
