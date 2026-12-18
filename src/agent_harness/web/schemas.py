"""浏览器可提交的受限请求与运行视图；后端内部配置不直接作为提交入口。"""

from datetime import datetime
from uuid import UUID
from typing import Literal

from pydantic import Field, model_validator

from agent_harness.schemas import AutomationOrigin, PythonExecution, ContextView, DataModel, HumanDecision, JsonValue, RunConfig, RunEvent, RunResult, ToolName
from agent_harness.projects import ProjectReview, ProjectWorkspace
from agent_harness.web.conversation_management import ConversationManagement
from agent_harness.execution.local import LocalChangeView
from agent_harness.schemas import IssueDraft, IssueSnapshot, IssueWorkflow, MemorySelection, ModelSelection
from agent_harness.schemas import MAX_FILE_REFERENCES, ProjectFileReference
from agent_harness.model_selection import ModelProvider, ModelRole, ModelVersion
from agent_harness.permissions.models import ActionDecision, PermissionMode
from agent_harness.mcp.models import McpToolSelection
from agent_harness.runtime.pipeline import Stage


# 页面仅覆盖模型、工具、预算和上下文策略；系统提示词与凭据来源由宿主配置固定。
class RunConfigPatch(DataModel):
    mcp_tools: list[McpToolSelection] | None = Field(default=None, max_length=16)  # None 继承，[] 明确撤去所有外部工具。
    permission_mode: PermissionMode | None = None  # None继承；只能选择会话模式，不能修改宿主规则。
    memory: MemorySelection | None = None  # None 继承，只开放使用和候选选择，不允许页面修改宿主限额。
    auto_repair: bool | None = None  # 普通工单默认对公开回归返修，其他任务 None 继承；每单合计最多两次。
    provider: ModelProvider | None = None  # None 继承；选择供应商时须同时明确模型。
    requested_model: str | None = Field(default=None, min_length=1, max_length=200)  # None 沿用宿主模型。
    role_models: dict[ModelRole, ModelSelection] | None = None  # None 继承，空映射让全部角色继承父级。
    tools: list[ToolName] | None = Field(default=None, min_length=1)  # None 沿用宿主工具。
    limits: dict[str, JsonValue] | None = None  # 按预算字段局部合并，再由 RunLimits 严格校验。
    skills: list[str] | None = Field(default=None, max_length=8)  # None 沿用宿主或前轮选择；空列表明确清空。
    skill_auto: bool | None = None  # None 沿用当前配置，False 明确禁止自动启用。
    context: dict[str, JsonValue] | None = None  # 上下文策略按字段覆盖；不开放任意指令文件路径。

    @model_validator(mode="after")
    def model_pair(self) -> "RunConfigPatch":
        """要求显式供应商与模型成对提交；返回自身，缺少模型时拒绝请求。"""
        if self.provider is not None and self.requested_model is None:
            raise ValueError("选择供应商时需要同时选择模型")
        return self


# 提交任务时不接受宿主任意路径、程序参数或密钥。
class CreateRunRequest(DataModel):
    issue_id: UUID | None = Field(default=None, strict=False)  # 从工单中心启动时沿用已保存的工单。
    issue: IssueDraft | None = None  # 有值时创建本地修复工单，起点必须是独立 Git 工作树。
    mode: Literal["auto", "plan"] = "auto"  # auto允许Agent主动规划；plan由用户明确限制为先规划。
    prompt: str = Field(min_length=1, max_length=65536)  # 本次任务描述，空白由 TaskSpec 拒绝。
    workspace_id: str | None = Field(default=None, min_length=1, max_length=64)  # 普通任务工作区，与 project_id 二选一。
    project_id: str | None = Field(default=None, min_length=1, max_length=64)  # Git 项目任务编号。
    execution_mode: Literal["local", "isolated"] = "local"  # 默认所选目录；isolated仅用于显式创建Git工作树。
    base_ref: str = Field(default="HEAD", min_length=1, max_length=200)  # 固定提交引用，默认提交时 HEAD。
    verifier_id: str | None = Field(default=None, min_length=1, max_length=64)  # None 表示不独立验收。
    config: RunConfigPatch = Field(default_factory=RunConfigPatch)  # 每次运行配置，不修改服务默认值。
    model_versions: dict[ModelProvider, ModelVersion] | None = Field(default=None, max_length=3)  # 页面提交时看到的自定义端点版本，宿主作业可省略。
    file_references: list[ProjectFileReference] = Field(default_factory=list, max_length=MAX_FILE_REFERENCES)  # 发送前实际核对的引用范围和版本。


    @model_validator(mode="after")
    def task_source(self) -> "CreateRunRequest":
        """要求普通工作区与项目二选一，项目检查只能来自宿主配置；返回自身，无副作用。"""
        if (self.workspace_id is None) == (self.project_id is None):
            raise ValueError("工作区与项目必须二选一")
        if self.issue_id and self.issue is None:
            raise ValueError("从工单中心启动需要确认当前工单内容")
        if self.issue is not None and (self.project_id is None or self.execution_mode != "isolated"):
            raise ValueError("修复工单需要 Git 项目和独立工作树")
        if self.project_id is not None and self.verifier_id is not None:
            raise ValueError("项目任务不接受普通验收器")
        if self.project_id is None and self.base_ref != "HEAD":
            raise ValueError("普通任务不能指定 Git 基线")
        if self.execution_mode == "local" and self.base_ref != "HEAD":
            raise ValueError("原目录执行不能切换 Git 基线，请选择隔离执行")
        return self


# 追加要求只接受会话请求内容，工作区和验收来源继承父运行并由宿主核对。
class FollowupRequest(DataModel):
    repair_version: int | None = Field(default=None, ge=1)  # 明确基于哪次验收发起受预算限制的返修。
    issue: IssueDraft | None = None  # 普通续轮提交修订，省略则继承上轮；审批和恢复必须使用原版。
    resume: bool = False  # True 仅恢复安全暂停，沿用原预算且不能混入配置或审批决定。
    action_decision: ActionDecision | None = None  # 具体动作决定，与计划决定互斥，不接受动作参数。
    mode: Literal["auto", "plan"] | None = None  # None继承；auto不能解除未批准计划的只读状态。
    decision: HumanDecision | None = None  # 当前问题回答或计划决定；不接受模型生成的批准。
    request_id: UUID = Field(strict=False)  # 浏览器生成的UUID字符串；相同编号和载荷只执行一次。
    prompt: str = Field(min_length=1, max_length=65536)  # 本次新要求，不要求用户重述历史。
    config: RunConfigPatch = Field(default_factory=RunConfigPatch)  # 按字段覆盖前轮可编辑配置。
    model_versions: dict[ModelProvider, ModelVersion] | None = Field(default=None, max_length=3)  # 切换时提交页面确认的主模型及独立角色连接版本；普通继承可省略。
    file_references: list[ProjectFileReference] = Field(default_factory=list, max_length=MAX_FILE_REFERENCES)  # 普通续轮可引用会话实际工作区。

    @model_validator(mode="after")
    def decision_kind(self) -> "FollowupRequest":
        """保证一次请求只处理一种决定；动作审批不允许夹带设置或重新规划，返回自身。"""
        if self.action_decision is not None and (self.decision is not None or self.mode is not None or self.config.model_dump(exclude_unset=True)):
            raise ValueError("动作决定不能同时修改配置、模式或计划")
        if self.resume and (self.action_decision is not None or self.decision is not None or self.mode is not None or self.config.model_dump(exclude_unset=True)):
            raise ValueError("暂停恢复不能修改配置、权限或计划")
        if self.decision is not None and any(getattr(self.config, field) is not None for field in ("provider", "requested_model", "role_models")):
            raise ValueError("处理计划或问题时沿用原模型，请在普通消息中切换模型")
        if self.file_references and (self.action_decision is not None or self.decision is not None or self.resume):
            raise ValueError("请在普通消息中添加项目文件引用")
        if self.issue is not None and (self.action_decision or self.decision or self.resume):
            raise ValueError("请在普通续轮中修订工单")
        return self


class ConversationDelivery(DataModel):
    """会话消息所需的固定交付索引，完整证据仍由指定运行读取。"""

    changed_files: int | None = Field(default=None, ge=0)  # 固化差异的文件数；尚未核实时为None。
    artifacts: int = Field(ge=0)  # 已登记的文件与输出引用数。
    has_verification: bool  # 有当前或历史检查证据时可定位该轮输出。


class ConversationTurn(DataModel):
    """用户要求及其独立执行结果，供连续会话显示。"""

    stop_reason: str | None = None  # 区分规划结束、拒绝和实际开发完成，缺少可信终态时为None。
    run_id: UUID  # 本轮独立运行编号。
    parent_run_id: UUID | None  # 首轮为空。
    turn_index: int = Field(ge=1)  # 用户请求序号。
    prompt: str  # 本轮用户要求。
    final_answer: str | None = None  # 尚未完成或没有最终回答时为空。
    execution_status: str | None = None  # 没有建立Runner记录时为None。
    validation_status: str | None = None  # 未读取到本轮结果时不猜测通过。
    created_at: datetime | None = None  # 可信清单创建时间；准备遗留时未知。
    interrupted: bool = False  # 本轮因服务中断缺少可信终态；缺省为False。
    recovery_source_id: UUID | None = None  # 崩溃接续段的来源，普通用户轮次为空。
    delivery: ConversationDelivery | None = None  # 正在运行或无法读取时没有固定交付索引。
    file_references: list[ProjectFileReference] = Field(default_factory=list)  # 消息只返回引用摘要，正文按轮读取。


class ConversationSource(DataModel):
    """会话创建时的项目身份；同编号改指其他路径时，不把旧会话移到新项目。"""

    id: str  # 原登记编号，普通目录与Git目录统一用于列表筛选。
    kind: Literal["project", "workspace"]  # 固定来源类型，不取实际派生工作区类型。
    label: str  # 当前同身份登记名称；登记移除时使用原目录名称。
    path: str  # 会话来源绝对目录，与逐轮工作树分别保存。
    registered: bool  # 当前目录登记仍匹配编号、类型和规范路径。
    execution_mode: Literal["local", "isolated"]  # 会话固定方式；不存在从旧记录猜测模式的兼容默认值。


class ConversationRunState(DataModel):
    """会话列表使用的最新轮状态；不携带完整回答、配置或工具输出。"""

    issue: bool  # 工单的 validation_status 只代表项目回归，分项验收另有独立证据。
    execution_status: Literal["created", "running", "completed", "failed", "cancelled", "timed_out", "limit_exceeded", "waiting_input"]  # 等待用户也是真实终态，不标为开发完成。
    validation_status: Literal["unverified", "passed", "failed", "error"]  # 最新轮验收事实。
    cleanup_status: Literal["not_needed", "complete", "incomplete", "unknown"]  # 最新轮清理事实。
    active: bool  # 当前服务仍持有该轮任务，包括快照收尾。
    cancelling: bool  # 当前轮已明确请求取消。
    interrupted: bool  # 缺少可信终态且本服务未执行该轮。
    phase: str  # 当前真实执行阶段。


class ConversationSummary(DataModel):
    """一个会话只有一条导航记录；无法核对最新轮时保留入口并明确提示。"""

    session_id: UUID  # 稳定会话编号，等于首次运行编号。
    title: str  # 统一有效标题；人工名称优先，否则从首条要求生成。
    management: ConversationManagement  # 统一管理标题、整理归属及生命周期，不替换执行来源。
    entry_run_id: UUID  # 正常指向最新轮；记录异常时指向仍可读取的入口。
    latest_run_id: UUID | None  # 以会话元数据为准，无法核对元数据时为空。
    turn_count: int | None  # 已接纳用户轮数；元数据损坏时不猜测。
    created_at: datetime  # 首轮创建时间；根缺失时取最早可读清单。
    updated_at: datetime  # 已读取轮次的最后真实事件时间，不因浏览更新。
    source: ConversationSource | None  # 旧CLI等无可核对项目来源时为空，仍可全局查看。
    latest: ConversationRunState | None  # 最新轮缺失或关联异常时为空，不沿用旧轮成功。
    error: str | None = None  # 记录异常的受控中文原因。


class ConversationPage(DataModel):
    """聚合和筛选之后分页的会话列表，不是对运行分页后再去重。"""

    items: list[ConversationSummary]  # 当前页会话，按更新时间倒序。
    total: int = Field(ge=0)  # 筛选后的会话总数。
    active_run_ids: list[UUID]  # 全部实际活动主运行，不包含尚未建立 Run 的准备作业。


# 会话读取不启动任何任务，can_continue仅为初步条件，提交时重新核验代码。
class ConversationView(DataModel):
    title: str  # 与列表和侧栏一致的有效标题。
    management: ConversationManagement  # 当前管理状态，历史轮也使用同一会话管理身份。
    source: ConversationSource | None = None  # 不可变执行来源；整理导航使用management.assigned_project。
    session_id: UUID  # 会话根运行编号。
    latest_run_id: UUID  # 线性会话最新已提交轮次。
    turns: list[ConversationTurn]  # 顺序展示用户要求和各轮回答。
    can_continue: bool  # 无活动任务且最新轮拥有可核对来源时为True。
    blocked_code: str | None = None  # 当前不可继续的稳定原因。
    blocked_reason: str | None = None  # 页面可读说明。
    active_run_ids: list[UUID] = Field(default_factory=list)  # 当前会话活动运行；其他项目不阻止本会话排队。
    continuation_notice: str | None = None  # 中断接续提示；允许发送时展示，不作为阻断原因。


# 审阅动作只决定工作树去留，不改变 Runner 执行和测试结论。
class ReviewDecision(DataModel):
    decision: Literal["keep", "discard"]  # 保留工作树或移除本任务工作树。


class LifecycleComponentView(DataModel):
    """显示单个实际进入的宿主组件及其控制结果。"""

    name: str  # 稳定注册标识。
    source: str  # 提供该组件的插件 ID，来自本次阶段执行事件。
    outcome: Literal["proceed", "replan", "wait", "finish", "abort", "interrupted"]  # 实际返回或中断。
    reason: str | None = None  # 有稳定等待或终止原因时展示。


class LifecycleStageView(DataModel):
    """记录某次生命周期阶段实际执行的组件，支持实时覆盖历史快照。"""

    stage: Stage = Field(strict=False)  # 从事件的字符串校验为内核阶段枚举。
    seq: int = Field(gt=0)  # 对应事件序号；同一阶段只保留最新一条。
    components: list[LifecycleComponentView]  # 按进入顺序排列，跳过的组件不列入。


# 活动与历史运行共用同一视图，interrupted 表示缺少可信终态，绝不伪造失败结论。
class RunView(DataModel):
    issue: IssueSnapshot | None = None  # 绑定此轮的工单版本与核对指令，普通任务为 None。
    issue_workflow: IssueWorkflow | None = None  # 普通工单固定的公开测试来源、构建入口和已有测试路径。
    tool_sources: dict[str, str] | None = None  # 启动事件的工具与插件来源，尚未进入执行时为空。
    composition: dict  # 清单内固定的运行组合，仅含插件版本、来源及配置指纹。
    automation: AutomationOrigin | None = None  # 自动化来源；历史与人工接续显示同一规则/触发。
    run_id: UUID  # 与落盘登记一致的运行编号。
    prompt: str  # 原任务描述。
    workspace: str  # 模型工具、命令和验收实际使用的绝对目录。
    python_execution: PythonExecution | None  # 当轮已保存的默认解释器与源码目录；未准备时为 None，不用当前值填充。
    verification_kind: Literal["independent", "project_tests"] | None = None  # 固定检查用途；只有公开项目测试允许模型获得修复反馈。
    execution_mode: Literal["local", "isolated"] | None = None  # CLI未知为None；网页明确原目录或隔离。
    source_path: str | None = None  # 网页最初选择的项目目录，旧记录未知时不猜测。
    source_kind: Literal["project", "workspace"] | None = None  # 原目录Git任务仍按项目测试展示，无需伪造工作树审阅。
    local_changes: LocalChangeView | None = None  # 原目录每轮前后差异；隔离任务沿用项目审阅。
    created_at: datetime  # 运行创建 UTC 时间。
    result: RunResult  # 当前内存快照或日志恢复的可信结果。
    phase: str  # 最近提交的真实执行阶段。
    lifecycle: list[LifecycleStageView] = Field(default_factory=list)  # 各生命周期阶段最后一次已提交轨迹。
    event_count: int = Field(ge=0)  # 已落盘有效事件数。
    last_seq: int = Field(ge=0)  # 最后一条有效事件的序号。
    active: bool  # 服务当前仍持有的后台执行任务。
    cancelling: bool  # 取消已请求且后台任务尚未收尾。
    interrupted: bool  # 历史缺少终态且当前服务没有执行此任务。
    warnings: list[str] = Field(default_factory=list)  # 受控的读取或后台服务提示。
    config: RunConfig  # 本次配置快照，不含密钥值。
    project_workspace: ProjectWorkspace | None = None  # 会话共享目录的当前状态；历史轮次无管理权限。
    project: ProjectReview | None = None  # 旧记录与普通任务为 None；项目审阅独立于执行状态。
    context: ContextView | None = None  # 从已落盘事件还原的指令快照与最新输入检查；旧记录为 None。
    session_id: UUID | None = None  # 旧前端可缺省；服务对旧记录返回单轮会话编号。
    parent_run_id: UUID | None = None  # 本轮继承的直接前轮；首轮为空。
    turn_index: int = 1  # 用户要求轮次，与模型请求次数分别展示。
    recovery_job_id: str | None = None  # 中断作业入口。活动或已结束运行无此入口。
    recovery_source_id: UUID | None = None  # 新段接续的原中断运行，普通运行为空。


# 分页事件返回有效前缀，客户端按 seq 合并并去重。
class EventPage(DataModel):
    items: list[RunEvent]  # after 之后最多 limit 条事件。
    has_more: bool  # 当前磁盘已有更多事件可继续读取。
    last_seq: int  # 当前有效事件前缀的最大序号，不是本页最后序号。


class ProjectNameRequest(DataModel):
    """用户明确填写的项目名称；目录绑定不允许通过名称修改接口改变。"""

    label: str = Field(min_length=1, max_length=100)  # 去除首尾空白后由目录登记层校验有效名称。


class CreateProjectRequest(ProjectNameRequest):
    """确认原生文件夹选择后创建项目；只接受短期选择凭据，不接受自由输入的宿主路径。"""

    selection_id: str = Field(pattern=r"^[a-f0-9]{32}$")  # 原生选择成功返回的10分钟凭据，重启后失效。


# 用户明确保存的后续项目测试设置，不属于模型可修改的任务参数。
class ProjectSettingsRequest(DataModel):
    """用户明确保存的项目运行设置；保存只校验，不执行模型、测试或解释器。"""

    python_executable: str | None = Field(default=None, max_length=4096)  # None/空白按 PATH；非空为项目解释器路径。
    test_command: str = Field(default="", max_length=4096)  # 空字符串清空测试；仅分词，不经 Shell。
    issue_auto_repair: bool | None = None  # 仅在用户明确保存时更改自动返修授权。
    issue_repeat_limit: int | None = Field(default=None, ge=2, le=3)  # 省略沿用当前停止阈值。
    issue_commands: dict[str, str] | None = Field(default=None, max_length=12)  # 本地登记的分项命令，省略保留，空字典清空。
    search_provider: Literal["text", "python"] | None = None  # Git 项目的检索实现，显式为空时跟随宿主。
    test_timeout_seconds: float = Field(default=30.0, gt=0, le=3600, allow_inf_nan=False)  # 项目测试超时，单位秒。


class QueueSettings(DataModel):
    """后台调度的用户持久偏好；容量与串行资源规则仍由宿主控制。"""

    resume_on_start: bool  # True 允许启动后重新核验并调度未开始请求；不授权未知动作重放。
