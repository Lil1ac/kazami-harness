"""比对单个仓库公开测试的两次独立运行，不读取评分器、隐藏测试或参考补丁。"""

import hashlib
import re
from pathlib import PurePosixPath


# 只允许固定运行器、单个已存在的测试节点。不接受 pytest 插件、配置覆盖或任意 shell 参数。
_PYTEST_NODE = re.compile(r"(?:[\w.-]+/)*[\w.-]+\.py(?:::[A-Za-z_]\w*){1,2}")
_DJANGO_LABEL = re.compile(r"(?:[A-Za-z_]\w*\.){2,}test\w*")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")  # 避免彩色输出使相同失败无法比较。


def test_command(runner: str, selector: str, repo: str) -> tuple[list[str], str]:
    """按 runner 及仓库 repo 校验单个 selector，返回固定命令和基线测试文件，非法或批量选择抛 ValueError。"""
    if runner == "pytest" and _PYTEST_NODE.fullmatch(selector):
        path = PurePosixPath(selector.partition("::")[0])
        if not {".git", ".."}.intersection(path.parts) and (
            path.name.startswith("test_") or path.name.endswith("_test.py")
        ):
            return ["python", "-m", "pytest", "-vv", "--color=no", "--tb=short",
                    "-o", "addopts=", "--", selector], path.as_posix()
    if runner == "django" and repo == "django/django" and _DJANGO_LABEL.fullmatch(selector):
        module = selector.rsplit(".", 2)[0]
        return ["python", "tests/runtests.py", "--parallel=1", "--verbosity=2", selector], (
            "tests/" + module.replace(".", "/") + ".py")
    raise ValueError("只能指定一个仓库已有的公开测试，如 pytest tests/test_x.py::test_name 或 django app.tests.Class.test_name。")


def public_observation(runner: str, selector: str, result: dict, output: str) -> dict:
    """解析 runner 为 selector 执行的进程 result 和合并输出 output；只收录确实执行一次的结果，其他返回未知。"""
    code = result.get("exit_code")
    fact = {"status": "unknown", "exit_code": code}
    if result.get("timed_out") or result.get("output_limit_exceeded") or code not in (0, 1):
        return fact
    log = _ANSI.sub("", output)
    if runner == "pytest":
        nodes = re.findall(r"^(\S+::\S+)\s+(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b", log, re.M)
        if nodes == [(selector, "PASSED")] and code == 0:
            return {**fact, "status": "passed"}
        if (nodes != [(selector, "FAILED")] or code != 1 or
                not re.search(r"^FAILED " + re.escape(selector) + r"(?:\s|$)", log, re.M)):
            return fact
        # --tb=short 在不同 pytest 版本中可能把最后的异常类型放在文件行号后或独立的 E 行。
        frames = re.findall(r"^([^\n:]+\.py):(\d+): (?:in |[\w.]+(?:Error|Exception))", log, re.M)
        messages = re.findall(r"^E\s+((?:[\w.]+(?:Error|Exception)\b|assert\b)[^\n]*)", log, re.M)
    else:
        method = selector.rsplit(".", 1)[-1]
        if not re.search(r"^Ran 1 test in ", log, re.M):
            return fact
        if (code == 0 and re.search(r"^OK\s*$", log, re.M)
                and re.search(r"^" + re.escape(method) + r" \(", log, re.M)):
            return {**fact, "status": "passed"}
        if code != 1 or not re.search(r"^FAIL: " + re.escape(method) + r" \(", log, re.M):
            return fact
        frames = re.findall(r'^\s*File "([^"]+\.py)", line (\d+),', log, re.M)
        messages = re.findall(r"^([\w.]+(?:Error|Exception):[^\n]*)", log, re.M)
    if not frames or not messages:
        return fact
    file, line = frames[-1]
    message = messages[0].strip()
    # 行号、异常类型、首条断言三者必须一致。含随机值的失败宁可标为不确定，也不误判已知问题。
    return {**fact, "status": "failed", "location": f"{file}:{line}",
            "exception": message.partition(":")[0] if ":" in message and not message.startswith("assert ") else "AssertionError",
            "signature": hashlib.sha256(message.encode()).hexdigest()}


def classify(baseline: dict, candidate: dict) -> tuple[str, str]:
    """对比同一测试的 baseline 和 candidate 回执，返回差异类别及面向模型的下一步建议。"""
    pair = baseline["status"], candidate["status"]
    if pair == ("passed", "passed"):
        return "passed", "基线和候选均通过此公开测试。"
    if pair == ("failed", "passed"):
        return "fixed", "同一公开测试已经由失败转为通过。"
    if pair == ("passed", "failed"):
        return "regression", "该测试在基线通过，候选新增失败，请检查相关源码。"
    if pair == ("failed", "failed") and baseline.get("signature") and all(
        baseline.get(k) == candidate.get(k) for k in ("location", "exception", "signature")
    ):
        return "preexisting", "同一位置、异常和断言在基线已失败。确认是否与任务相关，优先核验目标行为。"
    return "inconclusive", "未能确定失败归因。检查是否只选了一个有效测试、是否超时或失败签名不同，保留风险说明。"
