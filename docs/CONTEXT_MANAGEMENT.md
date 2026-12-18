# 上下文管理：项目指令、分层压缩与输入预算

CLI 与网页在启动任务时固定项目约定，每次请求模型前检查完整输入。宿主保留原始事件，根据本轮预算决定哪些内容直接展示、哪些改用引用、哪些可以摘要。运行中的提醒和收尾见[执行进度和剩余预算](LONG_RUNNING.md#执行进度和剩余预算)。

## 1. 使用方式

在实际任务工作区根目录放置 UTF-8 的 `AGENTS.md`，写入代码风格、测试要求等项目约定。默认读取所选目录的当前文件，包含未提交改动；明确选择 Git 隔离时，读取固定基线创建的工作树版本。只自动加载这一份文件，README 与其他文件由 Agent 根据任务通过工具读取。

运行配置支持以下 TOML，默认值与示例一致：

```toml
[context]
load_project_instructions = true
max_input_bytes = 262144
max_project_instruction_bytes = 32768
```

三个值分别为是否加载、整体输入字节上限、原始项目指令文件字节上限。两个上限都必须是严格正整数。配置按“默认值 → TOML → 覆盖值”逐字段合并 `context`，不会因为只改整体预算而丢掉其他宿主设置。

加载开关、字节上限与压缩参数由宿主 TOML 维护；普通设置页只开放模型、工具及模型轮次、工具次数、总时限。已开始任务使用固定配置。任务详情的上下文展示来源、内容、摘要、最新拟请求轮次、输入大小和上限。刷新和服务重启后读取同一份保存记录。

详情只展示已保存的上下文事件；没有对应事件时显示“未记录”，不从当前文件推断当时加载情况。

## 2. 输入组装与计量

`context/builder.py` 的 `ContextBuilder` 在一次运行内固定任务、配置与项目指令；Agent 维护原始消息列表。每次请求前构建独立的消息和工具定义副本，适配器接收的正是本次检查的副本。

消息依次为宿主系统规则、可选的固定上下文 user 前缀（项目约定与所选技能共用一条）、实际用户任务，以及后续模型与工具消息。项目约定被标识为项目输入，不能改变宿主权限、预算或验收入口；这些边界仍由后端代码执行。工具调用、对应结果及供应商保留的 `reasoning_content` 一起参与计量，原始历史完整保存，实际模型输入可以使用下述压缩投影。

计量版本 `json_utf8_v1` 定义为：

```python
len(json.dumps(
    {"messages": messages, "tools": tools},
    ensure_ascii=False,
    separators=(",", ":"),
    allow_nan=False,
).encode("utf-8"))
```

计入 JSON 结构、转义、工具参数/结果和工具定义；空工具列表也保留在固定结构中。不计 model、stream、max_tokens 等 HTTP 封装字段。这里是确定的本地输入字节预算，不是 token 数、完整 HTTP 包大小或精确费用，不保证避免模型厂商的上下文窗口错误。供应商返回的 token 用量仍按原有字段独立统计。

输入恰好等于上限可以请求；超过上限则记录拒绝并停止，执行状态 `limit_exceeded`，结束原因 `max_model_input_bytes`。该拟请求不会增加实际模型轮次、HTTP 尝试或启动后续工具。已执行的工具和已产生文件保留，不做回滚。单次工具输出预览限制继续生效，但不代替整体输入检查。

## 3. 指令快照与错误

启动时只读取一次根 `AGENTS.md`，保存完整内容、相对来源、原始 UTF-8 字节数与 SHA-256。运行期间文件变化不会改变该次已固定输入；后续新任务会重新读取。

| status | 含义 |
| --- | --- |
| loaded | 已加载并保存完整内容，空文件也是有效快照 |
| missing | 根文件不存在，正常继续 |
| disabled | 配置关闭，不访问该文件 |
| error | 路径、读取、编码、类型或大小异常，模型请求前停止 |

文件读取受工作区及运行记录路径保护，拒绝指向外部或运行记录的链接。只读允许上限加一个字节，并检查读取前后文件身份，拒绝特殊文件及检测到的并发变化，不静默截断。当前仍是可信本地执行模式，这些检查不构成命令沙箱。

错误状态使用 `project_instructions_` 前缀：`too_large`、`invalid_utf8`、`unreadable`、`outside_workspace`、`run_records_forbidden`、`not_regular_file`、`changed`、`invalid_path`。错误快照不包含部分正文或底层异常内容；页面展示可读原因，运行状态为 failed，未请求模型。

## 4. 事件与 HTTP 契约

`RunConfig.context` 保存本次完整策略；`POST /api/jobs` 的 `create.config.context` 或 `followup.config.context` 可按字段覆盖。浏览器不能提交任意项目说明路径，宿主系统提示词和凭据仍不可从此入口修改。

新增事件沿用单写入者与连续序号：

| 事件 | payload 与时机 |
| --- | --- |
| context_prepared | `{instruction, serialization}`；指令固定后提交，包括 missing、disabled 和 error |
| context_checked | `{model_turn, input_bytes, max_input_bytes, message_count, allowed}`；每次拟请求前提交，包括超限拒绝 |

`model_turn` 是拟请求的正整数轮次；被拒绝时它可能比实际 `result.model_turns` 多一。所有大小单位为字节。`run_started` 保存初始消息与工具定义，后续消息继续增量追加，不每轮重复保存全部输入。

`RunView.context` 为 `{instruction, last_check, serialization}` 或 null。`instruction` 包含 status、固定 path=`AGENTS.md`、可空 content/sha256/size_bytes/error_code；`last_check` 尚未发生时为 null。服务从完整已落盘事件还原最新值，不依赖前端当前加载的轨迹窗口，也不会在查询时读取当前项目文件。上下文事件格式受损时显示警告与未记录，仍保留原始事件供检查。

## 5. 验证与后续边界

核心测试覆盖字节规则、恰好边界、一次快照、文件异常、首轮及工具后超限、消息配对和既有产物。Web 测试覆盖配置合并、跨应用重启、当前记录校验、SSE/分页和 Git 基线。前端检查三项任务预算的实际提交、宿主内部策略保持、上下文展示与未知状态；页面操作使用真实 Runner 和工具核对结果。

离线浏览器辅助服务可显式运行 `uv --cache-dir .uv-cache run python tests/helpers/serve_context_fixture.py`，默认端口 18769，专属记录在 `.runtime/context-browser/runs`。辅助模型检查实际收到的项目规则；“持续增长”任务执行真实文件工具后增大输入。它只证明运行链路，真实模型接入证据与本轮测试结果集中记录在 [控制台验证记录](WEB_CONSOLE.md#7-已保留的验证证据)。

[多轮任务交互](MULTITURN_TASKS.md) 已接入：从直接前轮记录重建用户、回答及配对工具消息，移除旧宿主/项目指令前缀，为新工作区重新固定当前指令；完整继承历史与新要求共同计入已有输入预算，超限明确停止。历史来源的事件序号及消息摘要在模型调用前再次核对。历史压缩通过统一构建入口接入，采用下述可追溯投影；中断后沿用普通消息核对当前代码与未知工具结果，不维护独立检查点协议。


## 6. 分层压缩策略（2026-10-22）

压缩配置逐字段合并，每次运行保存采用的策略。代码缺省值为 `off`。仓库的 `harness.example.toml` 启用 `scoped`，使用独立 TOML 的宿主可在同一位置选择策略。

~~~toml
[context]
load_project_instructions = true
max_input_bytes = 262144
max_project_instruction_bytes = 32768
compression = "scoped"          # off / window / masking / hybrid / scoped
budget_projection = true        # hybrid 与 scoped 下启用预算分页、命令节选和按需压缩
trigger_ratio = 0.8
target_ratio = 0.6              # 必须小于trigger_ratio
inline_tool_bytes = 8192        # 外置阈值，UTF-8字节，最小512
keep_recent_groups = 3          # 近期完整assistant/工具批次，1至100
max_summary_calls = 2           # 本运行摘要次数上限，0至20
max_summary_bytes = 8192        # 摘要正文上限，最小512字节
# model_context_tokens = 65536  # 可选声明；不按模型名称猜测
token_safety_margin = 2048
~~~

- off：完整历史检查，超限停止，不提供额外回读工具。
- `window` 只在窗口内展示完整工具交互，更早的批次按引用回读。
- masking：成功大输出先外置，接近预算时遮蔽旧成功结果，保留元数据与引用；不调用摘要模型。
- hybrid：规则处理后仍有压力时，才对完整旧工作片段生成结构化摘要。
- `scoped` 根据同一 Agent 的子任务开闭和工具回执内容决定本轮展示哪些历史。剩余输入继续按 `hybrid` 的预算规则处理。

compression.py维护输入投影，原列表不覆盖。run_started继续保存完整初始历史，assistant_message/tool_result追加原始执行消息；摘要用独立事件，不能混入用户真实对话。

摘要不会跨过宿主规则、当前 AGENTS.md、用户原文、最近完整批次或包含失败的批次。工具请求与结果保持配对。失败命令的长日志仍可用带原始引用的诊断节选展示，退出码和失败状态保持不变。

执行顺序：

1. 文件工具按实际回执预算返回一页。压缩器外置过长的内容，再将符合条件的重复回执改为引用。
2. 每次请求前计量。超过触发比例时按最旧优先遮蔽旧成功工具正文，尝试降至目标比例。
3. 启用预算投影后，若仍超出输入限额的 15/16，优先把较大的成功工具正文改成可回读引用。仍有压力且有摘要额度时选择旧区间。摘要输入自身也检查字节和声明窗口预算，必要时缩小选区。
4. 无工具摘要请求返回严格JSON，字段为goal、decisions、changes、evidence、open_issues、next_steps；拒绝格式无效、工具调用、截断、过大或没有实际缩小的结果。
5. 成功变换先写事件，再提交内存投影。摘要失败明确停止，不采用部分替换；最终仍超限时按字节或估算token的原因停止，不无界重试。

摘要与执行共用供应商适配器、输出上限、单轮超时、HTTP重试和运行总截止时间。model_turns、http_attempts和usage包含摘要；另有max_summary_calls子预算，并给后续正常执行至少保留一轮。结构校验不能保证语义完整，历史测试只作参考，不改变本轮宿主验收或审阅。

## 7. 证据外置与回读

### 读取文件的指定区间

`read_file` 可以按行定位或按 UTF-8 字节分页。已知目标在第 120 行附近时，可先调用下面的参数。

~~~json
{"path":"src/example.py","start_line":120,"max_lines":30}
~~~

- `start_line` 从 1 开始，`max_lines` 默认 40，范围 1 到 1,000。不能同时指定非零 `offset`。超过 8 MiB 的文件请改按字节读取。
- `offset` 是文件起点算起的字节偏移，默认 0。`max_bytes` 默认 8,192，范围 1 到 65,536，按行读取也受该上限约束。
- 若回执含 `next_line`，可从该行继续。截断可能发生在行中间，此时 `next_line` 为空，按 `next_offset` 续读才能完整接上该行。只有 `eof=true` 表示已到文件末尾。

在 `hybrid` 和 `scoped` 中启用 `budget_projection` 后，宿主会把文件路径、指纹、页码、JSON 转义和证据引用都算入 `inline_tool_bytes`。超出时沿 UTF-8 字符边界缩短本页并更新游标。连一个字符都放不下时，沿用外置回读流程。调用方应使用实际返回的游标，避免按请求的行数或字节数跳过内容。[文件工具与分页实现](../src/agent_harness/tools/files.py)

### 相同结果如何去重

启用预算投影的 `hybrid` 和 `scoped` 都会识别同一文件的相同页。宿主先真实读取文件，再核对相对路径、完整文件 SHA-256、字节起点、长度和可见正文。按行读取和按字节读取即使参数不同，只要上述事实全部相同就可复用。无法取得完整指纹或文件已经变化时不合并。`scoped` 还会核对搜索、列表和命令的工具名、参数、业务结果及截断状态。只有截断预览的命令不去重。

只有成功批次、较早原文仍可见、归档成功且确实缩小输入时，后一次结果才改为引用。`duplicate_of` 指向较早的消息位置，`context_reference` 指向这一次的原始回执。较早原文退出可见范围后，后一次原文仍可重新展示。去重只影响后续请求的输入，工具调用仍计数。

### 命令输出与历史回读

在 `hybrid` 或 `scoped` 启用预算投影后，长命令输出或已截断的预览可改用诊断节选。宿主优先保留断言、文件行号、异常栈和测试结论，找不到这些线索时保留开头和结尾。事件显示 `context_action` 的 `kind=offload`、`reason=command_excerpt`。缺少截断前的捕获流时，宿主不会据此继续裁剪失败证据。[节选规则](../src/agent_harness/context/command_output.py)

启用压缩后自动提供只读read_context，不扩大四类基础工具的文件或命令权限。额外定义参与输入计量，调用占工具次数，页面明确显示历史回读。

~~~json
{"reference":"ctx:<run_uuid>:<sha256>","offset":0,"max_bytes":4096}
~~~

offset与next_offset按字节；单页64至16384字节，使用返回游标继续。UTF-8末尾保持字符完整；非UTF-8捕获流以替代字符展示并标记decoding_replaced。

归档在受保护的运行context目录，以内容SHA-256命名。模型只提交引用，不能提交磁盘路径。单对象最多8MiB、本运行新增对象合计64MiB；容量不足不发布引用，原结果保留并继续受输入预算限制。读取检查摘要、普通文件身份与路径，拒绝链接。祖先回读沿同会话父链核对可信终态，最多256个关系，不开放其他会话。

文件游标与归档游标独立。`read_file` 的 `next_offset` 用于继续读取当前文件，`read_context` 的 `next_offset` 用于继续读取归档对象。引用保存当时的工具回执，可能仅含一页。命令结果外置时，`captured_streams` 可提供 stdout 和 stderr 的实际捕获日志引用，不可用的流列入 `unavailable_streams`。若 `capture_output_limit_exceeded` 为真，未捕获的部分无法从归档恢复。

read_context的最新结果不会立即再次外置，避免刚取回就被替换。读取历史不重放工具，也不能证明当前文件与历史相同。

## 8. 跨轮摘要与事件契约

追加仍先重建完整父原始历史并核验事件序号和消息摘要。开启压缩时只复用前轮最终仍生效的工作摘要，已被覆盖的中间版本不重复导入：核对原始消息范围、SHA-256和归档正文，按新旧指令前缀长度调整索引，在新运行中发布摘要引用。reason=inherited不产生额外模型调用；来源无法核对以context_projection_unverified停止。旧运行日志、摘要和代码不变。

| 事件 | 事实 |
| --- | --- |
| context_action | offload、mask、summary、summary_failed、scope_fold、deduplicate。记录原始消息零基半开区间、指纹、引用、整体输入前后字节数及触发原因。scope_id 标识折叠的子任务，duplicate_of 指向较早的相同输出。 |
| context_compaction_started | 选区、实际摘要请求messages/tools、输入大小、本运行摘要序号 |
| context_summary_response | 实际摘要响应，和执行assistant_message分别保存 |
| model_request_started / model_response | purpose区分execution与summary，统一模型和用量计数 |
| context_checked | 新增purpose、raw_input_bytes、estimated_input_tokens、max_input_tokens；旧字节计量版本不变 |

RunView.context新增actions（最近50条）、action_count和summary_calls，完整记录仍在事件中。查询/重启只读，不触发压缩、模型或工具。上下文检查器显示前后大小、范围、来源、摘要字段、失败和跨轮复用；聊天内容保持完整。

token估算使用UTF-8字节启发式、消息开销和15%余量，可用实际供应商prompt_tokens保守上调比例。未声明窗口时只展示估算并执行字节硬限制；声明后减去最大输出和token_safety_margin作为估算输入限制。它不是精确tokenizer，不能保证厂商不会拒绝请求。

## 9. 验证与边界

回归覆盖中间证据回读、UTF-8分页、对象篡改和跨会话拒绝、失败/近期保护、规则模式不调用摘要、摘要有效/无效/非缩小、取消、零摘要预算、命令捕获流、跨轮复用、旧记录与重启只读。页面辅助服务：

~~~powershell
uv --cache-dir .uv-cache run python tests/helpers/serve_compression_fixture.py --port 18774
~~~

此服务使用脚本化模型，执行真实Runner、文件工具、回读、独立宿主验收和文件快照；专属记录在.runtime/compression-browser/runs。验证证据集中维护于WEB_CONSOLE.md。

首版尚无向量检索、子Agent隔离、可进化过滤规则或摘要语义质量保证。摘要只投影模型输入，不保存文件或进程的执行状态。全部用户要求、失败信息或单个受保护工具批次本身占满预算时仍会停止，不能宣称无限会话或已证明能力提升。

参考：[DeepSeek裁剪](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/compaction/compaction-tool-result-pruner/README.md)、[DeepSeek压缩](https://deepseek-harness.github.io/deepseek-harness/en/reference/subsystems/compaction)、[Deep Agents](https://docs.langchain.com/oss/python/deepagents/context-engineering)、[Observation masking实证](https://arxiv.org/html/2508.21433v3)。本项目采用自己的Python实现，不声称复现其评测成绩。

## 10. 同一 Agent 的子任务与原文回读

在 `scoped` 模式下，根 Agent 可用 `open_scope(title, task_id?)` 开启多步排查。工具返回稳定的 `scope_id` 和父任务编号。可选的 `task_id` 必须属于当前会话的任务清单。内层工作完成后用 `close_scope(scope_id, result)` 提交结论，继续处理父任务。简单任务可以直接执行。开闭工具都计入工具预算，可以和已确定、互相独立的读取放在同一轮。

例如，先开启“核对旧日志”，连续读取历史记录，再以“错误首次出现在第三次重试”关闭。父任务下一次看到这条结论和原文引用。模型需要核对第三次重试的精确日志时，用 `read_context` 按字节取回当时的记录。开启或关闭所在的整批调用均保留，避免同批的其他回执丢失。范围内部的用户要求、独立答复、包含失败的整批调用继续可见。归档超额时仍可提交结论，宿主跳过这次范围折叠。

子任务范围折叠和[重复结果去重](#相同结果如何去重)分别记录。前者保留关闭范围时的结论，后者保留同一次调用的独立回执引用。

范围状态由已提交的工具回执重建。关闭请求已发出但回执未落盘时，中断续聊仍看到该子任务处于进行中。关闭已提交时，宿主先核验归档再生成折叠输入。网页从 **本轮详情 → 诊断 → 上下文与指令** 展示父子关系、状态、结论、每次折叠前后的大小，以及最近 50 条成功回读的字节区间。

实现借鉴 Spine 的同一 Agent 嵌套子任务、ReFold 的可逆输入投影，以及 Adaptive Context Elasticizer 按任务状态选取历史的思想。本项目用工具回执、内容指纹和预算规则决定取舍，额外模型调用只来自已有的预算摘要机制。[Spine](https://arxiv.org/abs/2610.37224) · [ReFold](https://arxiv.org/abs/2610.07863) · [Adaptive Context Elasticizer](https://arxiv.org/abs/2606.31564)

### 离线对照

仓库根目录运行 `python -m tests.helpers.compare_scope_context` 可复现。它在三个既有开发题的独立副本中执行相同的读写决定，使用原题评分器，每次输入上限 65,536 字节，每个试次最多 16 个模型回合。下表为一次实测中所有请求的累计输入字节，包含系统提示、工具声明和实际发出的开闭轮次。

| 开发题 | hybrid | scoped 单独开闭 | scoped 与读取同批开闭 |
| --- | ---: | ---: | ---: |
| 去重词列表（短题） | 178,867 | 184,437（未开启子任务） | — |
| 统计词频（读历史） | 446,618 | 496,833 | 426,503 |
| 汇总账户（读历史） | 449,141 | 499,260 | 429,026 |

8 个离线试次均通过原题评分，额外摘要调用均为 0。两个长题各包含四段历史读取和一次复读。单独开闭多用两轮，累计输入比 `hybrid` 增加约 11%。将开闭和读取同批提交时，模型轮次都为 10，累计输入分别减少 4.50% 和 4.48%。短题在每次请求中多带 1,114 字节的工具定义与指引。报告同时保存逐轮输入和峰值，这两道长题的单次输入峰值均略高于 `hybrid`。真实模型的决策、token 用量和费用仍需单独测量。


## 手动技能与固定前缀（2026-10-23）

所选 SKILL.md 在启动时完整加载并固定于项目约定所在的 user 前缀；即使没有 AGENTS.md，只要有技能就仍有这条前缀。续轮移除旧宿主/项目/技能前缀，依据本轮选择重新读取，不在原历史中反复附加旧正文。压缩器按本轮前缀长度映射继承摘要，支持选择、清空及再次选择时的 2↔1 条前缀变化。

context_prepared 新增 skills 与 skill_error，RunView.context 原样聚合；正文与工具定义一起计量，不能被输出外置、遮蔽或摘要替换。加载失败保存受控原因并在调用模型前停止。宿主目录、快照字段、选择继承和大小限制见 [任务技能](SKILLS.md)。


## 单文件维护任务的可编辑收尾提醒

宿主已安排独立验收、并且题面限定单一写入目标时，可在本次运行的 `context.closeout_advice_target` 登记目标路径。默认值为 `None`。此字段仅用于向模型展示任务范围，实际写权限仍由工具和审批策略判定。它与会收回末轮工具的 `root_handoff` 互斥。

在文件工具和只读记忆工具组成的根运行中，剩余 3、2、1 个模型回合时，Runner 核对最新成功写入的文件指纹，把当前目标、其他已核对的写入及自测不可用状态附加到该次模型输入。每次请求仍计入正常预算，第 12 轮仍有原编辑工具。Run 详情中的「可编辑收尾提醒」记录当时的事实，模型的最终答复与独立评分分别保存。

## 项目长期记忆联动（2026-10-31）

项目知识通过 MemoryController 在实际执行时固定，ContextBuilder 将少量相关条目与已有规则、技能共用固定 user 前缀，修订固定而类型视图随宿主阶段和工具路径重新选择；无可用记忆时不额外创建前缀。自动正文、工具声明和显式回读全部计入原整体预算，正文按条减少，不能放宽上限。跨轮前缀映射使用统一 has_fixed_context；旧轮 memory_search/get/propose 成功结果不重复作为当前知识输入，包含这些结果的旧摘要不直接继承，原始日志保持。

memory_prepared/selected/read/proposed 在 ContextView.memory 聚合当轮真正注入、回读、候选和跳过原因。此处是固定证据，候选当前人工决定另从项目记忆 API 读取。作业仍通过 POST /api/jobs 接纳，config.memory 仅允许 use/capture 两个选择；宿主限额在接纳时冻结，内容版本在出队时取得。type 现驱动结构、触发和呈现；首次路径约定命中可暂停尚未执行的变更并先交回模型重审。uses 保存各次实际输入，不能把仅可检索知识冒充已注入。完整协议和验收见[项目记忆](MEMORY.md)。


2026-11-04 真实开发委派补验发现任务反馈丢失：规划状态投影只替代成功enter_plan_mode/submit_plan，task_create/task_update的实际配对回执保留，由常规工具压缩处理。最新任务概览仍逐轮注入；它不代替刚执行操作的返回编号、版本与成功反馈。离线Runner回归覆盖创建后按真实回执编号读取工作项，原始轨迹不修改。
