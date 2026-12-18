"""逐题隔离预检。只允许已登记的公开官方镜像，试次和验收共用相同工作区约束。"""

import asyncio
from contextlib import contextmanager
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

from filelock import FileLock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import roster as r

FIRST = "django__django-16145"  # 本轮登记前已单独拉取的第一道开发题。
FIRST_SHA = "sha256:73759043f4e93113d3ca4315967a25bd69a6bb516082eb62e61b2a0cd5707662"  # 首次拉取后实际核对的 ID。
DECISIONS = r.HOME / "checks-frozen"  # 仅接受在冻结核心下重新完成的预检，早期混合版本留档。
IMAGES = r.HOME / "images"  # 初始镜像清单之外的本轮下载记录。
LIMITS = dict(max_model_turns=60, max_tool_calls=40, max_http_attempts_per_turn=1,
              model_turn_timeout_seconds=120, command_timeout_seconds=30, run_timeout_seconds=1200,
              model_max_output_tokens=4096)  # 三组及无模型预检的共同限额。
MODEL = "ecnu-plus"  # 经用户批准的项目内 ECNU 模型别名。
ENDPOINT = "https://chat.ecnu.edu.cn/open/api/v1/chat/completions"  # 只允许向该地址发出真实推理。


def config():
    """返回冻结的实验配置，不读取日常工作台的私有工具、记忆或凭据。"""
    from agent_harness.config import load_config
    provider = dict(name="华东师范大学（ECNU）", base_url=ENDPOINT.removesuffix("/chat/completions"),
                    api_key_env="CHATECNU_API_KEY", default_model=MODEL)
    cfg = load_config(None, dict(provider="custom-ecnu", requested_model=MODEL,
        custom_providers={"custom-ecnu": provider}, memory=dict(use=False, capture=False),
        tools=["read_file", "search_files", "write_file", "edit_file", "run_command"],
        permission_policy=dict(command="allow", verification="allow"), limits=LIMITS))
    r.require(cfg.custom_providers[cfg.provider].endpoint == ENDPOINT and cfg.requested_model == MODEL
              and cfg.context.max_input_bytes == 262144 and not cfg.generation.request_fields(), "模型配置发生变化")
    return cfg


def healthy():
    """检查专属暂停标记与最低可用容量，失败保留全部已取得的证据。"""
    r.require(not (r.HOME/"frozen.pause").exists(), "本批已暂停")
    r.require(shutil.disk_usage(r.ROOT).free > 10*2**30 and shutil.disk_usage("C:/").free > 7*2**30,
              "工作盘余量不足，请核对")


def tag(key):
    """返回合法实例号 key 对应的官方标签。"""
    r.require(r.KEY.fullmatch(key), "不合规镜像名")
    return "swebench/sweb.eval.x86_64." + key.lower().replace("__", "_1776_") + ":latest"


def image_id(label):
    """核对 label 的配置 ID，明确不存在时返回空，工具错误向上传递。"""
    proc = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", label], capture_output=True, timeout=60)
    if proc.returncode and any(s in proc.stderr.lower() for s in (b"no such image", b"no such object")):
        return None
    proc.check_returncode()
    value = proc.stdout.decode().strip()
    r.require(len(value) == 71 and value.startswith("sha256:"), "镜像 ID 异常")
    return value


def pull(key, folder):
    """下载公开题 key 的镜像到 Docker，在 folder 分次记录日志。网络失败不跳题。"""
    for n in range(6):
        healthy()
        log = folder / (uuid4().hex + ".log")
        with log.open("xb") as out:
            p = subprocess.run(["docker", "pull", tag(key)], stdout=out, stderr=out, timeout=1200)
        if not p.returncode:
            return image_id(tag(key))
        tail = log.read_bytes()[-1024:].lower()
        if b"manifest unknown" in tail or b"manifest for " in tail and b"not found" in tail:
            return None
        if b"toomanyrequests" in tail or b"rate limit" in tail:
            raise RuntimeError("公开镜像仓库限流 " + key)
        if n < 5:
            time.sleep(5*(n+1))
    raise RuntimeError("请检查镜像下载日志 " + key)


def ownership(key, expected=None, release=False):
    """准备已冻结的 key 镜像，核对 expected 指纹；release 只回收本轮所有且未占用的同一标签。"""
    label = tag(key)
    folder = IMAGES/key
    folder.mkdir(exist_ok=True, parents=True)
    initial = (r.HOME/"initial-images.txt").read_text(encoding="utf-8-sig")
    r.require(len(initial.splitlines()) > 0, "缺少原始 Docker 清单")
    with FileLock(str(folder/"state.lock"), timeout=1250):
        path = folder/"receipt.json"
        live = image_id(label)
        receipt = r.read(path) if path.is_file() else {}
        owned = receipt.get("owned", False)
        if not receipt and key == FIRST and live == FIRST_SHA and label not in initial and live not in initial:
            owned = True
            r.put(path, dict(owned=True, image=live, tag=label, acquired=time.time()))
        elif owned:
            r.require(receipt["image"] == live and receipt["tag"] == label, "镜像身份变化 " + key)
        if release:
            if not owned:
                return live
            r.require(live and label not in initial and live not in initial and (not expected or expected == live),
                      "禁止回收初始或其他镜像")
            refs = subprocess.check_output(["docker", "ps", "-aq", "--filter", "ancestor=" + live], timeout=40)
            r.require(not refs.strip() and image_id(label) == live, "镜像仍在使用 " + key)
            subprocess.run(["docker", "image", "rm", "--no-prune", label], check=True, timeout=240,
                           stdout=subprocess.DEVNULL)
            r.require(image_id(label) is None, "标签未回收 " + key)
            r.put(path, dict(owned=False, image=live, tag=label, released=time.time()), update=True)
            return live
        healthy()
        if live is None:
            r.require(label not in initial, "外部镜像被移除，暂停")
            live = pull(key, folder)
            if not live:
                return None
            r.put(path, dict(owned=live not in initial, image=live, tag=label, acquired=time.time()), update=True)
        r.require(not expected or live == expected, "镜像与证书不符 " + key)
        return live


def material(order, key):
    """只读取 order 中 key 对应的冻结题面与评分档案，返回套件路径。"""
    row = order["catalog"][key]
    folder = r.HOME/"cases"/key
    for kind in ("suite", "record"):
        r.require(r.digest(folder/(kind+".json")) == row[kind], "冻结材料改变 " + key)
    return folder/"suite.json"


@contextmanager
def workspace():
    """提供本轮独占的短路径子目录，只清理上下文自身建立的可还原工作副本。"""
    root = (r.HOME/"w").resolve()
    r.require(root == r.HOME/"w" and root.is_relative_to(r.HOME), "临时目录越界")
    root.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=root, prefix="w") as folder:
        target = Path(folder).resolve()
        r.require(target.parent == root and target == Path(folder), "临时目录身份异常")
        yield target


def trim(folder, key):
    """在原始独立评分落盘后释放本次 folder 的可再生成源码归档，不删除评分、日志或候选。"""
    base = folder/"environments"/key
    r.require(folder.parent == r.RUNS/".evaluations" and base.resolve() == base and r.KEY.fullmatch(key),
              "证据目录异常")
    for name in ("source.tar", "baseline.git.tar", "image-files.tar"):
        path = base/name
        if path.exists():
            r.require(path.is_file() and path.resolve() == path, "归档路径异常")
            path.unlink()


async def preflight(order, key, image):
    """为 key 执行原版、参考解和工作区核验，使用已锁定 image。返回不可变证书索引。"""
    from agent_harness.evaluation.engine import evaluate
    from agent_harness.evaluation.preflight import make_certificate
    from agent_harness.evaluation.models import Experiment, preset_groups
    exp = Experiment(split=order["catalog"][key]["split"], groups=preset_groups(["hybrid_budgeted"]))
    with workspace() as work:
        report = await evaluate(material(order, key), config(), exp, r.RUNS, work, "",
                                preflight_only=True, swe_python=r.SWE)
    rid = report["id"]
    folder = r.RUNS/".evaluations"/rid
    r.require(report["mode"] == "preflight" and not report["trials"] and not report.get("active_trial")
              and not (report.get("budget") or {}).get("calls_admitted", 0), "预检异常")
    if report["state"] != "preflight_passed":
        if report["stop_reason"] != "invalid_case":
            raise ValueError("基础设施异常 " + key + " " + rid + " " + str(report.get("preflight_error",{}))[:240])
        trim(folder, key)
        return dict(case=key, status="rejected", reason="invalid_case", report=rid)
    cert = make_certificate(folder)
    file = folder/"preflight-certificate.json"
    env = cert["environments"][key]
    r.require(cert == r.read(file) and env["image_id"] == image and env["image"] == tag(key)
              and env["network"] == "none" and env["grader"] == "swebench==4.1.0", "证书不匹配")
    trim(folder, key)
    return dict(case=key, status="passed", report=rid, image=image, certificate=r.digest(file))


def check(order, key):
    """计算或读取 key 的无模型证书，失败区分确定性无效与可恢复基础设施问题。"""
    DECISIONS.mkdir(exist_ok=True)
    with FileLock(str(DECISIONS/(key+".lock")),timeout=3600):
        return check_locked(order,key)


def check_locked(order, key):
    """在固定题单 order 持有 key 专锁期间复用或生成一份证书，避免并行分片重复启动。"""
    path = DECISIONS/(key+".json")
    if path.exists():
        return r.read(path)
    healthy()
    print("checking",key,flush=True)
    image = ownership(key)
    decision = (asyncio.run(preflight(order,key,image)) if image
                else dict(case=key, status="rejected", reason="missing_manifest"))
    r.put(path,decision)
    print(decision["status"],key,flush=True)
    return decision


def prepare(stage, limit):
    """按 stage 的固定顺序执行至多 limit 个开发或正式预检；每个新的决定都可断点恢复。"""
    r.require(stage in {"dev","formal","ablation"}, "未知阶段")
    order = r.registry()
    previous = None
    for _ in range(limit):
        decisions = {p.stem:r.read(p) for p in DECISIONS.glob("*.json")}
        invalid = {k for k,v in decisions.items() if v["status"] != "passed"}
        formal, pool = r.choose(order, invalid)
        ids = r.DEV if stage == "dev" else formal
        if stage == "ablation":
            from freeze import load
            frozen = load("formal")["checks"]
            ids = [k for k in order["catalog"] if k not in invalid and k not in frozen and k not in r.DEV][:24]
        todo = [k for k in ids if k not in decisions]
        if not todo:
            r.require(not invalid.intersection(ids), "开发题未通过")
            print(stage,"ready",len(ids),flush=True)
            break
        key = todo[0]
        decisions[key] = check(order,key)
        # 先取得下一镜像再移除上题标签，共享的底层在连续预检间保留。
        if previous and stage != "dev":
            ownership(previous,release=True)
        previous = key
    if previous and stage != "dev":
        ownership(previous,release=True)


if __name__ == "__main__":
    from freeze import mount
    mount(r.HOME, r.read(r.HOME/"sources.json"))
    # 开发题和从未使用的正式题互斥，可同时准备，正式和消融共享资格表锁。
    name = "preflight.lock" if sys.argv[1] == "dev" else "holdout.lock"
    with FileLock(str(r.HOME/name),timeout=0):
        prepare(sys.argv[1], int(sys.argv[2]) if len(sys.argv)>2 else 300)
