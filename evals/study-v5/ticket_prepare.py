"""合成工单的黑盒接口和容器预检。不读取题库文件，不启动模型。"""

import argparse
import asyncio
import json
import os
from pathlib import Path, PureWindowsPath
import re
import subprocess
import sys
import time
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry as r

SCHEMA = "study-v5-tickets-1"  # 命题人公开的接口版本。
SUITE = r.TICKETS  # 与主协议一致，由开发期公开的 catalog 独立固定。
PLAN = r.HOME / "ticket-plan.json"  # 不可变容器证书，登记时与宿主驱动一起封存。
MAX_BYTES = 2 * 1024**2  # 含顶层 files 的 UTF-8 JSON 总字节限制。
CONTEXT = "hybrid_budgeted"  # 两个内部组沿用公开仓库评测的上下文策略。
TOOLS = ["read_file", "search_files", "write_file", "edit_file", "run_command"]  # 禁止外接服务和委派。


def canonical(value):
    """将 JSON 值 value 编为与命题契约相同的规范字节，非法数字或字符直接拒绝。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def interface(*args, payload=None):
    """仅以白名单环境调用 args 指定的封存接口。payload 为空时关闭 stdin，否则只传候选字节。

    返回退出码和解码结果。检查失败不向上层转抄题面、验收输出、命令行或子进程异常正文。
    """
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LOCALAPPDATA", "APPDATA",
        "USERPROFILE", "PROGRAMDATA", "HOMEDRIVE", "HOMEPATH", "COMSPEC",
    }}
    cmd = [sys.executable, "-I", "-B", "-X", "utf8", str(r.HOME / "tickets/interface.py"), *args]
    result = subprocess.run(cmd, input=payload if payload is not None else b"", cwd=r.ROOT, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    r.require(result.returncode in (0, 2) and len(result.stdout.splitlines()) == 1, "工单接口通信失败")
    data = json.loads(result.stdout.decode())
    r.require(isinstance(data, dict), "工单回执不是对象")
    if not result.returncode:
        r.require(data.get("schema") == SCHEMA and data.get("suite_sha256") == SUITE, "封存材料身份变化")
    return result.returncode, data


def valid_image(image):
    """核验 image 是完整的小写本机镜像 ID，禁止用可变标签运行。"""
    r.require(re.fullmatch(r"sha256:[0-9a-f]{64}", image), "须提供固定的 Linux 镜像 ID")


def validate_plan(plan):
    """核验 plan 内的目录、全量容器预检和工作树探针，返回题号到公开摘要的映射。"""
    image, catalog, pre = plan["image"], plan["catalog"], plan["preflight"]
    valid_image(image)
    r.require(plan["goal"] == r.GOAL and plan["probe"] is True and
              all(v["schema"] == SCHEMA and v["suite_sha256"] == SUITE for v in (catalog, pre)),
              "预检与封存材料不符")
    rows = {row["ticket_id"]: row for row in catalog["cases"]}
    categories = ("feature", "bugfix", "refactor", "resume")
    r.require(len(rows) == len(catalog["cases"]) == 12
              and all(rows[f"T{i+1:02d}"]["category"] == categories[i // 3] for i in range(12))
              and all(re.fullmatch("[0-9a-f]{64}", row[k]) for row in rows.values()
                      for k in ("baseline_sha256", "issue_sha256")), "工单清单漂移")
    r.require(pre["passed"] is True and pre["image"] == image and pre["mode"] == "container"
              and len(pre["cases"]) == 12 and {v["ticket_id"] for v in pre["cases"]} == rows.keys()
              and all(v["passed"] is True and type(v[k]) is int and v[k] > 0
                      for v in pre["cases"] for k in ("regression_count", "target_count")), "独立工单容器预检未通过")
    return rows


def safe_name(name):
    """验证普通文件或目录的单个 name，拒绝可在 Windows 映射成其他路径、设备或数据流的名称。"""
    r.require(isinstance(name, str) and name and name.isprintable() and not name.endswith((" ", "."))
              and not set(name).intersection('<>:"/\\|?*') and not PureWindowsPath(name).is_reserved(),
              "工单含不安全的文件名")


def fetch(key, row):
    """以已登记的 key 和目录行 row 校验公开文件、题面、类别及字节身份，返回题面和原始文件字典。"""
    code, data = interface("issue", key)
    r.require(not code and row["ticket_id"] == key and all(data[k] == row[k] for k in row), "工单身份不符")
    files, prompt = data["files"], data["problem_statement"]
    r.require(isinstance(files, dict) and files and all(isinstance(v, str) for v in files.values())
              and len({name.casefold() for name in files}) == len(files)
              and r.sha(canonical(files)) == row["baseline_sha256"] and r.sha(prompt.encode()) == row["issue_sha256"]
              and len(canonical({"files": files})) <= MAX_BYTES, "公开工单或基线漂移")
    for name in files:
        safe_name(name)
    return prompt, files


def prepare(image):
    """在现有本机 image 验证命题人基线和参考解、实测命令往返。成功时仅首次生成工单证书。"""
    valid_image(image)
    r.require(not PLAN.exists() and r.digest(r.HOME / "goal.md") == r.GOAL, "已封存预检或目标变化")
    tag = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}} {{.Os}}", "python:3.12-slim"],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30, cwd=r.ROOT)
    r.require(not tag.returncode and tag.stdout.decode().strip() == image + " linux", "本机标签与 Linux 镜像不符")
    code, catalog = interface("catalog")
    r.require(not code, "工单清单不可用")
    sys.path.insert(0, str(r.mount("H0", r.BASE)))
    from ticket_worker import probe

    started = time.monotonic()
    directory = r.HOME / "ticket-preflight" / uuid4().hex
    asyncio.run(probe(directory, image))
    code, pre = interface("preflight", "--image", image)
    plan = dict(goal=r.GOAL, image=image, probe=True, catalog=catalog, preflight=pre,
                seconds=round(time.monotonic() - started, 3))
    r.store(directory / "preflight.json", plan)
    r.require(not code, "独立工单预检失败")
    validate_plan(plan)
    r.store(PLAN, plan)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="固定本机工单镜像并预检，不调用模型。")
    parser.add_argument("--image", required=True)
    prepare(parser.parse_args().image)
    print("ticket-plan", r.digest(PLAN))
