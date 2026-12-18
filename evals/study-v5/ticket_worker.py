"""已封存工单的单试次宿主。仅在 worker 选定并挂载运行版本后导入。"""

import asyncio
import io
import os
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
import time
from uuid import UUID, uuid4

from agent_harness.config import prepare_task
from agent_harness.evaluation import engine
from agent_harness.evaluation.repository import (
    RepositoryCleanupError, RepositoryEnvironment, RepositoryEnvironmentError, RepositoryExecutor,
)
from agent_harness.runtime.runner import run_task
from agent_harness.schemas import RunConfig, RunManifest
from agent_harness.storage.runs import RunStore

import registry as r
import ticket_prepare as tp


def snapshot(root):
    """枚举 root 的全部普通文件字节与目录。拒绝链接、重解析点、额外文件模式或超出传输限制的树。"""
    files, dirs = {}, set()
    size = 0
    pending = [root]
    while pending:
        path = pending.pop()
        info = path.lstat()
        r.require(not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                  and not stat.S_ISLNK(info.st_mode), "工作区包含路径别名")
        if path != root:
            tp.safe_name(path.name)
        name = path.relative_to(root).as_posix()
        if stat.S_ISDIR(info.st_mode):
            dirs.add(name)
            pending.extend(path.iterdir())
            continue
        size += info.st_size
        r.require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and size <= tp.MAX_BYTES
                  and (os.name == "nt" or stat.S_IMODE(info.st_mode) in (0o644, 0o600)),
                  "工作区文件类型、模式或大小不符")
        files[name] = path.read_bytes()
    return files, dirs


def archive(files, dirs):
    """将 files 的原始字节和 dirs 打包为容器输入，固定普通用户和权限，返回 tar 字节。"""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        for name in sorted(dirs) + sorted(files):
            item = tarfile.TarInfo("testbed" if name == "." else "testbed/" + name)
            item.uid = item.gid = 65534
            if name in dirs:
                item.type, item.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(item)
            else:
                item.size = len(files[name])
                tar.addfile(item, io.BytesIO(files[name]))
    return stream.getvalue()


def unpack(raw):
    """校验已停止容器的导出 tar 字节 raw，返回全量文件和目录，不在宿主直接解包不可信归档。"""
    files, dirs, seen = {}, set(), set()
    size = 0
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tar:
        for item in tar:
            base, *parts = item.name.split("/")
            r.require(base == "testbed", "导出路径越界")
            for part in parts:
                tp.safe_name(part)
            name = "/".join(parts) or "."
            r.require(name.casefold() not in seen, "导出路径重复")
            seen.add(name.casefold())
            if item.isdir():
                dirs.add(name)
                continue
            size += item.size
            r.require(parts and item.isfile() and not item.issparse() and item.mode == 0o644
                      and 0 <= item.size and size <= tp.MAX_BYTES, "拒绝非普通文件、模式变化或过大候选")
            files[name] = tar.extractfile(item).read()
    r.require("." in dirs and all(Path(n).parent.as_posix() in dirs for n in files.keys() | dirs),
              "归档缺少工作区目录")
    return files, dirs


def sync(root, before, after):
    """从核验过的 before 到 after 同步本次命令的实际增删改；root 身份或内容变化时拒绝覆盖。"""
    old, previous = before
    files, dirs = after
    r.require(snapshot(root) == before, "命令期间工作树漂移")
    for name in old.keys() - files.keys():
        (root / name).unlink()
    for name in sorted(previous - dirs, reverse=True):
        (root / name).rmdir()
    for name in sorted(dirs - previous):
        (root / name).mkdir()
    for name, content in files.items():
        if old.get(name) != content:
            with (root / name).open("wb" if name in old else "xb") as out:
                out.write(content)
    r.require(snapshot(root) == after, "导出工作树与本地不一致")


class TicketEnvironment(RepositoryEnvironment):
    """复用原仓库工具和有界输出。每条命令使用一次性 Linux 容器，无宿主挂载、环境继承或持久后台进程。"""

    def __init__(self, directory, config, image):
        """绑定私有证据目录 directory、限额 config 与固定 image，不读取试题。"""
        super().__init__({}, directory, config, Path(sys.executable))
        tp.valid_image(image)
        self.image = image  # 仅本机镜像完整 ID，不允许标签回退或拉取。
        self.rejected = False  # 命令生成了无法无损带回的工作树时，禁止把旧副本冒充提交。
        self.failed = False  # 隔离层故障必须停止派发，不能从宿主执行候选补救。

    async def control(self, args, deadline=None):
        """执行可信 Docker 管理参数 args 并返回回执；deadline 为运行单调截止值，清理时传 None。"""
        result = await self.host(["docker", *args], 30, deadline=deadline)
        if (result["exit_code"] != 0 or result.get("error_code") or result.get("output_limit_exceeded")
                or result["cleanup_status"] not in ("complete", "not_needed")):
            raise RepositoryEnvironmentError("工单容器操作失败")
        return result

    async def command(self, path, argv, seconds, *, deadline=None):
        """按原执行器的 argv 和相对目录在隔离环境运行，返回命令回执。

        path 是唯一工作树。seconds 为单命令秒数，deadline 为总运行单调截止值或 None。
        停止容器后才采集候选。命令输出流与归档流分开，避免模型代码伪造宿主传输回执。
        """
        r.require(len(argv) >= 5 and argv[0] == "-c" and argv[2] == "agent", "未知执行器命令格式")
        name = "ah-ticket-" + uuid4().hex
        r.store(self.directory / (name + ".json"), {"image": self.image, "name": name})
        try:
            before = snapshot(path)
            await self.control(["create", "--name", name, "--pull=never", "--network=none", "--cpus=2",
                                "--memory=4g", "--pids-limit=256", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                                "--user=65534:65534", "--env=PYTHONDONTWRITEBYTECODE=1",
                                "--entrypoint=/bin/sh", self.image, "-c",
                                'cd "/testbed/$1" && shift && exec "$@"', *argv[2:]], deadline)
            # 只把普通文件传给完全停止的容器。同步管道在返回前关闭，取消时不会遗留复制线程。
            data = archive(*before)
            timeout = 30 if deadline is None else min(30, deadline - asyncio.get_running_loop().time())
            if timeout <= 0:
                raise TimeoutError
            copied = subprocess.run(["docker", "cp", "-a", "-", name + ":/"], cwd=self.directory,
                                    input=data, timeout=timeout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            r.require(copied.returncode == 0, "无法送入命令工作树")
            result = await self.host(["docker", "start", "-a", name], min(30, seconds), deadline=deadline)
            if result["cleanup_status"] not in ("complete", "not_needed"):
                raise RepositoryCleanupError("命令客户端清理未确认")
            if result.get("timed_out") or result.get("output_limit_exceeded"):
                await self.control(["stop", "--timeout", "0", name], deadline)
                result.update(recovered=True, exit_code=124 if result["timed_out"] else 1)
            state = await self.control(["inspect", "--format", "{{.Image}} {{.State.Status}} {{.State.ExitCode}}",
                                        name], deadline)
            identity, status, exit_code = state["stdout"].strip().split()
            r.require(identity == self.image and status == "exited"
                      and (result.get("recovered") or result["exit_code"] == int(exit_code)), "命令未确认终止")
            output = await self.control(["cp", name + ":/testbed", "-"], deadline)
            raw = self.directory / "processes" / Path(output["stdout_ref"]).relative_to("artifacts")
            try:
                after = unpack(raw.read_bytes())
            except (ValueError, tarfile.TarError):
                self.rejected = True
                raise ValueError("容器工作树无效") from None
            sync(path, before, after)
            return result
        except (OSError, ValueError, subprocess.SubprocessError, RepositoryEnvironmentError):
            if self.rejected:
                raise ValueError("无法无损提交工作树") from None
            self.failed = True
            raise RepositoryEnvironmentError("工单工作树传输失败") from None
        finally:
            try:
                removed = await asyncio.shield(self.control(["rm", "-f", name]))
                r.require(removed["stdout"].strip() == name, "删除回执错位")
                r.store(self.directory / (name + ".removed.json"), {"removed": name})
            except (OSError, ValueError, RepositoryEnvironmentError):
                raise RepositoryCleanupError("工单容器清理未确认") from None


async def probe(directory, image):
    """实测 image 的公开文件读取、创建、修改、删除和清理，证据保存到专用 directory，不接触任何工单。"""
    root = directory / "work"
    root.mkdir(parents=True)
    (root / "initial").write_bytes(b"a\r\n")
    (root / "removed").write_bytes(b"x")
    env = TicketEnvironment(directory / "process", RunConfig(), image)
    code = ("import os, sys, pathlib; assert os.getuid()==65534 and sys.version_info[:2]==(3,12); "
            "p=pathlib.Path; assert p('initial').read_bytes()==b'a\\r\\n'; p('initial').write_bytes(b'b\\n'); "
            "p('created').write_bytes(b'c'); p('removed').unlink()")
    result = await env.command(root, ["-c", "", "agent", ".", "python3", "-c", code], 30)
    r.require(result["exit_code"] == 0 and snapshot(root) == ({"initial": b"b\n", "created": b"c"}, {"."}),
              "工单工作树往返校验失败")


def settings(config):
    """按冻结 config 和原引擎策略生成独立配置。禁止跨题状态、未登记模型、后台工具及预算漂移。"""
    cfg = config.freeze_models().model_copy(deep=True)
    cfg.context = cfg.context.model_copy(update=engine.context_profile(tp.CONTEXT))
    r.require(cfg.provider == "custom-ecnu" and cfg.requested_model == r.MODEL
              and cfg.custom_providers[cfg.provider].endpoint == r.ENDPOINT and not cfg.generation.request_fields()
              and not cfg.role_models and not cfg.memory.capture and not cfg.memory.use and not cfg.skills
              and not cfg.skill_auto and not cfg.mcp_tools and not cfg.auto_repair and cfg.hooks == RunConfig().hooks
              and cfg.tools == tp.TOOLS and cfg.context.max_input_bytes == 262144
              and all(getattr(cfg.limits, k) == v for k, v in r.LIMITS.items()), "工单模型、工具或预算变化")
    engine.check_tools(cfg)
    return cfg


def submit(directory, env, result, root, baseline, plan, key):
    """待 result 终结后固定 root 相对 baseline 的全部变化，按 plan 评分 key，原件写入 directory。

    env 记录隔离和清理结果。不能确认来源时禁止送评，返回空提交和宿主拒绝原因。
    """
    import ticket_receipts as tr

    if result.cleanup_status not in ("complete", "not_needed"):
        return {}, {"host_rejection": "cleanup_unconfirmed"}
    if env.failed:
        return {}, {"host_rejection": "infrastructure"}
    try:
        r.require(not env.rejected, "命令产生无法提交的候选")
        files = {name: data.decode() for name, data in snapshot(root)[0].items()}
        fingerprints = tr.freeze(directory, baseline, files)
    except ValueError:
        return {}, {"host_rejection": "invalid_input"}
    r.store(directory / "submission.json", fingerprints)
    return fingerprints, tr.score(directory, plan, key, fingerprints)


async def ticket(item, slot, config, transport, secret):
    """执行已批准的单一 item，所有原件留在其 slot 中。config 来自已挂载快照。

    只将 worker 传入的 secret 和唯一 transport 交给原生 run_task。返回单试次报告，
    模型终结后才接触独立评分接口。工单包含完整工作树，不启用仅选文件的仓库入口协议。
    """
    from batches import load_batch

    started = time.monotonic()
    batch = load_batch("tickets")
    r.require(item in batch["slots"] and slot == r.TRIALS / item["run"] and item["arm"] in ("H0", "Hstar")
              and batch["sources"][item["arm"]] == item["arm"] and transport is not None and transport.count == 0
              and not (slot / "requests.jsonl").exists() and not (slot / "worker.json").exists(), "工单槽位无效")
    cfg = settings(config)
    plan = r.read(tp.PLAN)
    key, identifier = item["case"], str(uuid4())
    catalog = tp.validate_plan(plan)[key]
    prompt, baseline = tp.fetch(key, catalog)
    runs = slot / "r"
    directory = runs / ".evaluations" / identifier
    directory.mkdir(parents=True)
    # 原生系统提示会列出工作区绝对路径。随机目录与运行、题库、评分目录分离，避免包含任何回执编号。
    root = r.TRIALS.parent / "workspaces" / uuid4().hex
    root.mkdir(parents=True)
    r.require(root.resolve() == root and directory.resolve() == directory, "工作树或证据目录包含链接")
    for name, text in baseline.items():
        with (root / name).open("xb") as output:
            output.write(text.encode())
    r.require(snapshot(root) == ({name: content.encode() for name, content in baseline.items()}, {"."}),
              "基线文件落盘变化")
    r.store(directory / "baseline.json", baseline)
    env = TicketEnvironment(directory / "commands", cfg, plan["image"])
    # 预检可能早于盲测数天。每次发单前确认本机仍持有原镜像，缺失时先停机，不发模型请求。
    image = await env.control(["image", "inspect", "--format", "{{.Id}} {{.Os}}", plan["image"]])
    r.require(image["stdout"].strip() == plan["image"] + " linux", "工单运行镜像已变化")
    executor = RepositoryExecutor(env, root, runs, cfg)
    task = prepare_task(prompt, root, python_executable=sys.executable)
    manifest = RunManifest(run_id=UUID(item["run"]), task=task, config=cfg)
    report = dict(id=identifier, slot=item, catalog=catalog, image=plan["image"], certificate=r.digest(tp.PLAN),
                  mode="injected_transport", trials=[], stop_reason=None, state="running")
    r.store(directory / "protocol.json", report)
    r.store(slot / "progress.json", {"id": identifier, "certificate": report["certificate"]}, replace=True)
    agent_start = time.monotonic()
    outcome = await run_task(manifest, runs, secret, executor=executor, transport=transport,
                             local_progress_enabled=False)
    ended = time.monotonic()
    result = outcome.result
    events = RunStore.read(runs, item["run"]).events
    row = dict(run_id=item["run"], strategy=item["arm"], case_id=key, executor="agent_harness",
               context_policy=tp.CONTEXT, execution_status=result.execution_status, stop_reason=result.stop_reason,
               model_calls=result.model_turns, http_attempts=result.http_attempts, connect_retries=result.connect_retries,
               tool_calls=result.tool_calls, known_tokens=result.usage.total_tokens, usage_complete=result.usage_complete,
               preparation_seconds=agent_start - started, agent_seconds=ended - agent_start,
               context_actions=[e.payload.get("kind") for e in events if e.type == "context_action"],
               **engine.trial_tool_evidence(events), **engine.trial_timing_evidence(events),
               **engine.trial_input_evidence(events))
    r.store(directory / "execution.json", row)
    run = runs / item["run"]
    report.update(manifest_sha256=r.digest(run / "run.json"), events_sha256=r.digest(run / "events.jsonl"),
                  commands={p.name: r.digest(p) for p in env.directory.glob("ah-ticket-*.json")})
    fingerprints, grade = submit(directory, env, result, root, baseline, plan, key)
    r.store(directory / "grade.json", grade)
    row.update(submission=fingerprints, grading_seconds=time.monotonic() - ended)
    report.update(state="completed", trials=[row], grade_sha256=r.digest(directory / "grade.json"))
    if grade.get("host_rejection") or grade.get("code") == 2:
        report.update(state="stopped", stop_reason=grade.get("host_rejection") or grade["receipt"]["reason"])
    r.store(directory / "report.json", report)
    return report
