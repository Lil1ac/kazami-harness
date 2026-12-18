"""对照实验的运行适配层。复用真实工单入口和执行循环，宿主从不运行候选代码。"""

import asyncio
from hashlib import sha256
import subprocess
import sys
from types import SimpleNamespace
from uuid import UUID, NAMESPACE_URL, uuid5

import protocol as u
from protocol import p, r, tp

from agent_harness.runtime import runner
from agent_harness.runtime.verifier import Verifier
from agent_harness.schemas import IssueSnapshot, VerifierSpec
from agent_harness.execution.scheduling import HostLimits
from agent_harness.work.tasks import TaskError
from agent_harness.projects import issue_checks
import ticket_worker as tw

snapshot_all = tw.snapshot  # 固定原归档器，沿用文件类型、大小和链接防护。
unpack_all = tw.unpack  # 先由原实现核验 tar，再检查宿主保留目录。


def public_tree(root):
    """从 root 提取经验证的公开工作树，剔除 Git 内部文件；返回字节字典和目录集合。"""
    files, dirs = snapshot_all(root)
    return ({k: v for k, v in files.items() if k.split("/")[0].casefold() != ".git"},
            {k for k in dirs if k.split("/")[0].casefold() != ".git"})


def unpack(raw):
    """验证容器导出 raw；拒绝 Git 控制目录、应用设置或 Windows 短路径别名，返回普通工作树。"""
    files, dirs = unpack_all(raw)
    for name in files.keys() | dirs:
        for part in name.split("/"):
            r.require(part.casefold() not in {".git", ".agents", ".codex"} and "~" not in part,
                      "导出含控制目录或路径别名")
    return files, dirs


def initialize(root, baseline):
    """将公开的 baseline 写入全新 root，用固定无身份信息的 Git 提交建立基线，返回提交哈希。"""
    u.write_files(root, baseline)

    def git(*args):
        """在未运行模型的新目录执行固定参数 args，返回标准输出，失败不回显文件内容。"""
        proc = subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "core.hooksPath=NUL",
                               "-c", "commit.gpgsign=false", "-c", "user.name=Offline",
                               "-c", "user.email=offline@example.invalid", *args],
                              cwd=root, capture_output=True, stdin=subprocess.DEVNULL, timeout=20,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        r.require(proc.returncode == 0, "无法创建公开工单基线 " + args[0])
        return proc.stdout.decode().strip()

    git("init", "-q", "--template=")
    git("config", "core.autocrlf", "false")
    git("add", "--", *sorted(baseline))
    git("commit", "-qm", "public baseline")
    r.require(public_tree(root) == ({k: v.encode() for k, v in baseline.items()}, {"."}), "基线落盘变化")
    return git("rev-parse", "HEAD")


class Connection:
    """只提供已核对的一张工单和一个模型版本，不访问任何工作台项目或用户历史。"""

    def __init__(self, key, config, transport, secret):
        """绑定题号 key、冻结 config、传输 transport 与内存凭据 secret，不向子工具传递。"""
        self.key = key  # 不接受题号切换。
        self.run_config = config  # 主修复与理解共用配置。
        self._model_client = None  # 走原生工单理解客户端。
        self._transport = transport  # 一次性 HTTPS 计量器或本地自测替身。
        self._secret = secret  # 仅模型客户端可读。
        self.issue_book = self  # 只实现单题 preset 校验。
        self.coordinator = SimpleNamespace(limits=HostLimits(asyncio.Semaphore(1), asyncio.Semaphore(1)))

    def preset(self, project_id):
        """核对 project_id 与该公开工单一致；错误时中止。"""
        r.require(project_id == self.key, "项目错位")

    def check_model_versions(self, versions):
        """核验调用时版本字典 versions，拒绝临时覆盖。"""
        r.require(versions == self.run_config.model_versions(), "模型版本变化")

    def api_key(self, config):
        """仅为原 ECNU 配置 config 返回进程内凭据，禁止代理和换模型。"""
        r.require(config.requested_model == p.MODEL and config.custom_providers[config.provider].endpoint == p.ENDPOINT,
                  "工单理解端点变化")
        return self._secret


class Baseline:
    """向原生普通工单复现提供当前隔离检出的基线标识。"""

    def __init__(self, run, commit):
        """保存唯一运行 run 及其只读基线 commit。"""
        self.run = run  # 运行 UUID。
        self.commit = commit  # 独立仓库的初始提交。

    def get(self, run_id):
        """按 run_id 返回基线引用；跨运行读取抛出异常。"""
        r.require(str(run_id) == self.run, "错误的基线归属")
        return SimpleNamespace(base_commit=self.commit)


class ContainerProcess:
    """将固定的公开回归和行为示例交给断网执行器，不将宿主环境传入容器。"""

    def __init__(self, env, root, command):
        """将 env 限制到目录 root 及命令 command，任何漂移都停止。"""
        self.env = env  # 已核对镜像的无网络运行器。
        self.root = root  # 该次运行唯一可复制的工作区。
        self.command = command  # 首项必须为镜像内的 python。

    async def run(self, argv, cwd, *, timeout_seconds, **options):
        """将已核对 argv 在 cwd 执行至多 timeout_seconds 秒，忽略宿主 options 并返回进程记录。"""
        r.require(cwd == self.root and argv[1:] == self.command[1:] and self.command[0] == "python"
                  and 0 < timeout_seconds <= 30, "未登记的公开测试")
        result = await self.env.command(cwd, ["-c", "", "agent", ".", *self.command], timeout_seconds)
        # 原始输出保存在命令证据目录，不把容器管理器的文件伪装为产品的运行附件。
        return {k: v for k, v in result.items() if k not in {"stdout_ref", "stderr_ref"}}


def install(env, root):
    """在该单次进程安装 env 的隔离适配，仅允许 root 的公开回归，返回后即可进入原生循环。"""
    tw.snapshot, tw.unpack = public_tree, unpack

    class IsolatedVerifier(Verifier):
        """保留原生证据及指纹逻辑，只替换宿主进程执行后端。"""

        def __init__(self, limits, run_dir):
            """用原生预算 limits 与运行目录 run_dir 初始化，立即绑定断网进程。"""
            super().__init__(limits, run_dir)
            self._process = ContainerProcess(env, root, u.SMOKE)  # 禁止在宿主执行任何候选。

    runner.Verifier = IsolatedVerifier


async def make_issue(item, prompt, cfg, intake, secret):
    """对 item 中 B 组使用 intake 按 cfg 理解公开 prompt；secret 只传给连接。返回工单及人工介入计数。"""
    key, arm = item["case"], item["arm"]
    criterion, _ = u.PROBES[key]
    facts = dict(actual=prompt.splitlines()[0], expected=prompt.split("\n", 1)[1].strip(),
                 criteria=[dict(id="case-1", text=criterion, checks=["行为"])])
    commands = {"行为": u.probe(key)}
    info = dict(intake="manual", questions=0, bindings=1, manual=1)
    if arm == "C":
        facts["verification_mode"] = "strict"
    if arm == "B":
        from agent_harness.issues.intake import understand, IntakeRequest
        manager = Connection(key, cfg, intake, secret)
        try:
            reply = await understand(manager, IntakeRequest(project_id=key, description=prompt))
            draft = reply["draft"]
            info = dict(intake="extracted" if draft else "questions", questions=len(reply["questions"]),
                        bindings=0, manual=int(draft is None))
        except TaskError as error:
            # 只有已收到正常响应的结构错误允许人工回填，传输错误不触发第二次付费尝试。
            if error.code not in {"issue_interpretation", "analysis_failed"} or intake.codes != [200] or not intake.account:
                raise
            draft = None
            info = dict(intake="invalid", questions=0, bindings=0, manual=1)
        commands = {}
        facts["criteria"][0]["checks"] = []
        facts = draft or facts
    digest = sha256(tp.canonical([r.read(tp.PLAN)["image"], u.SMOKE, commands])).hexdigest()
    return IssueSnapshot(id=uuid5(NAMESPACE_URL, item["run"]), revision=1, description=prompt, commands=commands,
                         environment_digest=digest, timeout_seconds=30, **facts), info


def task_config(arm, root, issue, cfg):
    """按 arm 选择 root 上的真实工单流程，使用冻结 issue 和 cfg；返回任务及共用预算的配置。"""
    task = tw.prepare_task(issue.description, root, python_executable=sys.executable).model_copy(update={"issue": issue})
    if arm == "B":
        from agent_harness.issues.discovery import discover
        task = discover(task, cfg, repeat_limit=2)
        r.require(task.issue_workflow.source == "discovered" and task.issue_workflow.command == u.SMOKE
                  and task.issue_workflow.tests == ["test_smoke.py"] and not task.issue_build,
                  "普通工单没有自动发现既有回归")
        cfg = cfg.model_copy(update={"auto_repair": True})
    else:
        spec = VerifierSpec(kind="project_tests", argv=[sys.executable, *u.SMOKE[1:]], cwd=root, timeout_seconds=30)
        task = task.model_copy(update={"verifier": spec})
    return task, cfg


async def differential(env, directory, item, cfg, baseline, candidate):
    """在 env 分别核对 baseline 与 candidate，使用 item 对应公开入口和 cfg 限额；独立证据写入 directory。"""
    args = u.probe(item["case"])
    receipts = []
    for label, files in (("before", baseline), ("after", candidate)):
        work = directory / label
        if not files or any("/" in name or name.startswith(".") for name in files):
            return dict(status="blocked", reason="out_of_scope")
        # 基线先入库，未受信的修改只写普通工作树。原生验收必须能在检查前后核对 Git 内容指纹。
        initialize(work, baseline)
        tw.sync(work, public_tree(work), ({k: v.encode() for k,v in files.items()}, {"."}))
        verifier = Verifier(cfg.limits, directory)
        verifier._process = ContainerProcess(env, work, args)  # 与项目回归使用同一隔离边界。
        spec = VerifierSpec(argv=[sys.executable, *args[1:]], cwd=work, timeout_seconds=30)
        result = await verifier.run(spec, work, UUID(item["run"]))
        r.put(directory / (label + ".json"), result.model_dump(mode="json"))
        receipts.append(result)
    status, reason = issue_checks._outcome(*receipts, changed_check=False)
    return dict(status=status, reason=reason, before=receipts[0].status, after=receipts[1].status)

