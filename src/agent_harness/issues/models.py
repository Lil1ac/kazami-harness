"""工单中心接收的有界指令。身份、时间、证据归属与指纹始终由宿主生成。"""

from typing import Literal
from uuid import UUID
from pydantic import Field
from agent_harness.schemas import DataModel, IssueDraft


class NewIssue(DataModel):
    """创建尚未运行的工单，来源编号仅在本项目内去重。"""

    project_id: str = Field(min_length=1, max_length=64)  # 已登记的 Git 项目。
    draft: IssueDraft  # 用户已核对的描述与可观察行为。
    description: str = Field(min_length=1, max_length=65536)  # 首次提交的完整原文。
    source: str = Field(default="", max_length=256)  # 可选来源标识，留空表示手工新建。
    base_ref: str = Field(default="HEAD", min_length=1, max_length=200)  # 创建时解析并冻结为提交。
    parent: UUID | None = Field(default=None, strict=False)  # 拆单时保留父工单。
    investigation: UUID | None = Field(default=None, strict=False)  # 从调查结果拆单时仅转入已核对的引用。


class Change(DataModel):
    """修改工单时必须带上当前版本，防止另一窗口的更新丢失。"""

    version: int = Field(ge=1)  # 工单元数据并发版本，与候选和审批版本分离。


class StateChange(Change):
    """不改变代码或已保存测试结论的工单级操作。"""

    state: Literal["active", "archived", "closed", "deferred"]  # 恢复、归档、关闭或暂缓。
    reason: str = Field(default="", max_length=1000)  # 关闭时必填，记录处置原因。


class Material(Change):
    """本机输入的调查材料。二进制仅接受有界 PNG/JPEG，不执行所附内容。"""

    kind: Literal["comment", "trace", "log", "image", "snippet", "http", "cli"]  # 原始证据类型。
    name: str = Field(min_length=1, max_length=160)  # 用户可识别的出处，不参与路径拼接。
    text: str = Field(default="", max_length=65536)  # 文本原件或人工图片说明。
    image: str = Field(default="", max_length=2800000)  # 图片的纯 base64 编码。
    run_id: UUID | None = Field(default=None, strict=False)  # 关联的实际候选，空表示仅为问题材料。
    criterion_id: str = Field(default="", max_length=64)  # 可选的观察条件编号。
    side: Literal["report", "baseline", "candidate"] = "report"  # 区分原始报告与前后观察。
    share: bool = False  # 仅显式勾选的文字摘要可进入后续模型上下文。


class Relation(Change):
    """人工建立或解除两个独立工单的双向关联。"""

    target: UUID = Field(strict=False)  # 受控存储中的另一张工单。
    kind: Literal["related", "duplicate", "remove", "ignore"]  # 关联不合并批准结果。


class Question(Change):
    """固定一个已登记仓库的源码调查范围。"""

    project_id: str = Field(min_length=1, max_length=64)  # 仅调查，不改变写入项目。
    ref: str = Field(default="HEAD", min_length=1, max_length=200)  # 调查时解析的分支或提交。
    query: str = Field(min_length=1, max_length=500)  # 问题、异常、符号名或关键词。
    mode: Literal["search", "definition", "references", "callers", "callees", "tests", "impact"] = "search"  # 查询方向。
    share: bool = False  # 只把选定的假设和位置交给后续修复。
    answer: bool = False  # 单次同意对当前查询及有界源码调用只读模型。
    hypothesis: str = Field(default="", max_length=1000)  # 明确区分人工假设与源码实测。


class Finding(Change):
    """行级或条件级意见，必须关联固定运行。"""

    run_id: UUID = Field(strict=False)  # 候选所属运行。
    criterion_id: str = Field(default="", max_length=64)  # 可关联验收条件。
    anchor: str = Field(default="", max_length=64)  # 服务端完整补丁代码块摘要。
    line: int | None = Field(default=None, ge=1)  # 新版行号，删除行使用旧版行号。
    side: Literal["old", "new"] = "new"  # 行号所属的一侧。
    text: str = Field(min_length=1, max_length=2000)  # 具体问题或要求。
    blocking: bool = False  # 只有人工明确标为阻塞的意见阻止批准。


class Response(Change):
    """追加意见处理记录，保留每一次人工选择。"""

    state: Literal["open", "answered", "recheck", "resolved", "dismissed"]  # 处理进度。
    note: str = Field(min_length=1, max_length=2000)  # 回应或驳回依据。
    run_id: UUID = Field(strict=False)  # 本次处理所查看的候选。
    blocking: bool = False  # 审阅者明确决定是否阻止批准。
