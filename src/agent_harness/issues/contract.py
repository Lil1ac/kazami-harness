"""用项目登记的检查和维护者选择的范围约束候选。模型的描述永远不能作为可执行配置。"""

import re
import unicodedata
from pathlib import PurePosixPath

from agent_harness.issues.discovery import test_path
from agent_harness.schemas import IssueDelivery, IssueDraft, IssueSnapshot


def _label(value: str) -> str:
    """对 value 仅统一全半角、大小写、空白和句末标点，返回可精确匹配的行为名称。"""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", value).casefold()).strip().rstrip("。.!！")


def match_checks(draft: IssueDraft, names: list[str]) -> dict[str, str]:
    """按 draft 行为与项目登记 names 做唯一匹配。只接受完整名称或「名称：行为」标头，歧义项留给人工。"""
    indexed: dict[str, list[str]] = {}
    for name in names:
        if key := _label(name):
            indexed.setdefault(key, []).append(name)
    matches = {}
    for item in draft.criteria:
        text = _label(item.text)
        candidates = indexed.get(text, [])
        if not candidates and ":" in text:
            candidates = indexed.get(text.partition(":")[0].strip(), [])
        if len(candidates) == 1:
            matches[item.id] = candidates[0]
    return matches


def checks_for(issue: IssueSnapshot, criterion_id: str) -> list[str]:
    """读取 issue 冻结时给 criterion_id 登记的检查名；无对应项返回空列表，不按最新设置重新推断。"""
    if criterion_id in issue.matched:
        return [issue.matched[criterion_id]]
    return next((item.checks for item in issue.criteria if item.id == criterion_id), [])


def allows(scope: IssueDelivery, name: str) -> bool:
    """按 scope 核对仓库路径 name。目录匹配包含分隔符，测试限制优先于显式路径。"""
    if scope.paths and not any(name.startswith(p) if p.endswith("/") else name == p for p in scope.paths):
        return False
    if scope.tests:
        return True
    path = PurePosixPath(name.casefold())
    return not (test_path(name) or set(path.parts[:-1]) & {"test", "tests", "__tests__", "spec", "specs", "e2e"}
                or path.name in {"conftest.py", "pytest.ini", "testng.xml"}
                or re.search(r"(?:spec|tests?)\.(?:java|kt|cs|cpp|rb|php|scala)$", path.name))


def violations(issue: IssueSnapshot, files: list) -> list[str]:
    """检查 issue 对应完整变更 files，返回越界的源端和目标路径，不修改候选或静默剔除不合格文件。"""
    names = (name for item in files for name in (item.previous_path, item.path) if name)
    return list(dict.fromkeys(name for name in names if not allows(issue.delivery, name)))


def needs_ack(issue: IssueSnapshot) -> bool:
    """返回 issue 是否含缺少独立检查的普通模式条件；严格模式永远不允许风险豁免。"""
    return issue.verification_mode == "standard" and any(not checks_for(issue, item.id) for item in issue.criteria)
