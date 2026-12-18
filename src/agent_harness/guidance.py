"""工单自进化的受限策略。离线回放和实时执行共享同一套事实、触发条件和步骤顺序。"""

from dataclasses import dataclass, field
from hashlib import sha256
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Trigger(BaseModel):
    """模型组合的触发条件，只能读本执行段已完成的工具回执和真实剩余额度。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)  # 禁止透传未知表达式或代码。
    event: Literal["start", "after_write", "lookup_failed", "reads_after_write", "after_tool"]  # 观察哪类事件。
    count: int = Field(default=1, ge=1, le=12)  # 事件至少出现几次，连续事件遇到中断归零。
    remaining_tools: int | None = Field(default=None, ge=1, le=200)  # 可选剩余工具次数上限，不会修改真实预算。

    @model_validator(mode="after")
    def check_start(self):
        """首轮只有一次机会，拒绝不可达的触发次数，返回校验后的条件。"""
        if self.event == "start" and self.count != 1:
            raise ValueError("首次请求只能出现一次")
        return self


class Step(BaseModel):
    """一个步骤只影响下一次执行输入，不运行生成代码、命令或额外模型请求。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)  # 与执行器约定的封闭动作集合。
    action: Literal["hint", "review_changes", "read_only", "search_only"]  # 提示、写入摘要或收窄本轮工具。
    text: str = Field(min_length=1, max_length=360)  # 有界自然语言，按低优先级建议传递，不拼接进系统指令。

    @field_validator("text")
    @classmethod
    def plain_text(cls, value: str) -> str:
        """清理 value 两端空格，拒绝空提示、控制字符和无效 Unicode，返回单行文本。"""
        value = value.strip()
        if not value or not value.isprintable():
            raise ValueError("步骤需为一行可读文本")
        return value


class Strategy(BaseModel):
    """单次可复现的行为定义。每段至多触发一次，随后按顺序执行一至三个步骤。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)  # 不允许策略携带工具参数或额外配置。
    trigger: Trigger  # 进入第一个步骤的必要条件。
    steps: tuple[Step, ...] = Field(min_length=1, max_length=3, strict=False)  # 从 JSON 数组冻结为不可变序列。

    @model_validator(mode="after")
    def reachable(self):
        """排除相同步骤的循环和缺少写入事实的首轮复查，返回可回放的策略。"""
        if len(set(self.steps)) != len(self.steps):
            raise ValueError("请勿重复相同步骤")
        if self.steps[0].action == "review_changes" and self.trigger.event not in {"after_write", "reads_after_write"}:
            raise ValueError("首步查看改动需要写入触发条件")
        return self


def digest(strategy: Strategy) -> str:
    """对 strategy 的完整执行语义求版本摘要，不把名称和改进假设作为新行为。"""
    raw = json.dumps([2, strategy.model_dump(mode="json")], ensure_ascii=False, sort_keys=True)
    return sha256(raw.encode()).hexdigest()


READ_TOOLS = frozenset({"read_file", "list_files", "search_files"})  # 仅本地只读工具，不包含命令、委派或外部插件。
RESTRICTED = {"read_only": READ_TOOLS, "search_only": frozenset({"search_files"})}  # 交集为空时不改原请求。


@dataclass
class Observations:
    """按执行段累计与触发有关的事实。回放无需读取原始文件、命令、题面或模型答复。"""

    requests: int = 0  # 已过的可干预执行请求数，不计摘要和交接。
    tools: int = 0  # 具备确定回执的工具数。
    writes: int = 0  # 已成功写入的工具数，不能据此声称补丁正确。
    reads: int = 0  # 写入后连续的读取、列目录或检索次数。
    failures: int = 0  # 连续失败的只读定位次数，成功或非定位工具会中断。
    paths: list[str] = field(default_factory=list)  # 有界的成功写入路径，仅实时复查用，不进入提议材料。
    cursor: int = 0  # 下一步的零基序号，触发前为 0，全部消费后不再介入。

    def observe(self, name: str, ok: bool | None, path: str | None = None) -> None:
        """吸收工具 name 的终态 ok，未知时忽略。path 可选，只保留最近八项写入位置。"""
        if type(ok) is not bool:
            return
        self.tools += 1
        self.failures = self.failures + 1 if name in READ_TOOLS and not ok else 0
        self.reads = self.reads + 1 if name in READ_TOOLS and self.writes else 0
        if name in {"edit_file", "write_file"} and ok:
            self.writes += 1
            if isinstance(path, str) and path and path not in self.paths:
                self.paths = [*self.paths[-7:], path[:180]]

    def advance(self, strategy: Strategy, remaining: int | None) -> Step | None:
        """按 strategy 消费一次执行机会并返回本轮步骤。缺少 remaining 时不猜测限额，不补发错过的步骤。"""
        condition = strategy.trigger
        events = {
            "start": int(self.requests == 0),
            "after_write": self.writes,
            "reads_after_write": self.reads,
            "lookup_failed": self.failures,
            "after_tool": self.tools,
        }
        self.requests += 1
        if self.cursor >= len(strategy.steps):
            return None
        if not self.cursor:
            if events[condition.event] < condition.count:
                return None
            if condition.remaining_tools is not None and not (remaining is not None and 1 <= remaining <= condition.remaining_tools):
                return None
        self.cursor += 1
        return strategy.steps[self.cursor - 1]


def replay(steps: list[dict], strategy: Strategy) -> list[dict]:
    """回放有序 steps，列出 strategy 各步骤可能影响的请求。换段即重置，不推断注入后模型会怎样行动。"""
    points = []
    state, run = Observations(), None
    for step in steps:
        if step.get("run") != run:
            state, run = Observations(), step.get("run")
        if step["event"] == "tool_result":
            state.observe(step.get("name", ""), step.get("ok"))
        if step["event"] != "model_request_started" or step.get("purpose") != "execution" or not step.get("intervenable", True):
            continue
        action = state.advance(strategy, step.get("remaining_tools"))
        if action:
            points.append(dict(run=run, seq=step["seq"], step=state.cursor, action=action.action))
    return points
