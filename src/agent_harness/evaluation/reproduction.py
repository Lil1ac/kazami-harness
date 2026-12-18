"""冻结 Agent 自选入口用例，在干净镜像复跑基线及实际交付补丁。"""

import asyncio
import hashlib
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import subprocess

from agent_harness.evaluation.public_comparison import classify, public_observation, test_command


DEFAULT_SCRIPT = "harness-repro.py"  # 所有仓库工具使用同一个工作区根目录相对路径。
OBSERVATION_EXAMPLE = (
    "把 actual 设为真实操作结果、expected 设为预期值，脚本末尾写入：\n"
    'import json\nchecks = {"操作": {"actual": actual, "expected": expected}}\n'
    'print("HARNESS_OBSERVATIONS", json.dumps(checks))\n'
    'raise SystemExit(int(any(v["actual"] != v["expected"] for v in checks.values())))'
)  # 失败后直接提供可执行的规范收尾，避免模型自行猜测返回码。

GUIDE = (
    "仓库工具统一使用根目录相对路径，run_command 的 cwd 为 .。\n"
    "1. 用 write_file 写独立脚本 harness-repro.py，调用 issue 的实际入口。页面用测试客户端请求真实路由，"
    "命令行用实际命令，覆盖相关状态，保留设置错误的 traceback。"
    + OBSERVATION_EXAMPLE +
    '\n2. argv=["harness-reproduce","harness-repro.py"] 在干净基线复现。脚本变化后重新登记。'
    '\n3. 改源码后若已有公开测试失败，用 argv=["harness-compare","pytest","tests/test_x.py::test_name","源码相对路径",...]'
    ' 或 ["harness-compare","django","app.tests.Class.test_name","源码相对路径",...] 做干净对照。'
    '\n4. argv=["harness-deliver","源码相对路径",...] 仅选交付文件，复跑冻结用例。按证据交付，未验证时说明阻碍。'
)  # 所有仓库共享，仅说明协议，不含题目答案。


def relative_file(path: str) -> str:
    """规范化仓库文件 path 并返回 POSIX 路径，拒绝盘符、越界、控制字符及 Git 内部路径。"""
    name = PurePosixPath(path)
    if (not name.parts or name.is_absolute() or PureWindowsPath(path).anchor or "\\" in path
            or any(part.casefold() in {"..", ".git"} for part in name.parts) or not path.isprintable()):
        raise ValueError(f"请使用仓库根目录相对路径，例如 {DEFAULT_SCRIPT}。不要传入绝对路径或上级目录。")
    return name.as_posix()


def digest_bytes(data: bytes) -> str:
    """返回 data 原始字节的 SHA-256，用于绑定用例及候选版本。"""
    return hashlib.sha256(data).hexdigest()


def patch_paths(patch: str) -> list[str]:
    """解析 patch 的真实路径，支持空格或非 ASCII 名称，空补丁返回空列表。"""
    if not patch:
        return []
    output = subprocess.run(["git", "apply", "--numstat", "-z"], input=patch.encode(), capture_output=True, check=True)
    return [line.split(b"\t", 2)[2].decode("utf-8") for line in output.stdout.split(b"\0") if line]


def entry_requirement(issue: str, repo: str) -> tuple[str, str]:
    """按原始 issue 的操作描述和 repo 选择可观测边界；不明确时返回自选用例。"""
    title = issue.partition("\n")[0].lower()
    if repo == "django/django":
        boundary = issue.lower()
        if (re.search(r"\b(?:admin|useradmin|modeladmin|adminsite)\b", title)
                and re.search(r"display|render|page|form|view|widget|readonly", boundary)):
            return "admin", ""
    if re.search(r"\b(?:web page|http request|change page|change list page)\b", title):
        return "http", ""
    command = re.search(r"(?:^|\n|[\x60$])\s*(?:python(?:3)?\s+(?:-m\s+)?)?(manage\.py|django-admin|sphinx-build|pytest|pylint)\s+(?:--?[\w-]+|[\w.-]+)", issue)
    if command and re.search(r"\b(?:cli|command|invocation|command.line)\b", title):
        return "cli", command.group(1)
    symbols = set(re.findall(r"(?<![\w.])([A-Za-z]\w*(?:\.[A-Za-z]\w*)+)\s*\(", issue.partition("\n")[0]))
    if len(symbols) == 1:
        symbol = symbols.pop()
        owner = symbol.split(".")[0]
        if owner[0].isupper() or owner == repo.split("/")[-1].replace("-", "_"):
            return "api", symbol
    return "self", ""


def matching_entries(output: str, kind: str, target: str) -> list[dict]:
    """从 output 读取单条解释器回执，按 kind 和 target 返回真正命中的路由或命令。"""
    traces = [line[len("HARNESS_ENTRY_TRACE "):] for line in output.splitlines()
              if line.startswith("HARNESS_ENTRY_TRACE ")]
    if len(traces) != 1:
        return []
    try:
        rows = json.loads(traces[0])
    except ValueError:
        return []
    if not isinstance(rows, list):
        return []
    rows = [row for row in rows if isinstance(row, dict)]
    if kind == "cli":
        return [row for row in rows if target in (row.get("command") or [])]
    if kind == "api":
        return [row for row in rows if row.get("symbol") == target]
    return [row for row in rows if row.get("method") and row.get("path") and isinstance(row.get("status"), int)
            and (kind == "http" or row.get("admin") is True)]


def coverage_review(kind: str, candidate: dict) -> str | None:
    """对已经通过的页面断言检查覆盖宽度；仅检验一个页面结果时返回一次收尾建议。"""
    observations = candidate.get("observations", {})
    if kind not in {"http", "admin"} or candidate["status"] != "passed" or len(observations) != 1:
        return None
    only = next(iter(observations))[:180]
    detail = ("可编辑控件与只读展示可能走不同代码。请从页面模板或组件调用处确认两条路径，"
              "用同一业务值核对各自实际显示的文本。" if kind == "admin" else
              "请从同一路由的页面代码确认不同状态是否走不同处理路径，核对相关响应。")
    return (f"当前通过的页面断言只有一项：{only}。{detail}"
            "有另一条相关路径就扩展用例并重跑；只有一种适用状态时，交付中说明源码依据。")


def observation(result: dict, output: str) -> dict:
    """从真实进程 result 与完整 output 提取业务观察；缺失、超时或退出码不一致标为执行错误。"""
    code = result.get("exit_code")
    fact = {"status": "error", "exit_code": code, "output": output[-4000:]}
    rows = [line.removeprefix("HARNESS_OBSERVATIONS ") for line in output.splitlines()
            if line.startswith("HARNESS_OBSERVATIONS ")]
    if code not in (0, 1) or result.get("timed_out") or result.get("output_limit_exceeded"):
        return {**fact, "reason": "process_error", "next_action": "检查脚本异常、导入、超时或输出限制。修复后重新登记。"}
    if len(rows) != 1:
        return {**fact, "reason": "observation_count", "next_action": "只输出一行 HARNESS_OBSERVATIONS。"
                + OBSERVATION_EXAMPLE}
    try:
        values = json.loads(rows[0])
    except (ValueError, RecursionError):
        return {**fact, "reason": "observation_json", "next_action": "观察值必须是有效 JSON。" + OBSERVATION_EXAMPLE}
    if not isinstance(values, dict) or not values or any(
        not name.strip() or not isinstance(pair, dict) or set(pair) != {"actual", "expected"} for name, pair in values.items()
    ):
        return {**fact, "reason": "observation_shape", "next_action": "每项观察均需 actual 和 expected。" + OBSERVATION_EXAMPLE}
    passed = all(pair["actual"] == pair["expected"] for pair in values.values())
    if code != int(not passed):
        return {**fact, "reason": "observation_exit", "next_action": "结果符合预期时退出 0，否则退出 1。" + OBSERVATION_EXAMPLE}
    fact.update(status="passed" if passed else "failed", observations=values)
    return fact


async def replay(environment, script: bytes, patch: str, folder: Path, seconds: float,
                 requirement: tuple[str, str] = ("self", ""), *, public_test: tuple[str, str] | None = None) -> dict:
    """在 environment 的干净镜像内验证 patch，把日志存入独立 folder，返回可核对的结果。

    seconds 为单次容器限时秒数。默认执行冻结的 script 并核验 requirement 指定的入口（默认自选）。
    public_test 非空时只运行其指定的公开运行器和单个测试选择器，不挂载脚本或任何评分材料。
    """
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "candidate.patch").write_bytes(patch.encode())
    shell = """set -e
exec 2>&1
source /opt/miniconda3/bin/activate testbed
export PYTHONIOENCODING=utf-8
cd /testbed
git reset --hard "$1" >/dev/null
rm -rf -- /testbed/.git
mkdir /testbed/.git
tar -xf /harness-baseline.tar -C /testbed/.git
if [ -s /probe/candidate.patch ]; then git apply /probe/candidate.patch; fi
export PYTHONPATH="/testbed:/testbed/src${PYTHONPATH:+:$PYTHONPATH}"
"""
    # 同一只读观察器在基线、候选上使用相同参数；业务断言仍由用例执行。
    kind, target = requirement
    mounts = []
    sources = [(folder / "candidate.patch", "/probe/candidate.patch"),
               (environment.directory / "baseline.git.tar", "/harness-baseline.tar")]
    if public_test:
        command, test_file = test_command(*public_test, environment.record["repo"])
        # 仅接受基线内受版本控制且候选未改动的公开测试文件。选择器永远只作为 argv 传入。
        shell += """git ls-files --error-unmatch -- "$2" >/dev/null || exit 96
git diff --quiet HEAD -- "$2" || exit 96
shift 2
exec "$@"
"""
        args = [test_file, *command]
    else:
        (folder / "repro.py").write_bytes(script)
        sources.append((folder / "repro.py", "/probe/repro.py"))
        args = [kind, target]
        if kind != "self":
            sources.append((Path(__file__).with_name("entry_observer.py"), "/probe/observe.py"))
            shell += 'exec python /probe/observe.py /probe/repro.py "$2" "$3"'
        else:
            shell += "exec python /probe/repro.py"
    for source, mountpoint in sources:
        mounts.extend(["--mount", f"type=bind,source={source.resolve()},target={mountpoint},readonly"])
    result = await environment.container(["-c", shell, "repro", environment.record["base_commit"], *args], mounts, seconds)
    output = environment.full_stdout(result) + result.get("stderr", "")
    (folder / "output.txt").write_text(output, encoding="utf-8")
    if public_test:
        fact = public_observation(*public_test, result, output)
        if fact["status"] == "unknown":
            fact["output"] = output[-600:]
    else:
        fact = {**observation(result, output), "script_sha256": digest_bytes(script), "command": "python /probe/repro.py"}
        if kind != "self":
            fact["observed_entries"] = matching_entries(output, kind, target)
    fact["patch_sha256"] = digest_bytes(patch.encode())
    (folder / "result.json").write_text(json.dumps(fact, ensure_ascii=False, indent=2), encoding="utf-8")
    return fact


class RepositoryDelivery:
    """持有一次试次的冻结脚本、选择的补丁及最近一次入口证明。"""

    def __init__(self, environment, workspace: Path, folder: Path, issue: str = ""):
        """绑定独占 workspace 和宿主证据 folder；不启动容器，也不接触评分答案。"""
        self.environment = environment  # 运行与独立复验共用不可变镜像。
        self.workspace = workspace  # 当前唯一工作树。
        self.folder = folder  # 真实报告旁的私有证据目录。
        self.script = b""  # 最近成功读取的用例字节。
        self.selected: tuple[str, ...] = ()  # 空表示尚未确认交付清单。
        self.fact: dict = {}  # 前端及收尾共享的最近入口回执。
        self.attempt = 0  # 防止后续复验覆盖旧的失败输出。
        self.requirement = entry_requirement(issue, environment.record["repo"]) if issue else ("self", "")  # 入口类型与目标名。
        self.progress: list[dict] = []  # 来源于当前工作树的阶段检查，保留在送评报告中。
        self.repro_paths: set[str] = set()  # 明确登记过的仓库脚本，与普通产品源码分开统计。
        self.baseline_reuses = 0  # 同一试次内复用有效基线的次数。
        self.recoveries: list[dict] = []  # 已完成清理并恢复工作树的命令中断。
        self.comparisons: dict[tuple[str, str, str], dict] = {}  # 按补丁指纹、运行器和公开测试隔离对照。

    async def register(self, seconds: float, path: str | None = None) -> dict:
        """按秒数 seconds 读取根目录相对路径 path 的脚本并返回基线。None 使用默认文件，非法路径抛 ValueError。"""
        import base64
        path = relative_file(DEFAULT_SCRIPT if path is None else path)
        location = "/testbed/" + path
        source = await self.environment.command(self.workspace, ["-c",
            'test "$(realpath -- "$1")" = "$1" && test -f "$1" && test -s "$1" && '
            'test "$(wc -c <"$1")" -le 65536 && base64 -w0 -- "$1"', "register", location], seconds)
        if source.get("exit_code") != 0:
            raise ValueError(f"请先用 write_file 写入仓库相对路径 {path}（普通文件，最多 64 KiB）。")
        script = base64.b64decode(self.environment.full_stdout(source), validate=True)
        self.repro_paths.add(path)
        if script == self.script and self.fact.get("baseline", {}).get("status") == "failed":
            self.baseline_reuses += 1
            return self.fact
        self.attempt += 1
        self.fact, self.selected, self.script = {}, (), script
        baseline = await replay(self.environment, self.script, "", self.folder / f"{self.attempt}-baseline", seconds,
                                self.requirement)
        self.fact = {"baseline": baseline, "status": "unverified", "entry_kind": self.requirement[0]}
        if baseline["status"] == "error":
            self.fact["next_action"] = baseline["next_action"]
        elif self.requirement[0] != "self" and not baseline["observed_entries"]:
            self.fact["next_action"] = self.entry_guidance()
        elif baseline["status"] == "passed":
            self.fact["next_action"] = "未修改的基线已经通过，请核对触发条件和业务预期，调整脚本后重新登记。"
        return self.fact

    def entry_guidance(self) -> str:
        """依据原 issue 需要的边界返回可执行的下一步，保留组件测试作定位证据。"""
        if self.requirement[0] == "cli":
            return f"请从子进程执行 {self.requirement[1]}，从退出码和真实输出取实际值，重新登记用例。"
        if self.requirement[0] == "api":
            return f"问题标题指向 {self.requirement[1]}。请经该公开调用重现，并记录实际返回值或异常。"
        if self.requirement[0] == "http":
            return "请通过应用测试客户端请求实际路由，从响应中取得用户可见结果，再登记用例。"
        return ("请用测试客户端请求用户操作对应的实际页面，检查路由、状态和响应中的字段。"
                "核对可编辑和只读等会走不同渲染路径的状态，然后重新登记用例。")

    async def candidate(self, names: list[str], seconds: float) -> dict:
        """仅收集 names 明确选择的改动，在同一冻结脚本中复验；报告所有未选改动和实际补丁摘要。"""
        if not names:
            raise ValueError("请列出相对仓库根目录的具体交付文件。")
        names = [relative_file(name) for name in names]
        if not self.script:
            await self.register(seconds)
        if self.fact.get("next_action"):
            raise ValueError(self.fact["next_action"])
        if not self.script or self.fact.get("baseline", {}).get("status") != "failed":
            raise ValueError("缺少到达目标行为并观察到缺陷的基线复现，请先运行 harness-reproduce")
        if set(names).intersection(self.repro_paths | {DEFAULT_SCRIPT}):
            raise ValueError("交付文件中包含复现脚本。请仅选择修复所需的源码改动。")
        self.attempt += 1
        self.folder.mkdir(parents=True, exist_ok=True)
        full = await self.environment.patch(self.workspace, self.folder / "worktree.patch")
        paths = patch_paths(full)
        if not set(names).issubset(paths):
            raise ValueError("所选文件不全在当前差异中；实际改动：" + json.dumps(paths, ensure_ascii=False))
        selected = tuple(dict.fromkeys(names))
        patch = await self.environment.patch(self.workspace, self.folder / "selected.patch", selected)
        fingerprint = digest_bytes(patch.encode())
        reusable = self.fact.get("status") == "verified" and self.fact.get("patch_sha256") == fingerprint
        self.selected = selected
        if reusable:
            self.fact.update(selected=list(selected), omitted=sorted(set(paths) - set(names)))
            return self.fact
        self.fact.pop("candidate", None)
        self.fact.pop("coverage_review", None)
        self._bind_comparison(fingerprint)
        self.fact.update(status="unverified", selected=list(self.selected), omitted=sorted(set(paths) - set(names)),
                         patch_sha256=fingerprint, patch_bytes=len(patch.encode()), preview=patch[:2400])
        candidate = await replay(self.environment, self.script, patch, self.folder / f"{self.attempt}-candidate", seconds,
                                 self.requirement)
        base = self.fact["baseline"].get("observations", {})
        current = candidate.get("observations", {})
        same = base.keys() == current.keys() and all(base[k]["expected"] == current[k]["expected"] for k in base)
        if self.requirement[0] != "self":
            # 同一脚本可能随补丁切换分支；至少应再次经过原来观察到的路由或可执行文件。
            def identity(row):
                """返回 row 的入口身份，HTTP 状态与输出由业务断言另行判断。"""
                return row.get("method"), row.get("path"), row.get("route"), tuple(row.get("command", [])), row.get("symbol")

            seen = {identity(row) for row in self.fact["baseline"]["observed_entries"]}
            same = same and bool(seen) and seen.issubset({identity(row) for row in candidate["observed_entries"]})
        self.fact.update(candidate=candidate, status="verified" if same and candidate["status"] == "passed" else "unverified")
        self.fact["coverage_review"] = coverage_review(self.requirement[0], candidate) if self.fact["status"] == "verified" else None
        return self.fact

    def _bind_comparison(self, fingerprint: str) -> None:
        """仅关联补丁 fingerprint 对应的对照，风险优先，避免另一个通过的公开用例掩盖回归。"""
        self.fact.pop("comparison", None)
        for item in reversed(self.comparisons.values()):
            if item["patch_sha256"] == fingerprint:
                self.fact["comparison"] = item
                if item["status"] in {"regression", "inconclusive"}:
                    break

    async def compare(self, runner: str, selector: str, seconds: float, names: list[str]) -> dict:
        """用总限额 seconds 秒对照 runner 的公开 selector，返回差异判定。

        names 为拟交付的具体源码文件，传空列表表示复查已由交付命令选择的补丁。对照不改变送评范围。
        """
        test_command(runner, selector, self.environment.record["repo"])
        selected = tuple(dict.fromkeys(relative_file(n) for n in names)) or self.selected
        if not selected or set(selected).intersection(self.repro_paths | {DEFAULT_SCRIPT}):
            raise ValueError("请在选择器后列出拟交付源码的相对路径，排除复现脚本。")
        test = (runner, selector)
        self.attempt += 1
        directory = self.folder / f"{self.attempt}-public"
        directory.mkdir(parents=True, exist_ok=True)
        deadline = asyncio.get_running_loop().time() + seconds
        patch = await self.environment.patch(self.workspace, directory / "selected.patch", selected, deadline=deadline)
        fingerprint = digest_bytes(patch.encode())
        if not names and fingerprint != self.fact.get("patch_sha256"):
            raise ValueError("选中的补丁已变化，请重新用 harness-deliver 复验当前源码。")
        if not patch or not set(selected).issubset(patch_paths(patch)):
            raise ValueError("对照需要精确到文件的非空源码差异，请核对实际修改路径。")
        receipts = {}
        for phase, contents in (("baseline", ""), ("candidate", patch)):
            remaining = deadline - asyncio.get_running_loop().time()
            receipts[phase] = (await replay(self.environment, b"", contents, directory / phase, remaining, public_test=test)
                               if remaining > 0 else {"status": "unknown", "reason": "timeout"})
        status, action = classify(receipts["baseline"], receipts["candidate"])
        result = dict(runner=runner, selector=selector, patch_sha256=fingerprint, status=status,
                      next_action=action, **receipts)
        key = (fingerprint, runner, selector)
        self.comparisons.pop(key, None)
        self.comparisons[key] = result
        if fingerprint == self.fact.get("patch_sha256"):
            self._bind_comparison(fingerprint)
        (directory / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        return result

    def final(self, patch: str) -> dict:
        """用实际送评 patch 复核回执，内容变更后使旧证明失效，返回可保存的摘要。"""
        fingerprint = digest_bytes(patch.encode())
        result = {**self.fact, "entry_kind": self.requirement[0], "progress": self.progress,
                  "baseline_reuses": self.baseline_reuses, "repro_paths": sorted(self.repro_paths), "recoveries": self.recoveries,
                  "submitted_sha256": fingerprint, "files": patch_paths(patch)}
        if not self.fact.get("patch_sha256") or fingerprint != self.fact["patch_sha256"]:
            result["status"] = "candidate_changed" if "patch_sha256" in self.fact else "unverified"
            result.pop("comparison", None)
        return result
