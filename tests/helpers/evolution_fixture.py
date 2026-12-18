"""自进化临时仓库夹具，供 HTTP 回归和浏览器验收共用，不读写用户项目。"""

import asyncio
import json
import subprocess
import sys
from uuid import uuid4

from agent_harness.providers.base import ModelResponse, ToolCall
from tests.web.job_helpers import submit_run
from tests.web.test_issue_api import finished, git, issue_request


async def sample(client, root):
    """通过 client 在 root 创建失败工单和三段独立修复历史，返回工单号、开发题和留出题。"""
    repo = root / "form"

    def commit(message):
        """提交夹具仓库中的变更并返回完整提交号，message 只用于区分本地实验版本。"""
        git(repo, "add", ".")
        git(repo, "-c", "user.name=Fixture", "-c", "user.email=test@invalid", "commit", "-qm", message)
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    (repo / "calc.py").write_text("def value(x):\n    return x\n", encoding="utf-8")
    (repo / "positive.py").write_text("from calc import value\nassert value(1) == 1\n", encoding="utf-8")
    commit("issue baseline")
    settings = dict(python_executable=sys.executable, test_command="python positive.py",
                    issue_commands={"编辑态": "python check.py editable", "只读态": "python check.py readonly",
                                    "边界行为": "python sign.py", "独立": "python private.py"})
    saved = await client.put("/api/projects/form/settings", json=settings)
    assert saved.status_code == 200, saved.text
    created = await submit_run(client, json=issue_request())
    first = await finished(client, created.json()["run_id"])
    result = await client.post("/api/runs/" + first["run_id"] + "/issue/checks",
                               json={"version": 0, "request_id": str(uuid4())})
    assert result.json()["checks"][-1]["status"] == "failed", result.text
    cases = []
    for family, title, public, hidden, expr in (
        ("abs", "绝对值", (-1, 1), (-8, 8), "abs(x)"),
        ("floor", "负数归零", (-2, 0), (-25, 0), "max(0,x)"),
        ("cap", "上界截断", (15, 10), (50, 10), "min(10,x)"),
    ):
        (repo / "calc.py").write_text("def value(x):\n    return x\n", encoding="utf-8")
        for filename, (x, expected) in (("positive", (1, 1)), ("sign", public), ("private", hidden)):
            (repo / (filename + ".py")).write_text(
                f"from calc import value\nassert value({x}) == {expected}\n", encoding="utf-8")
        base = commit(family + " baseline")
        (repo / "calc.py").write_text(f"def value(x):\n    return {expr}\n", encoding="utf-8")
        ref = commit(family + " reference")
        draft = dict(title=title, project="form", family=family, split="test" if family == "cap" else "dev",
                     base=base, reference=ref, prompt=f"修正 calc.py 的 value，实现{title}。",
                     checks=["边界行为"], hidden="独立")
        response = await client.post("/api/lab/cases", json=draft)
        assert response.status_code == 200, response.text
        cases.append(response.json()["id"])
    return dict(source=dict(issue_id=first["issue"]["id"]), dev_cases=cases[:2], test_cases=cases[2:],
                rounds=2, patience=2, max_model_calls=40, max_known_tokens=5000)


def mutation(text, event="start"):
    """用单行 text 和触发事件 event 生成可审阅的测试提议，不含任何答案。"""
    return dict(name=text, hypothesis="核对边界可以减少遗漏。",
                strategy=dict(trigger=dict(event=event), steps=[dict(action="hint", text=text)]))


class EvolutionModel:
    """生成和执行共享的离线替身。真实工具、预算、工作区、项目测试及独立评分仍由宿主执行。"""

    def __init__(self, proposals=None, *, pause=False, unknown=False):
        """proposals 指定顺序提议，默认两次改进。pause 首次发单后等待放行，unknown 模拟缺失计量。"""
        # 第二代同时改变条件、提示和动作。实际写入摘要由运行时产生，不能直接由替身填入。
        second = mutation("再覆盖其他输入边界")
        second["name"] = "扩展边界检查并复查改动"
        second["hypothesis"] = "除正负值外也核对其他边界，写入后复查改动范围，减少遗漏。"
        second["strategy"]["trigger"]["remaining_tools"] = 40
        second["strategy"]["steps"].append(dict(action="review_changes", text="按验收条件复查刚才写入的文件。"))
        self.proposals = proposals or [mutation("先核对正负边界"), second]  # 超出预设代数后重复末项以验证去重。
        self.received = []  # 只保存生成模型实际收到的匿名材料。
        self.execution = []  # 记录真实执行请求，用于核对策略注入。
        self.sent = asyncio.Event()  # 首次生成已进入调用。
        self.release = asyncio.Event()  # 受控暂停的放行信号。
        self.unknown = unknown  # 缺少用量不得重发或当成免费。
        if not pause:
            self.release.set()

    async def complete(self, messages, tools):
        """按 messages 和可见 tools 区分提议与工单执行，返回合成回执。不会读取磁盘答案或连接模型服务。"""
        text = str(messages)
        assert "private.py" not in text
        calls = []
        if not tools:
            assert "工单执行策略设计者" in text and "上界截断" not in text
            self.received.append(json.loads(messages[-1]["content"]))
            self.sent.set()
            await self.release.wait()
            # 同一验收服务器上可新建多份计划，各自从第一代开始，不能沿用上个任务的代数。
            number = self.received[-1]["generation"]
            value = self.proposals[min(number, len(self.proposals)) - 1]
            message = dict(role="assistant", content=json.dumps(value, ensure_ascii=False))
        elif any(m["role"] == "tool" for m in messages):
            self.execution.append(text)
            message = dict(role="assistant", content="修改已提交，等待独立核验。")
        else:
            self.execution.append(text)
            expr = "x + 0"
            if "绝对值" in text and ("先核对正负边界" in text or "再覆盖其他输入边界" in text):
                expr = "abs(x)"
            if "负数归零" in text and "再覆盖其他输入边界" in text:
                expr = "max(0,x)"
            if "上界截断" in text and "再覆盖其他输入边界" in text:
                expr = "min(10,x)"
            args = json.dumps(dict(path="calc.py", overwrite=True, content=f"def value(x):\n    return {expr}\n"))
            call = ToolCall(uuid4().hex, "write_file", args)
            calls.append(call)
            message = dict(role="assistant", content=None, tool_calls=[
                dict(id=call.call_id, type="function", function=dict(name=call.name, arguments=args))])
        return ModelResponse(message=message, tool_calls=calls, finish_reason="tool_calls" if calls else "stop",
                             response_model="offline", usage=None if self.unknown else
                             {"total_tokens": 50, "prompt_tokens": 30, "completion_tokens": 20})
