# Agent Harness

Agent Harness 是一个面向缺陷修复的 Coding Agent 工作台。工程师可以从 GitHub、TAPD 或一段描述建单，在固定提交上复现问题、隔离修复、逐项核对证据，决定是否采纳补丁。全局助手可以跨项目查询进度和分发要求。Windows 桌面端与 Web 可在本机运行，也能连接独立执行节点，和 CLI 共用 Python Runner。

[用一张工单走完整个流程](docs/ISSUE_DELIVERY.md) · [配置执行节点](docs/WORKER.md) · [从失败记录改进策略](docs/ISSUE_IMPROVEMENTS.md#从失败记录开始) · [让 PR 审阅策略自动进化](docs/ISSUE_IMPROVEMENTS.md#pr-审阅策略自进化) · [工单架构图](docs/ISSUE_DELIVERY.md#一张工单经过哪些服务)

## 运行截图

前三张截图来自临时 Git 仓库和离线模型。其中节点验收截图展示了在断网 Docker 容器内执行编辑态和只读态两条检查的结果。点击图片可查看原图。

| 限定交付范围 | 全局助手批量派单 | 节点逐项验收 |
| :---: | :---: | :---: |
| [![限定只改 fields.py，自测文件不交付，最多返修一次](assets/screenshots/delivery.png)](assets/screenshots/delivery.png) | [![两张工单分别预览后一起确认](assets/screenshots/assistant.png)](assets/screenshots/assistant.png) | [![项目回归通过，仍有一项行为未修复](assets/screenshots/worker-checks.png)](assets/screenshots/worker-checks.png) |

以下补丁审阅与新建工单为离线示例，版本对照来自已有的 12 题开发集。

| 补丁审阅 | 新建工单 | 版本对照 |
| :---: | :---: | :---: |
| [![在会话旁逐行核对 app.py 的加法修复。当前补丁尚未独立验收。](assets/screenshots/patch.png)](assets/screenshots/patch.png) | [![把复现步骤、预期行为和验收命令写进同一张工单。](assets/screenshots/issue.png)](assets/screenshots/issue.png) | [![对照四组运行的补丁通过数、交付数和复验结果。](assets/screenshots/versions.png)](assets/screenshots/versions.png) |

## 快速开始

运行能力通过 Python 插件组合。默认 `workbench` 提供完整工作台，`minimal` 适用于文件任务和离线评测。执行 `uv run harness plugins inspect --profile minimal` 可查看插件来源、服务及各角色的阶段顺序。[插件装配与开发](docs/PLUGINS.md)

源码开发使用 Python 3.12、[uv](https://docs.astral.sh/uv/) 和 Node.js 22.12 或更新的兼容版本。以下 PowerShell 命令从仓库根目录执行。

### Windows 桌面端

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts/start-desktop.ps1
```

启动脚本会安装依赖、构建前端并打开 Electron 工作台。后续可用 `npm.cmd --prefix desktop run dev` 启动，修改前端后需先重新构建。

1. 从侧栏进入「系统设置 → 模型服务」，为预设的华东师大连接填写凭据，默认使用 `ecnu-plus`。也可添加自己的 Chat Completions 服务。桌面端通过操作系统加密保存密钥，普通对话可在输入框旁切换下一轮的模型和服务商。
2. 进入「项目管理」登记本机 Git 仓库。在「项目设置」填写项目测试命令、解释器和可选的行为检查。
3. 默认首页为「我的工单」。点「新建工单」输入现象和预期行为，必要时补充信息。确认交付范围后点「开始修复」。在工单页查看进度、反馈意见、审阅补丁和验收结果。

工单始终从固定提交创建独立工作树，批准后还要确认目标和差异才会写回。侧栏「新建对话」适合通用任务，本机默认直接修改所选目录，包含已有的未提交改动。Git 项目可以切换为独立工作树。托管节点只接受已登记 Git 项目的隔离任务。[项目与工作树](docs/LOCAL_PROJECTS.md) · [成果采纳](docs/INTEGRATIONS.md)

### Web 控制台与 CLI

```powershell
uv --cache-dir .uv-cache sync --frozen
Copy-Item harness.example.toml harness.local.toml
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
uv --cache-dir .uv-cache run harness serve --config harness.local.toml
```

首次运行时，将华东师大凭据放入启动终端的 `CHATECNU_API_KEY` 环境变量。要更换默认模型或服务商，在 `harness.local.toml` 填写对应配置。本地配置已加入 `.gitignore`。启动后打开 [本地工作台](http://127.0.0.1:8765/runs)。[模型配置示例](docs/MODELS.md)

只用 CLI 时，完成 Python 依赖和模型配置即可。下面的示例读取仓库自带的虚构日志。将 `RUN_ID` 替换为第一次运行输出的编号即可查看记录。

```powershell
uv --cache-dir .uv-cache run harness run --config harness.local.toml --workspace examples/logs --task-file examples/logs/task.md
uv --cache-dir .uv-cache run harness show RUN_ID --json
```

CLI 退出码 `0` 表示执行完成且独立验收通过，`3` 表示执行完成但未验收，`4` 表示正在等待人工输入或审批。完整交互式审批可在桌面或 Web 中完成。[任务与验收](docs/PROJECT_TASKS.md) · [退出码与运行记录](docs/TECH_DESIGN_V0.1.md)

## 工作台能力

| 能力 | 使用方式 |
| --- | --- |
| 我的工单 | 约束交付路径和测试文件，检查原版与候选的行为差异。区分 Agent 自测、项目回归、逐项验收和人工批准。[修复与审核](docs/ISSUES.md) |
| 自动接单 | 对 [GitHub 标签](docs/GITHUB.md#新单处理权限) 或 [TAPD 经办人和状态](docs/TAPD.md#按经办人同步缺陷) 单独授权发现、分析或首修。支持澄清、人工接手及有限返修。 |
| 全局助手 | 按项目、状态或来源号查询，在预览中逐单核对目标、版本和执行方式，再确认派发。可追查每项回执。[操作示例](docs/ISSUE_DELIVERY.md#全局助手和工单页) |
| 独立执行节点 | 工作台断开后任务继续执行。操作者和只读连接分权，命令在固定镜像的断网容器中运行。[部署和重连](docs/WORKER.md) |
| 失败复盘 | 关联同项目的行为失败、可信 CI、回归和人工退回，核对策略何时实际触发、是否获批和被采纳。[证据与策略](docs/ISSUE_IMPROVEMENTS.md#从失败记录开始) |
| 工单回放 | 将工单候选或 Git 提交固定为评测题，配对比较代码定位、行为检查与 Agent 修复，按试次查看证据。[题库、实验与审阅](docs/ISSUE_EVALUATION.md) |
| 评测与自进化 | 从 PR 漏报和误报生成审阅策略，从工单失败轨迹生成修复策略。两类策略分别做多轮开发配对和独立验收，按项目人工启用，可回滚。[操作与判定规则](docs/ISSUE_IMPROVEMENTS.md#工单策略自进化) · [Django 基线与聚类自进化对照](evals/evolution-v1/preregistration.md) |
| GitHub 协作 | 从绑定仓库导入 Issue，预览并确认草稿 PR，按提交跟踪 CI。失败时在原会话返修，重新验收后更新原 PR。[配置与恢复](docs/GITHUB.md) |
| 代码审阅 | 核对变更分组、行级意见、两轮补丁和回归证据，人工批准后独立确认采纳。可用六类开发样本练习审阅并导出对照记录。[第二轮操作与验证](docs/ISSUE_WORKBENCH.md) |
| 多轮任务与验收 | 在同一会话追问或追加要求，回看每轮工具回执、文件差异和测试。配置公开项目测试后，可开启最多两次的失败自动修复。[多轮任务](docs/MULTITURN_TASKS.md) |
| 权限与扩展 | 为会话选择仅研究、工作区编辑或严格审批。宿主策略限制目录和动作，项目可启用已审核的 Hooks、技能及 MCP 工具。[权限](docs/PERMISSIONS.md) · [Hooks](docs/HOOKS.md) · [Skills](docs/SKILLS.md) · [MCP](docs/MCP.md) |
| 上下文管理 | 固定项目指令和技能，每次模型请求前核算预算。`scoped` 让同一 Agent 嵌套处理子任务，保留结论、折叠重复输出，续聊时可按引用回读原文。支持与 `hybrid` 对照。[上下文管理与实测](docs/CONTEXT_MANAGEMENT.md#10-同一-agent-的子任务与原文回读) |
| 项目长期记忆 | 跨会话检索项目历史及已确认条目。选取历史运行生成整理草案，逐条核对来源并发布，后续会话可查看实际采用的修订。[项目记忆](docs/MEMORY.md) |
| 队列与中断接续 | 不同项目可并发，资源重叠的任务排队。长命令支持查看输出、停止和安全暂停。后台异常退出后，可在队列核对状态并手动接续符合条件的运行。[调度与恢复](docs/SCHEDULING.md) · [长任务](docs/LONG_RUNNING.md) |
| 委派与自动化 | 规划任务可拆成带依赖的工作项，按角色委派探索、审阅或隔离开发。时间或本机事件规则可预览、试跑和启用。[子 Agent](docs/SUBAGENTS.md) · [团队](docs/TEAMS.md) · [自动化](docs/AUTOMATIONS.md) |

普通项目命令在本机执行。会话审批约束可执行的动作，操作系统级的进程与网络隔离需由运行环境提供。真实模型请求会将任务及选入上下文的内容发送到配置的服务商。

## 可复现评测

新版与旧版、mini-SWE-agent 的独立对照见[版本评测说明](docs/VERSION_EVALUATION.md)。在工作台「评测 → 版本对照」可以查看 34 道仓库题的预检、固定响应回放和可靠性记录，按批次核对 ECNU 开发题的补丁、交付与用量，并导出逐次 CSV。开发题不计入 30 道正式题的成绩。下方历史批次的成绩只对应当时的版本。

`harness eval` 固定题集、模型配置、预算和评分条件。每个试次使用独立工作副本，宿主对候选补丁评分。Web 的「评测」页可按批次回看环境预检、逐题结果和原始运行。先用仓库自带题集做零模型预检，验证起点触发预期失败、参考解通过评分。

```powershell
uv --cache-dir .uv-cache run harness eval --suite evals/context-v1/suite.json --split dev --runs-dir .runtime/eval/runs --work-dir .runtime/eval/work --preflight
uv --cache-dir .uv-cache run harness serve --config harness.local.toml --runs-dir .runtime/eval/runs
```

2026-11-18 的 SWE-bench Verified 对照固定了 20 道题，每组每题运行一次。两题的基线适配器发生超时异常，形成 18 个有效配对。以下分母为各组全部 20 次正式试次。

| 指标 | Agent Harness | mini-SWE-agent 2.4.6 |
| --- | ---: | ---: |
| 补丁通过官方评分 | 15/20 | 16/20 |
| 正常结束且通过官方评分 | 12/20 | 15/20 |

Agent Harness 还检查最终补丁能否通过同一入口的复验，有 **11/20** 次满足这项完整交付条件。以上结果只描述该次题单。真实仓库评分需要另行准备固定版本的 SWE-bench 环境和 Docker 镜像。[冻结题单](evals/repository-comparison/protocol.json) · [评测方法与各批次记录](docs/EVALUATION.md)

## 开发与检查

完整后端回归包含外部基线和 A/C 两组对照的调度测试。首次运行时，安装锁定的评测依赖，并用仓库脚本从固定快照生成上游题目记录。

```powershell
uv --cache-dir .uv-cache sync --frozen --group evaluation
uv --cache-dir .uv-cache run --no-sync --with pyarrow python evals/swe-three-arm/build_suite.py
```

```powershell
uv --cache-dir .uv-cache run --group evaluation pytest -q
npm.cmd --prefix frontend run typecheck
npm.cmd --prefix frontend test
npm.cmd --prefix frontend run build
```

后端位于 `src/agent_harness/`，React 控制台位于 `frontend/`，Electron 宿主位于 `desktop/`。运行轨迹默认写入 `.runs/`，本地缓存和评测产物保存在 `.runtime/`、`.tmp/` 或 `output/`。这些目录可能包含任务内容、代码副本及原始日志，仅保存在本机。

构建 Windows 安装程序和便携 ZIP 可运行 `scripts/build-desktop.ps1`，产物位于 `dist/desktop/`。[桌面构建](docs/DESKTOP.md) · [前端开发](frontend/README.md) · [项目结构与文档导航](PROJECT.md)
