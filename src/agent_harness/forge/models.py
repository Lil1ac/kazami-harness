"""宿主接受的有限操作。客户端不能指定远端 API 地址、磁盘路径或待推送的文件树。"""

from typing import Literal
from uuid import UUID

from pydantic import Field, SecretStr
from agent_harness.schemas import DataModel, IssueDraft, IssueDelivery


class Connection(DataModel):
    """桌面连接传入一次性密钥，Web 连接传入宿主配置的别名。"""

    alias: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,30}$")  # 独立连接名，也是 Web 凭据后缀。
    token: SecretStr | None = None  # 仅桌面创建时提供，永不写入公开连接记录。


class Binding(DataModel):
    """将已登记 Git 项目与一份远端身份绑定。"""

    connection: str = Field(max_length=32)  # 本机连接别名。
    repo: str = Field(pattern=r"^[\w.-]{1,100}/[\w.-]{1,100}$")  # 可读的 owner/name，绑定时解析稳定编号。
    base: str = Field(default="", max_length=160)  # 空值采用仓库默认分支。
    prefix: str = Field(default="kazami", pattern=r"^[a-zA-Z0-9_-]{1,40}$")  # 修复分支前缀。
    minutes: int = Field(default=0, ge=0, le=1440)  # 轮询间隔分钟，零仅手动。
    enabled: bool = True  # 停用后冻结所有读取与新动作。


class TapdBinding(DataModel):
    """把一个本地项目关联到 TAPD 空间；Web 只接收别名，桌面通过私有桥保存凭据。"""

    workspace_id: str = Field(pattern=r"^[1-9][0-9]{0,19}$")  # TAPD 空间编号，按字符串传递，避免精度损失。
    alias: str = Field(pattern=r"^[a-z][a-z0-9_]{0,30}$")  # Web 环境变量后缀或桌面连接显示名。
    username: SecretStr | None = None  # 桌面 Basic Auth 用户，使用令牌时省略。
    password: SecretStr | None = None  # 桌面 API 密码；不能与 token 并用。
    token: SecretStr | None = None  # 桌面 OAuth 访问令牌，可替代账号密码。


class ImportRequest(DataModel):
    """按用户核对的预览建立外部映射。"""

    source: Literal["github", "tapd"] = "github"  # 指定宿主装配的来源，默认读取 GitHub Issue。
    url: str = Field(min_length=1, max_length=420)  # 已绑定的工单链接；TAPD 同时接受完整数字编号。
    item_type: Literal["bug", "story", "task"] = "bug"  # 使用数字编号导入 TAPD 时选择对象类型。
    attachments: list[str] = Field(default_factory=list, max_length=8)  # 仅选中的 TAPD 附件编号，不接受 URL。
    supplement: str = Field(default="", max_length=8000)  # 用户对澄清问题的答复，和远端原文分开标注。
    version: str = Field(default="", max_length=64)  # 预览指纹变化后必须重新预览。
    draft: IssueDraft | None = None  # 省略只预览，不创建工单。


class Publish(DataModel):
    """在已批准的候选上生成可编辑的发布预览。"""

    run: UUID = Field(strict=False)  # 已批准且仍为最新的候选。
    title: str = Field(default="", max_length=220)  # PR 标题，为空时按工单生成。
    body: str = Field(default="", max_length=30000)  # 用户确认对外公开的正文。
    message: str = Field(default="", max_length=1000)  # Git 提交说明。
    base: str = Field(default="", max_length=160)  # 目标分支，必须与固定基线一致。
    branch: str = Field(default="", max_length=180)  # 首次可选专用分支，更新时沿用原分支。
    reference: bool = True  # 在生成的正文中引用关联 Issue。


class Confirmation(DataModel):
    """只有用户确认的预览编号和完整指纹可以创建发布作业。"""

    preview: UUID = Field(strict=False)  # 已保存的预览编号。
    fingerprint: str = Field(min_length=64, max_length=64)  # 完整预览指纹。


class IntakePolicy(DataModel):
    """只授予新单处理权限。每个字段随规则确认冻结，既不覆盖宿主限制，也不授权发布。"""

    mode: Literal["manual", "analyze", "start"] = "manual"  # 仅发现、自动分析并建单、额外自动首修。
    batch: int = Field(default=3, ge=1, le=20)  # 一次同步最多自动分析的工单数，避免首次连接耗尽预算。
    turns: int = Field(default=20, ge=1, le=200)  # 单张工单首轮模型调用上限，实际取宿主和本值中更小的值。
    tools: int = Field(default=40, ge=1, le=500)  # 首修工具调用上限。
    seconds: int = Field(default=300, ge=1, le=7200)  # 单次修复时限，单位秒。
    repairs: int = Field(default=2, ge=0, le=2)  # 回归、差分、CI 合计自动返修额度。
    delivery: IssueDelivery = Field(default_factory=IssueDelivery)  # 所有自动建单均沿用此限制，不读取远端的路径授权。
    checks: list[str] = Field(default_factory=list, max_length=24)  # 允许自动执行的登记检查名，空表时逐次确认。


class TapdRule(DataModel):
    """只读同步当前处理人的缺陷，不依赖 GitHub 授权。"""

    owner: str = Field(min_length=1, max_length=100)  # 精确匹配处理人，禁止空条件拉取整个空间。
    statuses: list[str] = Field(min_length=1, max_length=20)  # 明确选择的工作流状态，已关闭对象不参与。
    minutes: int = Field(default=0, ge=0, le=1440)  # 轮询周期分钟数，0 表示只接受人工同步。
    intake: IntakePolicy = Field(default_factory=IntakePolicy)  # 发现之后可单独授权自动分析和首修。


class Supplement(DataModel):
    """对待分拣项补充事实或人工接手，必须携带界面看到的修订号。"""

    version: str = Field(pattern="^[a-f0-9]{32}$")  # 防止旧的问题覆盖新材料。
    text: str = Field(default="", max_length=4000)  # 只保存到本地，不向远端提交评论。
    action: Literal["retry", "take"] = "retry"  # 再次分析或停止本项自动化。


class Rule(DataModel):
    """每项目的 GitHub 规则。编辑生成新版本并停止旧规则。"""

    intake: IntakePolicy = Field(default_factory=IntakePolicy)  # 标签只决定发现，明确选择后才会发送给模型。
    label: str = Field(default="", max_length=80)  # 限定待处理的 Issue 标签，空为全部。
    issues: bool = True  # 允许发现未导入的问题。
    comments: bool = True  # 新增补充资料时提醒。
    reviews: bool = True  # 新审阅意见提醒。
    ci: bool = True  # 失败分拣和通知。
    repair: bool = False  # 仅已登记项目也许可时，按固定版本自动返修。
    merged: bool = True  # 合并后通知。


class Version(DataModel):
    """动作绑定用户刚看到的状态。"""

    version: str = Field(min_length=1, max_length=80)  # 规则、接手或失败证据版本。


class Comment(DataModel):
    """用户单独确认的公开评论，不能由规则或模型自动代发。"""

    request: UUID = Field(strict=False)  # 相同评论操作的幂等编号。
    version: str = Field(max_length=64)  # 当前绑定版本。
    number: int = Field(gt=0)  # 用户已看见的 Issue 编号。
    text: str = Field(min_length=1, max_length=6000)  # 只发送用户确认的正文。


class Transfer(Version):
    """转交给本机维护者或人工恢复执行。"""

    owner: str = Field(max_length=80)  # 只记录责任人，不赋予身份权限。
    note: str = Field(min_length=1, max_length=1000)  # 接手或恢复说明。
    action: Literal["take", "resume"]  # 接手时停止后续自动作业。
