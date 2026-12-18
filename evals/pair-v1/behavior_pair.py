"""仅用于自选脚本的双行为对照。声明来自公开复现文件，宿主只对真实回放记录作判断。"""

import ast
import hashlib
import json
from pathlib import PurePosixPath
import re
import tarfile

PAIR_GUIDE = (
    "\n在首次改源码前登记主例和一项不同的关联行为。可检查另一入口、后续输出或原先正确的行为。"
    "用 checks = {...} 字典字面量分别列出两项实际调用及预期，按上例统一判定。脚本加入一行注释，例如\n"
    '# HARNESS_PAIR {"primary":"主例","neighbor":"关联","kind":"preserve","source":"公开文件.py:行号"}\n'
    "名称对应 checks 的键。preserve 要求该项原先通过，repair 表示有依据要求一起修复。"
    "依据填仓库文件相对路径:正整数行号或 issue:行号。没有依据只填 primary 和 reason，说明限制。"
    "改预期或删除场景时在 reason 说明公开依据并重新登记。不要为通过而放宽预期。"
)  # 只在自选入口使用，不含仓库特例。


def digest(value):
    """为 JSON 可表示的 value 返回稳定摘要，保留类型区别，私有日志不存原文。"""
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def declaration(script):
    """读取冻结字节 script 中唯一的单行声明并返回字典，缺失或畸形时返回空字典。"""
    lines = [line[15:] for line in script.splitlines() if line.startswith(b"# HARNESS_PAIR ")]
    try:
        body = json.loads(lines[0]) if len(lines) == 1 else {}
    except (ValueError, RecursionError):
        return {}
    if not isinstance(body, dict) or not all(isinstance(v, str) and len(v) <= 256 for v in body.values()):
        return {}
    return body


def expressions(script):
    """从 script 静态读取 checks 的实际值来源，返回名称到表达式摘要。无法辨认的项不作覆盖证据。

    仅检查直写的字典及简单变量转引，不运行代码。比较语法可排除明显重复，不能证明业务独立性。
    """
    try:
        tree = ast.parse(script)
        variables = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                variables[node.targets[0].id] = node.value
        checks = variables.get("checks")
        if not isinstance(checks, ast.Dict):
            return {}
        found = {}
        for name, row in zip(checks.keys, checks.values):
            if not isinstance(name, ast.Constant) or not isinstance(name.value, str) or not isinstance(row, ast.Dict):
                continue
            actuals = [v for k, v in zip(row.keys, row.values) if isinstance(k, ast.Constant) and k.value == "actual"]
            if len(actuals) != 1:
                continue
            value = actuals[0]
            seen = set()
            while isinstance(value, ast.Name) and value.id in variables and value.id not in seen:
                seen.add(value.id)
                value = variables[value.id]
            if any(isinstance(part, (ast.Call, ast.Attribute, ast.Subscript, ast.Name)) for part in ast.walk(value)):
                found[name.value] = digest(ast.dump(value))
        return found
    except (ValueError, SyntaxError, TypeError, RecursionError):
        return {}


def locate(source, issue, archive):
    """核实 source 指向公开 issue 或基线 archive 中非空行，返回行摘要，越界及读取失败返回 None。"""
    path, _, number = source.rpartition(":")
    if not re.fullmatch(r"[1-9][0-9]{0,6}", number) or not path or not path.isprintable():
        return None
    if not re.fullmatch(r"[\w./-]+", path) or any(p in {"", ".", "..", ".git"} for p in path.split("/")):
        return None
    line = int(number)
    if path == "issue":
        lines = issue.splitlines()
        return digest(lines[line - 1]) if line <= len(lines) and lines[line - 1].strip() else None
    if not archive:
        return None
    try:
        # 基线归档在准备阶段已验真，不跟随工作树链接，不提取文件到磁盘。
        with tarfile.open(archive) as tar:
            for member in tar:
                if PurePosixPath(member.name).as_posix() != path:
                    continue
                if not member.isfile() or member.size > 2_000_000:
                    return None
                with tar.extractfile(member) as handle:
                    for i, data in enumerate(handle, 1):
                        if i == line:
                            return hashlib.sha256(data).hexdigest() if data.strip() and b"\0" not in data else None
                return None
    except (OSError, tarfile.TarError, EOFError):
        return None
    return None


class BehaviorPair:
    """每个试次独占的行为证据，只有七个枚举、计数或布尔字段进入报告。"""

    def __init__(self, issue, archive):
        """保存公开题面 issue 与只读归档路径 archive，归档缺失时仅允许题面定位。"""
        self.issue = issue  # 来自模型可见的原始任务。
        self.archive = archive  # 与脚本运行绑定的公开基线归档。
        self.spec = {}  # 当前脚本声明，重新登记时覆盖。
        self.version = 0  # 实际基线执行次数，不计复用。
        self.sent = set()  # 已经反馈的脚本与补丁组合。
        self.summary = {}  # 当前版本的脱敏结果。
        self.message = None  # 仅供当前回执使用的一次性建议，不写入试次报告。
        self.edited = set()  # 实际成功的结构化文件写入，登记时扣除已声明的复现脚本。
        self.saw_source = False  # 工作树采样或显式选择已确认存在源码修改。
        self.opaque_command = False  # 普通命令可能写文件，无直接证据时不计入早登记。
        self.prior = {}  # 最近一次主例有效的版本摘要，不继承它的通过状态。
        self.first = None  # 首次真实复现主例的登记时机，重登不会改写。
        self.preserved = None  # 首个已通过的相邻控制要求。换名、删项或重登不抹去其历史。

    def register(self, script, baseline, paths, receipt):
        """从冻结 script 和真实 baseline 登记，扣除复现 paths，写私有 receipt 并返回脱敏摘要。

        每次真正执行基线才递增版本。相邻检查没有公开依据时保持缺失，不影响原入口判定。
        """
        self.version += 1
        self.message = None
        self.spec = declaration(script)
        main = self.spec.get("primary")
        neighbor = self.spec.get("neighbor")
        kind = self.spec.get("kind")
        checks = baseline.get("observations", {})
        origins = expressions(script)
        valid = main in checks and checks[main]["actual"] != checks[main]["expected"]
        reason = "none"
        anchor = locate(self.spec.get("source", ""), self.issue, self.archive)
        if baseline["status"] == "error":
            reason = "execution"
        elif not valid:
            reason = "invalid"
        elif neighbor not in checks:
            reason = "absent"
        elif main not in origins or neighbor not in origins:
            reason = "invalid"
        elif main == neighbor or origins[main] == origins[neighbor]:
            reason = "duplicate"
        elif kind not in {"preserve", "repair"} or (
            (checks[neighbor]["actual"] == checks[neighbor]["expected"]) != (kind == "preserve")
        ):
            reason = "invalid"
        elif not anchor:
            reason = "unlocated"
        # 先冻结观察摘要，再与上一个有效登记比较。允许有依据的纠错，不把更名当新增覆盖。
        covered = reason == "none"
        timing = "after" if self.saw_source or self.edited.difference(paths) else (
            "unknown" if self.opaque_command else "before")
        if valid and self.first is None:
            self.first = timing
        items = {key: digest([name, checks[name]["expected"], origins.get(name)])
                 for key, name in (("primary", main), ("neighbor", neighbor)) if name in checks}
        changed = bool(self.prior and self.prior["items"] != items)
        # 保留原来真实成立的控制。把旧的成功条件改写成另一项待修复行为，不能证明原行为仍正常。
        if covered and self.preserved and (
            kind != "preserve" or self.preserved != items["neighbor"] and not self.spec.get("reason", "").strip()
        ):
            covered, reason = False, "changed"
        if covered and kind == "preserve" and not self.preserved:
            self.preserved = items["neighbor"]
        removed = bool(self.prior.get("covered") and not covered)
        if removed and reason == "absent":
            reason = "removed"
        elif changed and covered:
            reason = "changed"
        entry = dict(version=self.version, previous=self.prior.get("version"), first=self.first,
                     script=hashlib.sha256(script).hexdigest(), issue=digest(self.issue), observations=digest(checks),
                     items=items, source=anchor, declaration=digest(self.spec), timing=timing,
                     changed=changed, removed=removed, covered=covered, reason=reason,
                     correction=digest(self.spec["reason"]) if self.spec.get("reason", "").strip() else None)
        receipt.parent.mkdir(parents=True, exist_ok=True)
        receipt.write_text(json.dumps(entry, sort_keys=True), encoding="utf-8")
        if valid:
            self.prior = entry
        missing = "error" if reason == "execution" else "missing"
        self.summary = dict(primary="pending" if valid else missing,
                            neighbor="pending" if covered else missing,
                            kind=kind if covered else "none",
                            timing=timing if valid else "unknown", version=self.version, reason=reason, feedback=False)
        return self.summary.copy()

    def interrupted(self):
        """撤销旧候选的回执，返回本次执行未取得结果时的状态，缺证据项继续标记缺失。"""
        self.message = None
        state = dict(self.summary, reason="execution", feedback=False)
        for role in ("primary", "neighbor"):
            if state[role] != "missing":
                state[role] = "error"
        return state

    def assess(self, baseline, candidate):
        """比较同一脚本的 baseline 与 candidate，返回两项状态，并生成最多一条有依据的失败说明。"""
        current = self.summary.copy()
        notes = []
        self.message = None
        for role in ("primary", "neighbor"):
            if current[role] != "pending":
                continue
            name = self.spec[role]
            before = baseline["observations"][name]
            after = candidate.get("observations", {}).get(name)
            if not after or digest(before["expected"]) != digest(after["expected"]):
                current.update(reason="execution")
                current[role] = "error"
                continue
            passed = after["actual"] == after["expected"]
            current[role] = "passed" if passed else "failed"
            if not passed:
                origin = "原题" if role == "primary" else self.spec["source"]
                label = "主例" if role == "primary" else "关联行为"
                old = "符合" if before["actual"] == before["expected"] else "不符合"
                prefix = "主例已通过，" if role == "neighbor" and current["primary"] == "passed" else ""
                notes.append(f"{prefix}{label}在基线{old}预期，当前未满足。请核对 {origin} 对应路径和观察值。")
        key = (baseline["script_sha256"], candidate["patch_sha256"])
        if notes and key not in self.sent:
            self.sent.add(key)
            self.message = notes[0]
        current["feedback"] = key in self.sent
        return current
