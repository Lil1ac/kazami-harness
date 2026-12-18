"""两套固定、无网络、无模型的实验输入。样本选择不依赖运行后的得分。"""

import io
from pathlib import Path
from agent_harness.projects.integration_files import git
import sys
import tarfile

from .library import register, rows
from .datasets import validate_files
from .protocol import CaseDraft, Arm, Protocol

COMMIT = "cad94284aca17685b1bbf41812d5b9b7657591b3"  # 本仓库已存在的历史版本。
SYMBOLS = (  # 文件、独立标注行、精确查询。前四个开发，其余固定作测试。
    ("config", 171, "prepare_task"),
    ("context/builder", 93, "ContextBuilder"),
    ("evaluation/budget", 39, "BatchBudget"),
    ("execution/processes", 73, "ProcessRunner"),
    ("execution/python", 72, "resolve_python_executable"),
    ("execution/scheduling", 87, "Coordinator"),
    ("memory/service", 329, "MemoryService"),
    ("projects/manager", 35, "ProjectManager"),
    ("runtime/verifier", 52, "Verifier"),
    ("storage/runs", 52, "RunStore"),
    ("tools/registry", 57, "ToolExecutor"),
    ("work/tasks", 310, "TaskService"),
)
FIXTURES = (  # 缺陷、原实现、修正、候选、旧回归、公开输入、额外独立输入。前两项用于开发。
    ("绝对值", "x", "abs(x)", "abs(x)", 3, -1, -8),
    ("负数归零", "x", "max(0,x)", "x", 2, -1, -7),
    ("上界截断", "x", "min(10,x)", "x", 4, 11, 24),
    ("向上取整", "x//2", "(x+1)//2", "(x+1)//2", 4, 3, 7),
    ("循环索引", "x", "x%5", "0 if x==5 else x", 1, 5, 12),
    ("奇偶判断", "False", "x%2==1", "False", 2, 3, 9),
    ("保底数量", "x", "max(1,x)", "max(1,x)", 4, 0, -3),
    ("折扣阈值", "x", "x-2 if x>=8 else x", "x-2", 3, 8, 11),
)


def search_source():
    """仅从内置提交读取 Python 文本，归档对象不会直接解压到磁盘。"""
    repo = Path(__file__).resolve().parents[3]
    data = git(repo, "archive", COMMIT, "src/agent_harness")
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        return validate_files(
            {
                m.name: archive.extractfile(m).read().decode()
                for m in archive
                if m.isfile() and m.name.endswith(".py")
            }
        )


def fixtures():
    """产生固定候选和独立的期望常量，公开脚本与私有脚本分开保存。"""
    expected = [
        (3, 1, 8),
        (2, 0, 0),
        (4, 10, 10),
        (2, 2, 4),
        (1, 0, 2),
        (False, True, True),
        (4, 1, 1),
        (3, 6, 9),
    ]
    for i, (title, before, after, candidate, old, visible, private) in enumerate(FIXTURES):
        family = "fixture-v1-" + str(i)
        marker = "AssertionError: value mismatch"
        draft = CaseDraft(
            title=title,
            project="内置行为样本",
            family=family,
            split="dev" if i < 2 else "test",
            prompt=f"修正 {title}，输入 {visible} 时应得到 {expected[i][1]}。保持原行为。",
            checks=["行为"],
            hidden="独立核验",
            marker=marker,
            targets=["calc.py:2"],
            symbols=["value"],
            reviewed=True,
            defects=[] if candidate == after else ["D1"],
            cause=title + "处理不完整",
            history="既有调用方依赖固定的函数名和返回类型。",
        )

        def test(x, answer):
            """构造仅含常量 x 和期望 answer 的断言脚本。"""
            return f"from calc import value\nassert value({x}) == {answer!r}, 'value mismatch'\n"

        def tree(expr):
            """将静态表达式 expr 和公开测试组成导入用的最小项目。"""
            return {
                "calc.py": f"# 按业务约定转换输入 x 并返回结果。\ndef value(x):\n    return {expr}\n",
                "check_old.py": test(old, expected[i][0]),
                "check_new.py": test(visible, expected[i][1]),
            }

        commands = {
            k: [sys.executable, f]
            for k, f in (("regression", "check_old.py"), ("check/行为", "check_new.py"), ("hidden", "private.py"))
        }
        yield draft, dict(
            builtin=True,
            base=family,
            source=tree(before),
            reference=tree(after),
            candidate=tree(candidate),
            expected=draft.prompt,
            constraints="",
            revision=1,
            settings=dict(commands=commands, timeout=10, interpreter=sys.executable, paths=None),
            hidden={"private.py": test(private, expected[i][2])},
            criteria=[dict(id="c1", text=draft.prompt, checks=["行为"])],
            groups=[dict(name=title, files=["calc.py"])],
        )


def install(store, mode):
    """在 store 登记 mode 的固定材料，重复执行沿用相同的已登记版本。"""
    if mode == "search":
        source = search_source()
        entries = [
            (
                CaseDraft(
                    title=q,
                    project="AgentHarness",
                    family="symbol-v1-" + q.lower(),
                    split="dev" if i < 4 else "test",
                    query=q,
                    prompt=q,
                    symbols=[q],
                    targets=[f"src/agent_harness/{path}.py:{line}"],
                ),
                dict(builtin=True, base=COMMIT, source=source, query=q, settings={}),
            )
            for i, (path, line, q) in enumerate(SYMBOLS)
        ]
    else:
        entries = list(fixtures())
    with store.transaction() as db:
        known = {
            row["family"]: row
            for row in rows(db, "case")
            if "builtin" in row["artifacts"] and not row["archived"]
        }
        return [known.get(d.family) or register(db, d, b) for d, b in entries]


def experiment(mode, items, split):
    """对 items 中的 split 分区按 mode 建立确定性的双组协议。"""
    groups = (
        [Arm(id="text"), Arm(id="python", search="python")]
        if mode == "search"
        else [Arm(id="regression", validation="regression"), Arm(id="criteria")]
    )
    return Protocol(
        mode=mode,
        name="定位对照" if mode == "search" else "放行对照",
        split=split,
        cases=[r["id"] for r in items if r["split"] == split],
        groups=groups,
        seed=20261211,
    )
