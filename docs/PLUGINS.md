# 插件装配与开发

AgentHarness 在 Python 进程内装配受信任插件。业务模块贡献工具、服务和阶段，宿主负责执行租约、权限、预算、持久证据和最终验收。设计参考了 DSH 的服务依赖、可撤销注册、作用域与组合配置。[DSH 架构](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/architecture.md) · [Cordis 入门](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/cordis-primer.md)

## 选择并检查组合

```powershell
uv run harness plugins inspect --profile workbench --host desktop
uv run harness plugins inspect --profile workbench --host evaluation
uv run harness plugins inspect --profile minimal
uv run harness plugins inspect --config harness.example.toml
uv run harness run --profile minimal --workspace . --task "读取 README.md，概述启动方式"
```

`workbench` 包含内建业务组。`minimal` 包含运行宿主、上下文、默认循环、模型适配器和文件工具。每次实际运行的授权与用户工具选择会进一步收窄可用能力。启动 Web 或 Electron 时，宿主额外挂载 HTTP 或原生能力。设置页显示宿主组合，运行详情显示当次 Run 快照。

评测、Web 和桌面宿主装配 `host.evaluation`，依赖 `workspace.search`。它提供 `evaluation.dataset`、`evaluation.executor`、`evaluation.grader`、`evaluation.metrics`、`evaluation.diagnostics` 与 `evaluation.study` 六个服务。题库、独立检查和人工标注只由宿主使用。进入普通运行时重新按组解析配置，模型无权调用评分服务。具体协议见[工单回放](ISSUE_EVALUATION.md)。

在运行 TOML 中声明根字段和插件配置。例如最小文件任务可以增加命令组，再由宿主策略决定执行命令是否需要批准。

```toml
tools = ["read_file", "search_files", "run_command"]

[plugins]
profile = "minimal"
bundles = ["commands"]
```

可用业务组包括 `commands`、`context`、`planning`、`memory`、`skills`、`hooks`、`mcp`、`subagents` 和 `teams`。团队使用子 Agent 服务，在最小组合中应同时添加两组。`enable` 追加特定插件 ID，`disable` 接受插件或组名。完整工作台中可用 `disable = ["memory"]` 一起移除记忆服务、记忆工具和输入阶段。配置使用 `scoped` 压缩时须包含上下文工具组，强制规划须包含提交方案的工具。

## 按项目装配检索器

`tools.files` 通过 `workspace.search` 声明检索依赖，保留 `search_files` 的参数校验、读权限、规划和子角色授权。运行详情里的工具来源是 `tools.files`，插件组合中的 `services["workspace.search"]` 给出本轮使用的检索提供者，插件版本和配置摘要随组合指纹一起固定。

| 提供者 | 适用范围 | 调用示例 |
| --- | --- | --- |
| `search.text` | 默认字面量检索，区分大小写 | `{"query":"class Payment","glob":"**/*.py"}` |
| `search.python` | 同时支持字面量和 Python 定义定位，省略 mode 时仍搜索字面量 | `{"query":"Payment","mode":"python_symbol"}` |

Python 定义定位在受监督子进程内解析 UTF-8 的 `.py` 和 `.pyi` 文件，按完整标识符匹配类、函数、方法和异步函数，结果给出工作区相对路径和定义行号。注释、字符串和调用处可用字面量模式另查。遇到语法错误会记录 `skipped.python_parse_error` 并标记结果不完整。两种模式共享目录授权、文件大小、累计读取、命中数量、预览与超时限制。

通过运行 TOML 为 CLI 或宿主选择 Python 检索器时，在根工具清单中保留 `search_files`，并替换默认提供者。用 `harness plugins inspect --config ...` 核对服务来源。

```toml
tools = ["read_file", "search_files"]

[plugins]
disable = ["search.text"]
enable = ["search.python"]
```

Python 宿主可在接纳新任务前调用 `with_search_provider(config, provider)`。传入 `None` 继承宿主，传入 `"text"` 或 `"python"` 得到独立配置。第三方实现可向内核提供 `WorkspaceSearch` 服务，声明参数模型、工具描述和实际处理函数。宿主已选第三方提供者时，项目覆盖将提示冲突。两个提供者同时生效、文件工具缺少检索服务或服务契约错误时，装配阶段会拒绝任务。已有运行继续由原快照核对服务版本。

## 插件怎样接入

装配器先验证每个插件的公开配置，再按 `requires` 列出的服务找到提供者。两个插件提供同一服务、必需服务缺失、依赖成环、同名工具或阶段重复都会终止装配。`setup(ctx, config)` 在静态编译时运行，适合登记定义。需要打开的客户端、工作进程或文件应在作用域资源工厂中创建。

下例增加一个用户可选择的工具。将模块作为受信任 Python 包提供，业务包可使用自己的名称。

```python
from pydantic import BaseModel, ConfigDict
from agent_harness.kernel import Plugin
from agent_harness.tools.catalog import READ, ToolDefinition, tool_result


class BuildInfoArguments(BaseModel):
    """读取构建信息时不接受额外参数。"""

    model_config = ConfigDict(extra="forbid")


async def build_info(executor, name, arguments, call):
    """返回当前包的构建标识；无需读取用户文件，调用身份和权限由宿主核验。"""
    return tool_result({"build": "local-demo-1"})


def setup(ctx, config):
    """向宿主 ctx 登记可选工具；本插件没有可配置参数。"""
    definition = ToolDefinition("build_info", BuildInfoArguments, "读取本地插件构建标识。",
                                build_info, READ, label="读取构建信息")
    ctx.contribute("tools", definition.name, definition)


PLUGIN = Plugin("local.build-info", "1", setup)
```

在包的 `pyproject.toml` 登记入口，并将包安装在实际启动 Harness 的 Python 环境。

```toml
[project.entry-points."agent_harness.plugins"]
"local.build-info" = "my_package.build_info:PLUGIN"
```

运行 TOML 在顶层工具列表加入 `"build_info"`，并在 `[plugins]` 加入 `enable = ["local.build-info"]`。用 `plugins inspect --config ...` 核对来源，再发起任务。内嵌 Python 宿主和测试也可以用 `with use_plugins(PLUGIN):` 包住整个宿主生命周期；仍需通过配置选择插件。标准 Windows 发布包包含内置插件，分发自定义冻结包时需要一起收集实现和入口元数据。

## 服务、阶段与作用域

| 位置 | 插件作者使用的契约 |
|---|---|
| 服务 | 插件用 `provides` 和 `ctx.provide(key, value)` 提供实现。依赖方用 `requires` 声明所需服务，然后用 `ctx.get(key)` 取得。在同一组合中替换实现，要停用默认提供者并启用提供相同服务的插件。 |
| 模型 | `model.factory` 使用当次冻结的配置和凭据构建客户端，返回可异步关闭的资源。请求、重试、流式增量及其预算记录仍经统一入口。 |
| 执行循环 | `agent.loop` 接收 `AgentLoopDriver`。用 `request()` 请求模型，收到工具批后用 `execute_tools()` 执行，收到文本后用 `candidate()` 取得候选答复。宿主在候选返回后执行验收，父子段共享预算规则。 |
| 工具 | `ToolDefinition` 登记参数模型、处理函数、权限类型和可见性。只有设置了 `label` 的工具可由用户主动选择。派生工具由能力及运行状态决定，父级授权和角色可以进一步收窄它们。 |
| 阶段 | `ctx.contribute("stages", name, component)` 贡献有角色及读写约束的阶段。硬顺序用 `after`，可选业务阶段用 `after_if_present`。编译器为每种角色生成顺序表；运行详情中的阶段轨迹来自实际已执行事件。 |
| 资源 | `ctx.effect("host" / "run" / "agent", name, factory)` 挂载资源。工厂接收当前所有者并返回异步上下文管理器；后续挂载失败、执行异常、取消或正常退出都会逆序释放先前资源。 |
| 文件工具调用 | 参数、实际目标和权限经校验后，宿主记录启动事实；每次调用有独立的 `ToolInvocation`，携带调用 ID、截止时间及写入证据记录器。 |

业务代码需要打开文件或启动命令时，复用相应的受控工作区和进程服务。插件在 Python 进程中执行，包的安装与登记属于宿主操作。插件配置仅存公开行为参数，凭据使用宿主环境变量或原生凭据引用。

## 队列、审批和历史

作业接纳时固定运行组合。宿主在启动前重新对照插件 ID、版本、配置摘要及执行顺序；出现差异会给出 `composition_changed` 和相关插件。等待审批、暂停与崩溃接续也核验原组合。权限决定还会验证原参数、工作区、目标和执行预算。没有足够证据的副作用继续进入“待核对”。

运行清单保存静态来源。当前段实际开放的工具及其插件来源写在 `run_started`，实际走过的组件写在 `pipeline_stage`。读取历史使用该次运行的记录。修改插件执行行为或契约时要更新插件版本，保证已有审批能够识别实现变化。

上下文评测会在建立批次前检查每个 Harness 分组需要的工具。`harness eval --profile minimal` 默认执行关闭压缩的 `off` 组；加上提供 `read_context` 的业务组后，默认也对照 `hybrid`。冻结协议保存本次插件组合，报告记录模型工厂来源。显式注入客户端或传输的评测显示为脚本模式，替换模型工厂的评测标出插件 ID。

## 工单服务与项目检索

Web 和 Electron 由宿主选择 `host.issues` v3，`host.web` 显式声明八个服务依赖。两者都不注入普通 Runner。保留 Python 原生插件协议，不加载 Node.js Cordis 包。宿主继续持有凭据、进程、资源租约、批准和采纳权限。

| 服务 | 唯一职责 |
| --- | --- |
| `workspace.symbols`、`workspace.index` | 解析 Python 静态关系，按授权路径和固定提交构造可回读的调查结果 |
| `issue.materials`、`issue.evidence` | 校验材料及脱敏预览，管理验收作业、回执和决定 |
| `issue.source.github`、`issue.source.tapd` | 由 Web 和桌面宿主独立装配，按项目读取外部报告、核对授权版本、保存去重映射和本地材料 |
| `issue.routing` | 按项目、来源、会话和工单阶段只读预览去向。宿主确认目标后，沿用队列或运行收件箱写入投递回执 |
| `review.grouping`、`review.analysis` | 按完整补丁切分锚点，生成规则意见或无工具模型意见 |
| `knowledge.experience` | 校验目标采纳记录和文件指纹，经人工确认后写入项目记忆 |

项目设置中「代码检索」决定 `workspace.search` 的提供者，「插件与索引」展示当前提供者、服务依赖及解析缓存数量。「清空索引缓存」只回收该仓库的派生数据，下次调查重建。Python 检索提供者 v2 在 `search_files` 下接受 `python_symbol`、`find_references`、`find_callers`、`find_callees`、`find_related_tests` 和 `get_impact_scope`。工具扫描实际授权工作区，调查页面读取固定 Git 版本，二者共用[静态解析器](../src/agent_harness/intelligence/symbols.py)。手工注册的第三方检索器若没有固定版本实现，调查将明确提示能力不可用。

工单续轮存在前一批检查时，`tools.tasks` v2 可提供 `read_issue_evidence`。仅接受本轮上下文给出的 `job_id`，同时核对工单和会话归属，传 `check` 可读该命令两侧的脱敏输出尾部。不能用该工具调用命令或查询任意作业。

两个来源分别由 `forge.github` v2 和 `forge.tapd` v1 提供。可在插件配置的 `disable` 中单独停用。共同入口 [import_report](../src/agent_harness/forge/sources.py) 在网络访问完成后重新核验绑定并执行本地事务。普通模型运行和离线评测不会获得工单平台凭据。模型只返回行为描述，宿主负责确定 [公开测试入口](../src/agent_harness/issues/discovery.py)、[修复前复现和补测提示](../src/agent_harness/runtime/issue_workflow.py) 及 [报告证据](../src/agent_harness/issues/report.py)。

## 源码入口

| 内容 | 位置 |
|---|---|
| 注册事务、服务依赖、资源清理 | [kernel](../src/agent_harness/kernel/__init__.py) |
| Profile、Bundle、宿主装配和指纹 | [composition](../src/agent_harness/composition/__init__.py) |
| 内建工具与工具作者接口 | [工具插件目录](../src/agent_harness/tools/plugins.py) · [工具声明](../src/agent_harness/tools/catalog.py) |
| 检索服务与受监督搜索 | [提供者契约](../src/agent_harness/tools/search_plugin.py) · [文件扫描](../src/agent_harness/tools/files.py) · [受监督进程](../src/agent_harness/execution/search_worker.py) |
| 父子执行、生命周期和必需门禁 | [执行段工厂](../src/agent_harness/runtime/factory.py) · [阶段编译](../src/agent_harness/runtime/assembly.py) |
| Web 与桌面能力 | [宿主插件](../src/agent_harness/web/plugins.py) |

## GitHub 适配器

Web 和 Electron 组合默认装配 `forge.github` v1。它依赖 `issue.evidence`，提供以下五个 Python 服务。可在插件组合的 `disable` 列表中加入 `"forge.github"`。停用后仍可回看本地记录，宿主不会启动 GitHub 接收器和轮询器。CLI Runner 和普通模型工具不获得远端授权。

| 服务 | 负责的工作 |
| --- | --- |
| `forge.repository` | 核对账号、仓库身份、分支和接口响应 |
| `forge.issues` | 读取 Issue 及其评论 |
| `forge.pull_requests` | 查询、创建和更新同仓库草稿 PR |
| `forge.checks` | 按提交和重跑批次读取 Checks、状态和 Actions |
| `forge.events` | 将已验签的事件解析为仓库同步提示 |

[适配器](../src/agent_harness/forge/github.py) 只负责 GitHub 协议。凭据保管、人工批准、作业租约、发布回执、失败证据和停止条件由宿主管理。操作流程见 [GitHub 协作](GITHUB.md)。
