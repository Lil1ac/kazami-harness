"""四道开发题的 C/D 配对实验。只读取宿主冻结材料，生成密钥仅从标准输入读取。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import time
from uuid import uuid5, NAMESPACE_URL
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

from filelock import FileLock
import httpx

HERE = Path(__file__).resolve().parent  # 公开题号与预检摘要。
ROOT = HERE.parents[1]  # 项目根目录。
DATA = ROOT / ".runtime/v4"  # 上次预检材料及 C 组源码，仅核对不覆盖。
HOME = DATA / "cd"  # 本次独立工作区，槽位编号从 00 到 23。
SWE = ROOT / ".runtime/swe-env/Scripts/python.exe"  # 官方独立评分器。
PROTOCOL = "c5c6fb4a5d3e680a1b16e0826e4f464b2153566f78bff5e9f88e8f208d67c341"  # 原开发题单。
MODEL = "ecnu-plus"  # 使用和首次校准相同的模型别名。
ENDPOINT = "https://chat.ecnu.edu.cn/open/api/v1/chat/completions"  # 只接受原绑定地址。
LIMITS = dict(max_model_turns=60, max_tool_calls=40, max_http_attempts_per_turn=1,
              model_turn_timeout_seconds=120, command_timeout_seconds=30, run_timeout_seconds=1200,
              model_max_output_tokens=4096)  # 单次试验，两组共用，额外建连不重新发出生成请求。


def read(path):
    """读取指定 path 的 JSON 原件；缺失或解析失败时中断。"""
    return json.loads(path.read_bytes())


def digest(path):
    """返回文件 path 的 SHA-256 十六进制摘要。"""
    return sha256(path.read_bytes()).hexdigest()


def schedule():
    """按冻结题序返回 24 条记录，每轮交换先后，合计各有六对先启 C 和 D。"""
    source = HERE / "protocol.json"
    if digest(source) != PROTOCOL:
        raise ValueError("原题单已变化")
    keys = [row["instance_id"] for row in read(source)["cases"] if row["split"] == "dev"]
    if len(set(keys)) != 4 or len(keys) != 4:
        raise ValueError("开发题数量无效")
    slots = []
    for start in (0, 2):
        for repeat in range(1, 4):
            for i in (start, start + 1):
                for arm in ("CD" if (repeat + i) % 2 else "DC"):
                    slots.append(dict(case=keys[i], arm=arm, repeat=repeat,
                                      run=str(uuid5(NAMESPACE_URL, f"{PROTOCOL}/paired-v1/{keys[i]}/{repeat}/{arm}"))))
    return slots


def material(key):
    """核对开发题 key 的原题、镜像、脚本和证书指纹，返回锁定环境和单题入口路径。"""
    plan = read(HERE / "protocol.json")
    row = next(r for r in plan["cases"] if r["split"] == "dev" and r["instance_id"] == key)
    offline = read(HERE / "offline.json")
    item = offline["cases"][key]
    folder = DATA / "runs/.evaluations" / item["report"]
    cert = folder / "preflight-certificate.json"
    case = DATA / "cases" / key
    if offline["digest"] != PROTOCOL or item["status"] != "passed" or digest(cert) != item["certificate"]:
        raise ValueError("预检证书不符")
    original = read(cert)
    if any(digest(folder / name) != checksum for name, checksum in original["files"].items()):
        raise ValueError("历史评分证据有变化")
    if any(digest(case / (name + ".json")) != row[name + "_sha256"] for name in ("suite", "record")):
        raise ValueError("开发题内容已变")
    env = original["environments"][key]
    if (item["image_id"] != env["image_id"] or env["grader_sha256"] != item["script"]
            or env["image"] != "swebench/sweb.eval.x86_64." + key.replace("__", "_1776_") + ":latest"):
        raise ValueError("镜像或评分脚本不一致")
    return env, case / "suite.json"


def prepare_images(start, release=False):
    """为起始序号 start 的两道开发题获取镜像；release 时仅删除同 ID 且确由本批新拉取的标签。"""
    if start not in (0, 12):
        raise ValueError("每批两题")
    sys.path.insert(0, str(ROOT / "src"))
    helpers = runpy.run_path(str(HERE / "containers.py"))
    HOME.mkdir(parents=True, exist_ok=True)
    for item in schedule()[start:start + 4:2]:
        key = item["case"]
        env, _ = material(key)
        tag = env["image"]
        marker = HOME / (key + ".image.json")
        image = helpers["identity"](tag)
        if release:
            if (marker.is_file() and read(marker) == {"id": image, "tag": tag, "owned": True}
                    and image == env["image_id"]):
                subprocess.run(["docker", "image", "rm", "--no-prune", tag], check=True, timeout=180,
                               stdout=subprocess.DEVNULL)
                marker.write_text(json.dumps(dict(id=image, tag=tag, owned=False)), encoding="utf8")
                print("reclaimed", key, flush=True)
            continue
        if not image:
            if shutil.disk_usage(ROOT).free < 18 * 1024 ** 3:
                raise RuntimeError("可用空间不足，暂停获取镜像")
            print("pull", key, flush=True)
            image, _ = helpers["acquire"](tag, "paired-" + key)
            if image == env["image_id"]:
                marker.write_text(json.dumps(dict(id=image, tag=tag, owned=True)), encoding="utf8")
        if image != env["image_id"]:
            raise RuntimeError("镜像与原预检不符")
        print("ready", key, flush=True)


def freeze():
    """只写一次 D 组运行源码，核对 C 归档，绑定协议、顺序、传输代码和限额。"""
    HOME.mkdir(parents=True, exist_ok=True)
    target = HOME / "D.zip"
    if not target.exists():
        with ZipFile(target, "x") as out:
            for path in sorted((ROOT / "src/agent_harness").rglob("*")):
                if not path.is_file() or "__pycache__" in path.parts or path.suffix in {".pyo", ".pyc"}:
                    continue
                if path.is_symlink() or not path.resolve().is_relative_to(ROOT / "src/agent_harness"):
                    raise ValueError("源码路径不安全")
                out.writestr(ZipInfo(path.relative_to(ROOT).as_posix()), path.read_bytes(), compress_type=ZIP_DEFLATED)
    archives = {"C": digest(DATA / "C.zip"), "D": digest(target)}
    if archives["C"] != read(HERE / "protocol.json")["archives"]["C"]:
        raise ValueError("C 组原件变化")
    metadata = dict(protocol=PROTOCOL, model=MODEL, slots=schedule(), archives=archives, limits=LIMITS,
                    transport=digest(ROOT / "src/agent_harness/providers/connection.py"), driver=digest(Path(__file__)))
    path = HOME / "freeze.json"
    if not path.exists():
        with path.open("x", encoding="utf8") as f:
            json.dump(metadata, f, ensure_ascii=False, indent=2)
    if metadata != read(path):
        raise ValueError("已冻结批次禁止改动")
    for arm, archive in (("D", target), ("C", DATA / "C.zip")):
        tree = HOME / arm
        with ZipFile(archive) as src:
            for name in src.namelist():
                if not name.startswith("src/agent_harness/") or name.endswith("/"):
                    continue
                member = tree / name
                if not member.resolve().is_relative_to(tree):
                    raise ValueError("源码归档路径不安全")
                if not member.exists():
                    src.extract(name, tree)
                if member.read_bytes() != src.read(name):
                    raise ValueError("运行源码有变化")
    print("frozen", archives, flush=True)


def config_for(arm):
    """从只读快照导入 arm 的执行器，返回同一配置、实验定义以及共用的建连策略。"""
    tree = HOME / arm / "src"
    sys.path.insert(0, str(tree))
    import agent_harness
    from agent_harness.config import load_config
    from agent_harness.evaluation.models import Experiment, EvaluationGroup
    if not Path(agent_harness.__file__).resolve().is_relative_to(tree):
        raise ValueError("解释器偏离源码快照")
    provider = dict(name="华东师范大学（ECNU）", base_url=ENDPOINT.removesuffix("/chat/completions"),
                    api_key_env="CHATECNU_API_KEY", default_model=MODEL)
    cfg = load_config(None, dict(
        provider="custom-ecnu", requested_model=MODEL, custom_providers={"custom-ecnu": provider},
        memory=dict(use=False, capture=False), tools=["read_file", "search_files", "write_file", "edit_file", "run_command"],
        permission_policy=dict(command="allow", verification="allow"), limits=LIMITS))
    if cfg.custom_providers[cfg.provider].endpoint != ENDPOINT or cfg.requested_model != MODEL:
        raise ValueError("模型端点偏移")
    path = HOME / "D/src/agent_harness/providers/connection.py"
    if digest(path) != read(HOME / "freeze.json")["transport"]:
        raise ValueError("传输策略偏移")
    if arm == "D":
        from agent_harness.providers.connection import ConnectionTransport
    else:
        # 给未修改的 C 注入同一策略；不覆盖其请求、提示、工具协议和生成逻辑。
        ConnectionTransport = runpy.run_path(str(path))["ConnectionTransport"]
    group = EvaluationGroup(id=arm, executor="agent_harness", context_policy="hybrid_budgeted")
    return cfg, Experiment(split="dev", groups=[group], max_model_calls=60, seed=20261211), ConnectionTransport


def make_transport(connection, slot):
    """用冻结的 connection 类创建计数传输，slot 日志只含状态、时刻和序号。"""
    def record(**row):
        """将无正文的事件 row 追加到槽位日志，重启时可据此拒绝再次发单。"""
        with (slot / "requests.jsonl").open("a", encoding="utf8") as stream:
            stream.write(json.dumps(row) + "\n")

    class Restricted(connection):
        """对统一连接策略执行端点、模型和次数的硬性限制。"""

        def __init__(self):
            """新建不读取代理环境的连接池，真实底层不再嵌套重试。"""
            super().__init__(httpx.AsyncHTTPTransport(trust_env=False, retries=0), self.on_retry)
            self.count = 0  # 已接纳生成请求数，附加建连另记。

        def on_retry(self, index, exception):
            """记录本次请求额外建连的序号 index 和异常类型 exception，不保存网络原文。"""
            record(n=self.count, retry=index, exception=exception)

        async def handle_async_request(self, request):
            """核对模型 request 在批准范围内并返回未加工的原始响应流。"""
            if (request.method != "POST" or str(request.url) != ENDPOINT
                    or json.loads(request.content).get("model") != MODEL or self.count >= 60):
                raise ValueError("请求不符合开发协议")
            self.count += 1
            record(n=self.count, started=time.time())
            result = await super().handle_async_request(request)
            record(n=self.count, status=result.status_code, headers_at=time.time())
            return result

    return Restricted()


def check_cleanup(report, summary):
    """核对评分 report 及执行 summary 的清理终态，缺少凭据或任一层未确认时抛出异常。"""
    reasons = [report.get("stop_reason"), summary.get("stop_reason")]
    for row in report.get("trials", []):
        reasons += [row.get("stop_reason"), row.get("grade", {}).get("reason")]
    if "cleanup_unconfirmed" in reasons or summary.get("cleanup_status") not in ("complete", "not_needed"):
        raise RuntimeError("未能确认容器清理")


def check_slot(slot, run_id, report):
    """用 slot 中已执行的 run_id 核验报告 report；鉴权、限流或清理异常时禁止继续派发。"""
    if any(json.loads(line).get("status") in (401, 403, 429)
           for line in (slot / "requests.jsonl").read_text(encoding="utf8").splitlines()):
        raise RuntimeError("模型连接需复核")
    check_cleanup(report, read(slot / "r" / run_id / "summary.json"))


async def trial(index):
    """执行唯一槽位 index；共用官方校验器、独立工作树和从零编号的单次执行计划。"""
    item = schedule()[index]
    key, arm, run_id = item["case"], item["arm"], item["run"]
    env, suite = material(key)
    config, experiment, connection = config_for(arm)
    from agent_harness.evaluation.repository import RepositoryEnvironment
    from agent_harness.evaluation.campaign_budget import atomic_json
    from agent_harness.evaluation.engine import evaluate
    slot = HOME / f"{index:02d}"
    slot.mkdir(parents=True, exist_ok=True)
    if (slot / "requests.jsonl").exists() or (slot / "result.json").exists():
        raise ValueError("已进入过该槽位")
    checked = RepositoryEnvironment.checked
    prepare = RepositoryEnvironment.prepare

    async def isolated(self, argv, seconds=600):
        """统一校验子进程 argv 的 Windows 导入与编码，保留默认超时秒数 seconds。"""
        if argv[0] == str(SWE) and Path(argv[1]).name == "swe_worker.py":
            argv = [argv[0], "-I", "-X", "utf8", *argv[1:]]
        return await checked(self, argv, seconds)

    async def prepared(self, expected=None):
        """核对可选外部 expected 和本轮实际环境，均须与已封存环境完全一致。"""
        if expected is not None and expected != env:
            raise ValueError("外部环境与预检不符")
        actual = await prepare(self, env)
        if actual != env:
            raise ValueError("当前工作树材料与原始记录不一致")
        return actual

    RepositoryEnvironment.checked = isolated
    RepositoryEnvironment.prepare = prepared
    secret = sys.stdin.read().strip()
    if not secret:
        raise ValueError("凭据不可用")

    def progress(report):
        """保存独立评测 report 的编号和状态，可据此恢复未汇总的已终结试次。"""
        atomic_json(slot / "progress.json", dict(id=report["id"], state=report["state"], run=run_id))

    transport = make_transport(connection, slot)
    print("start", index, key, arm, item["repeat"], flush=True)
    report = await evaluate(suite, config, experiment, slot / "r", slot / "w", secret, swe_python=SWE,
                            transport=transport, progress=progress, frozen_schedule=[
                                dict(case_id=key, strategy=arm, repeat=0, run_id=run_id)])
    if not report["trials"] or not transport.count:
        print("stopped before live", index, report["id"], report["stop_reason"], flush=True)
        raise RuntimeError("未进入模型执行")
    row = report["trials"][0]
    receipt = dict(**item, id=report["id"], requests=transport.count, retries=transport.reconnections,
                   execution=row.get("execution_status"), reason=row.get("stop_reason"),
                   grade=row.get("grade", {}).get("status"), tokens=row.get("known_tokens"))
    atomic_json(slot / "result.json", receipt)
    print("end", index, receipt, flush=True)
    check_slot(slot, run_id, report)


def campaign():
    """固定四题三轮的配对顺序，每批两题，独立进程交替启动。一次生成后拒绝重复执行。"""
    secret = sys.stdin.buffer.read()
    if not secret:
        raise ValueError("未读取到已绑定的 ECNU 连接")
    slots = schedule()
    with FileLock(str(HOME / "paired.lock"), timeout=0):
        freeze()
        # 首次退出时已记录槽位，不得在重启后因跳过该槽位而绕过暂停原因。
        for i, item in enumerate(slots):
            slot = HOME / f"{i:02d}"
            if (slot / "result.json").exists():
                receipt = read(slot / "result.json")
                if not all(receipt[k] == v for k, v in item.items()):
                    raise ValueError("槽位回执与冻结计划不符")
                check_slot(slot, item["run"], read(slot / "r/.evaluations" / receipt["id"] / "report.json"))
            elif (slot / "requests.jsonl").exists():
                raise RuntimeError("已有请求缺少终态回执，暂停后续试次")

        def launch(index):
            """启动 index 的隔离解释器，已完结跳过，尚未发单的环境失败允许自动恢复一次。"""
            slot = HOME / f"{index:02d}"
            if (slot / "result.json").exists():
                return
            child_env = {k: v for k, v in os.environ.items() if not k.upper().endswith(("_API_KEY", "_API_TOKEN"))}
            child_env.update(MSWEA_SILENT_STARTUP="1", TEMP=str(ROOT / ".tmp"), TMP=str(ROOT / ".tmp"))
            for attempt in range(2):
                if (slot / "requests.jsonl").exists() or (HOME / "pause").exists():
                    raise RuntimeError("已有发单记录或暂停指令，禁止复跑")
                result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__)),
                                         "worker", str(index)], cwd=ROOT, env=child_env, input=secret)
                if result.returncode == 0:
                    return
                if (slot / "requests.jsonl").exists() or attempt:
                    raise RuntimeError(f"检查试次 {index} 的发单和评分回执")
                time.sleep(4)

        for start in (0, 12):
            if all((HOME / f"{i:02d}/result.json").exists() for i in range(start, start + 12)):
                prepare_images(start, release=True)
                continue
            prepare_images(start)
            # 每题一对 C/D 同时执行；每轮两对。轮内错开启动，等两对均返回清理回执再开下一轮。
            with ThreadPoolExecutor(max_workers=4) as pool:
                for repeat in range(3):
                    first = start + 4 * repeat
                    if (HOME / "pause").exists():
                        return
                    if shutil.disk_usage(ROOT).free < 12 * 1024 ** 3:
                        raise RuntimeError("磁盘空间不足，暂停")
                    tasks = []
                    for i in range(first, first + 4):
                        if not (HOME / f"{i:02d}/result.json").exists():
                            tasks.append(pool.submit(launch, i))
                            time.sleep(4)
                    for task in tasks:
                        task.result()
                    print("round completed", start, repeat + 1, flush=True)
            prepare_images(start, release=True)
        if sum((HOME / f"{i:02d}/result.json").exists() for i in range(len(slots))) != 24:
            raise RuntimeError("缺少试次")


if __name__ == "__main__":
    mode = sys.argv[1]  # freeze 仅封存，check 仅验证加载，paired 从管道读取本地凭据。
    if mode == "freeze":
        freeze()
    elif mode == "check":
        print(config_for(sys.argv[2])[1].groups)
    elif mode == "worker":
        asyncio.run(trial(int(sys.argv[2])))
    elif mode == "paired":
        campaign()
    else:
        raise ValueError("未知动作")
