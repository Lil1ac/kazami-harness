/** Python 数据模型的浏览器表示；字段名与后端持久化及 HTTP 契约保持一致。 */

/** 宿主固定的自动化执行来源，页面不能在普通任务请求中构造。 */
export interface AutomationOrigin {
  rule_id: string; // 稳定规则编号。
  revision: number; // 接纳定义版本。
  fire_id: string; // 唯一触发编号。
  grant_generation: number; // 绑定的授权代次。
}
export type ExecutionStatus =
  | 'created'
  | 'running'
  | 'completed'
  | 'failed'
  | 'cancelled'
  | 'timed_out'
  | 'limit_exceeded'
  | 'waiting_input';
export type ValidationStatus = 'unverified' | 'passed' | 'failed' | 'error';
export type CleanupStatus = 'not_needed' | 'complete' | 'incomplete' | 'unknown';

/** 会话权限模式；宿主规则仍可进一步限制，模式不声明操作系统隔离。 */
export type PermissionMode = 'research' | 'workspace_edit' | 'strict';

/** 宿主固定权限上限；页面不能提交或修改。 */
export interface PermissionPolicy {
  external?: 'allow' | 'deny' | 'ask'; // MCP 宿主上限，实际审批仍以服务端判定为准。
  automation_grants: boolean; // 宿主显式允许规则级持续授权，默认关闭。
  read: 'allow' | 'deny' | 'ask'; // 项目读取上限。
  write: 'allow' | 'deny' | 'ask'; // 项目文件写入上限。
  command: 'allow' | 'deny' | 'ask'; // 本机命令上限。
  verification: 'allow' | 'deny' | 'ask'; // 自动检查同样需要授权。
  read_roots: string[]; // 相对于实际工作区的可读目录。
  write_roots: string[]; // 相对于实际工作区的可写目录。
  approval_ttl_seconds: number; // 审批包含排队在内的有效秒数。
}

/** 一条不可变动作及当前处理状态；历史快照保留当时状态。 */
export interface PermissionAction {
  hook?: { key: string; event: string; input: Record<string, unknown>; fingerprint: string }; // Hook 本次命令的固定事件输入，独立于脚本审核。
  child_run_id?: string; // 开发子项动作的来源，无值表示根动作。
  child_parent_id?: string; // 原子日志父归属，不授予新权限。
  id: string; // 动作UUID。
  source_run_id: string; // 产生请求的原运行。
  fingerprint: string; // 审阅载荷指纹，决定时原样返回。
  name: string; // 文件工具、命令或宿主验收。
  arguments: Record<string, unknown>; // 原动作参数，只展示、不从前端重新提交执行。
  inputs: {
    server_label?: string; // 外部调用固定服务名称。
    tool?: string; // 外部原工具名。
    connection_fingerprint?: string; // 本次批准的连接及定义指纹。
    definition?: Record<string, unknown>; // 已冻结的参数及结果 Schema。
    target?: string;
    cwd?: string;
    executable?: string;
    file?: { exists: boolean; text?: string | null };
  }; // 宿主解析的目标、实际程序与覆盖前固定文本。
  workspace: string; // 实际工作区。
  created_at: number; // UTC时间戳，秒。
  expires_at: number; // 到期UTC时间戳，秒。
  status: string; // 待批准、执行中或真实终态。
  decision?: 'approve' | 'reject' | 'cancel' | null; // 当前明确决定；到期但未决定的请求仍可取消。
  execution_run_id: string | null; // 尚未认领时为空。
}

/** 本段Run的固定权限与审批链此前累计预算。 */
export interface PermissionState {
  effective: Record<string, 'allow' | 'deny' | 'ask'>; // 后端计算的当前有效判定，包含规划只读约束。
  mode: PermissionMode; // 当轮实际选择。
  policy_fingerprint: string; // 宿主与会话约束指纹。
  pending: PermissionAction | null; // 尚未执行的当前审批。
  spent_model_turns: number; // 进入本段前已用模型轮次。
  spent_tool_calls: number; // 进入本段前已接纳工具次数。
  spent_seconds: number; // 进入本段前已用活动秒数。
  spent_usage: Record<string, number>; // 此前各段的已知Token，不推算缺失部分。
  spent_usage_complete: boolean; // 此前各段用量是否完整。
}

/** 明确的人类单次决定，不允许修改动作参数或扩大目录。 */
export interface ActionDecision {
  action_id: string; // 当前待处理动作。
  fingerprint: string; // 用户看到的固定版本。
  action: 'approve' | 'reject' | 'cancel'; // 三种明确操作。
}

/** 模型维护的步骤进度；正文属于对应计划版本，不能借更新进度扩大授权。 */
export interface PlanStep {
  id: string; // 宿主生成的稳定步骤编号，用于关联工作项。
  text: string; // 已提交的工作步骤。
  status: 'pending' | 'in_progress' | 'completed' | 'blocked'; // 关联任务的只读投影，与独立验收分别记录。
}

/** 与后端一致的固定计划版本，批准只绑定这一版及实际工作区。 */
export interface PlanRevision {
  version: number; // 从1递增。
  title: string; // 功能名称。
  summary: string; // 目标、架构和理由。
  scope: string[]; // 影响范围。
  steps: PlanStep[]; // 正文固定的步骤与当前进度。
  verification: string[]; // 前后端与结果验收方式。
  workspace: string; // 实际执行目录。
  workspace_identity: [number, number]; // 宿主核对的目录对象身份，页面不修改。
  status: 'pending' | 'approved' | 'rejected' | 'superseded'; // 用户决定或新版替代。
}

/** 持久化的人机请求；问题回答与计划批准是不同操作。 */
export interface UserInteraction {
  id: string; // 必须原样回应的请求UUID。
  kind: 'question' | 'plan_approval'; // 控制展示问题还是批准操作。
  question: string; // 自包含问题。
  options: string[]; // 可选建议答案，允许自由输入。
  plan_version: number | null; // 普通问题为空。
}

/** 仅由用户操作发出的决定；模型没有对应的批准工具。 */
export interface HumanDecision {
  interaction_id: string; // 当前请求编号。
  action: 'answer' | 'approve' | 'revise' | 'reject' | 'cancel'; // 回答、方案决定或取消问题等待。
  plan_version: number | null; // 当前方案版本，问题为空。
}

/** 某一Run输入或结束时的固定规划事实，历史状态不会被新轮覆盖。 */
export interface PlanningState {
  phase: 'execution' | 'planning'; // 自动简单执行或受后端约束的规划。
  reason: string | null; // 进入规划的原因。
  plans: PlanRevision[]; // 全部有界版本。
  pending: UserInteraction | null; // 待处理请求，刷新不会消失。
  decisions: (HumanDecision & { text: string })[]; // 已处理决定和用户原文。
}

/** 单次任务预算；时间以秒计，字节和字符预算分别命名，禁止混用。 */
export interface RunLimits {
  max_model_turns: number; // 允许的逻辑模型请求轮数。
  max_tool_calls: number; // 整次任务接纳的工具调用上限。
  model_max_output_tokens: number; // 单轮模型输出 token 上限。
  max_http_attempts_per_turn: number; // 一轮包含重试的最大 HTTP 尝试数。
  model_turn_timeout_seconds: number; // 单轮模型及重试的总超时。
  command_timeout_seconds: number; // 单个工具命令超时。
  search_timeout_seconds?: number; // 单次目录搜索限时，包含等候子进程槽位。
  verifier_timeout_seconds: number; // 验收器默认超时。
  run_timeout_seconds: number; // 覆盖执行与验收的总运行超时。
  cleanup_grace_seconds: number; // 停止子进程时的清理宽限。
  tool_output_preview_chars: number; // 输出预览字符上限。
  max_process_capture_bytes: number; // 标准输出和错误输出合计字节上限。
  max_file_write_bytes: number; // 单次文件写入字节上限。
}

/** 上下文输入策略；全部大小以 UTF-8 字节计，不等于模型 token 数。 */
export interface ContextPolicy {
  load_project_instructions: boolean; // true 时加载实际工作区根目录的 AGENTS.md。
  max_input_bytes: number; // 消息和工具定义序列化后的整体输入字节上限。
  max_project_instruction_bytes: number; // 项目指令文件原始 UTF-8 字节上限，超限不截断。
  compression: 'off' | 'window' | 'masking' | 'hybrid' | 'scoped'; // scoped 额外使用同一 Agent 的子任务边界和内容去重。
  root_handoff?: boolean; // 根 Run 末轮收尾试点，缺省沿用常规执行。
  root_handoff_after_input_rejection?: boolean; // 试验策略允许普通输入被拒后尝试紧凑收尾。
  budget_projection?: boolean; // hybrid 的整体字节预算投影是否启用。
  trigger_ratio: number; // 触发使用率，0至1。
  target_ratio: number; // 目标使用率，必须小于触发比例。
  inline_tool_bytes: number; // 成功工具正文外置阈值，UTF-8字节。
  keep_recent_groups: number; // 原文保留的近期完整批次数。
  max_summary_calls: number; // 摘要调用上限，同时占总模型轮次。
  max_summary_bytes: number; // 摘要最大UTF-8字节数。
  model_context_tokens: number | null; // 宿主声明窗口；null关闭token限制。
  token_safety_margin: number; // 除输出外额外预留的token。
}

/** 建立运行时固定的项目指令快照；不存在或读取失败时不伪造内容与大小。 */
export interface ProjectInstructionSnapshot {
  status: 'loaded' | 'missing' | 'disabled' | 'error'; // 实际加载结论，独立于整个运行是否成功。
  path: 'AGENTS.md'; // 相对于本次实际工作区根目录的指令来源。
  content: string | null; // 完整且已验证 UTF-8 的指令文本；未加载时为 null。
  sha256: string | null; // 已加载内容的指纹，便于核对本次快照。
  size_bytes: number | null; // 已知文件字节数，未知时为 null，不显示为零。
  error_code: string | null; // 受控的指令读取错误码，无错误时为 null。
}

/** 发起模型请求前的输入检查；超限检查不会增加实际模型请求次数。 */
export interface ContextCheck {
  model_turn: number; // 本次检查拟发起的逻辑模型轮次，从 1 起。
  input_bytes: number; // 消息与工具定义的 UTF-8 JSON 字节总量。
  max_input_bytes: number; // 本次任务固定的整体输入字节上限。
  message_count: number; // 被计入本轮输入的消息数量。
  allowed: boolean; // 是否允许发起该次模型请求。
  raw_input_bytes?: number | null; // 压缩前大小，旧记录未知。
  estimated_input_tokens?: number | null; // 本地估算，不等于精确供应商计数。
  max_input_tokens?: number | null; // 扣除输出和安全余量后的输入预算。
  purpose?: 'execution' | 'summary'; // 实际检查用途。
  phase?: 'execution' | 'handoff' | null; // 同一轮中区分普通执行与紧凑收尾，摘要检查可缺省。
}

/** 模型整理的历史工作状态；宿主测试和审阅另行展示。 */
export interface WorkSummary {
  goal: string; // 历史目标。
  decisions: string[]; // 已有决策。
  changes: string[]; // 已有修改。
  evidence: string[]; // 当时观察的证据。
  open_issues: string[]; // 未解决问题。
  next_steps: string[]; // 待办事项。
}

/** 原始消息半开区间上的持久输入变换。 */
export interface ContextAction {
  kind: 'offload' | 'mask' | 'summary' | 'summary_failed' | 'scope_fold' | 'deduplicate'; // 实际变换种类。
  model_turn: number; // 对应拟请求轮次。
  before_bytes: number; // 变换前整体字节。
  after_bytes: number; // 变换后整体字节。
  source_start: number; // 原始起始索引。
  source_end: number; // 不包含的结束索引。
  source_sha256: string; // 原始证据摘要。
  reference: string; // Agent可回读的引用。
  summary: WorkSummary | null; // 仅成功摘要携带。
  reason: string | null; // 失败原因。
  scope_id?: string | null; // 折叠所属子任务编号。
  duplicate_of?: number | null; // 去重锚定的较早原始工具结果索引。
}

/** 同一 Agent 的嵌套工作范围，取自实际的开闭工具回执。 */
export interface WorkScope {
  scope_id: string; // 跨续聊稳定的范围编号。
  parent_id: string | null; // 顶层为空，子范围指向父任务。
  title: string; // 该范围所处理的问题。
  task_id: string | null; // 可选的任务清单项。
  result: string | null; // 空表示进行中，关闭后为 Agent 提交的结论。
  reference: string | null; // 已归档的原始过程，空表示没有发布引用。
}

/** 已成功取回的一页历史证据，不重复下发正文。 */
export interface ContextRead {
  seq: number; // 回读工具结果的事件序号。
  reference: string; // 当次实际读取的不可变历史引用。
  offset: number; // 已读取的原文字节起点。
  next_offset: number; // 本页末尾之后的第一个字节。
}

/** 宿主发现的技能选项；不可用项仍保留受控说明，页面不能修改来源。 */
export interface SkillOption {
  name: string; // 可提交的技能标识；不可用项仅用于说明。
  description: string; // 描述适用任务与工作方式。
  source: string; // 宿主登记文件来源，只读展示。
  available: boolean; // false 时不能新增选择。
  error_code?: string | null; // 发现或解析失败的稳定原因码。
  error_message?: string | null; // 宿主返回的安全中文说明。
  id?: string; // 管理入口的稳定标识，旧目录项可能未提供。
  revision?: string; // 当前可变管理版本，操作必须带回。
  enabled?: boolean; // 持久启停状态，与格式可用性分别展示。
  managed?: boolean; // 是否为应用保存的导入副本。
  manual_only?: boolean; // 技能自身仅允许手选。
}

/** 本轮建立时固定的完整技能文件，历史显示不读取当前目录。 */
export interface SkillSnapshot {
  name: string; // 本轮实际加载的技能标识。
  description: string; // 本轮文件中的用途描述。
  source: string; // 加载时的文件来源。
  content: string; // 完整 UTF-8 SKILL.md，包含 frontmatter。
  sha256: string; // 原文件字节的 SHA-256。
  size_bytes: number; // 原文件 UTF-8 字节数。
  activation?: 'manual' | 'automatic'; // 记录加载正文时的触发方式。
  version?: string | null; // 技能包版本，缺省时保留正文指纹。
  resources?: Record<string, string>; // 包内允许读取的资料相对路径及其版本。
}

/** 某轮真正读取的资料快照，可从历史核对原文和指纹。 */
export interface SkillResourceSnapshot {
  name: string; // 所属技能。
  path: string; // 包内相对路径。
  content: string; // 当时实际送入上下文的完整文本。
  sha256: string; // 实际原文字节的指纹。
  size_bytes: number; // 实际 UTF-8 字节数。
}

/** 所选技能加载失败时保留的受控错误；失败发生在模型与工具执行之前。 */
export interface SkillFailure {
  name?: string | null; // 已知的失败技能；无法确定时为空。
  code: string; // 宿主稳定错误码。
  message: string; // 面向用户的安全说明。
}

/** 后端从完整轨迹聚合的上下文快照，不依赖浏览器当前保留的事件窗口。 */
export interface ContextView {
  scopes: WorkScope[]; // 含本轮继承的子任务，按开启顺序。
  reads: ContextRead[]; // 本轮最近的成功回读，按事件顺序。
  memory?: MemorySnapshot | null; // 本轮固定记忆及真实回读；缺失时不从当前库猜测。
  instruction: ProjectInstructionSnapshot; // 本次实际加载的项目规则及错误。
  last_check: ContextCheck | null; // 最近一次预算检查，尚未检查时为 null。
  serialization: 'json_utf8_v1'; // 输入大小度量协议版本。
  actions?: ContextAction[]; // 最近50条变换，旧记录可缺省。
  action_count?: number; // 全部变换数，包含失败。
  offload_count?: number; // 整段输出外置次数，包括提取关键行的命令。
  deduplicate_count?: number; // 整段实际完成的重复输出折叠次数。
  read_count?: number; // 本段归档原文的成功回读页数，不受详情展示条数限制。
  prompt_cache_hit_tokens?: number | null; // 供应商实报的本段缓存命中输入；任一请求缺细分则留空。
  prompt_cache_miss_tokens?: number | null; // 同一批请求的未命中输入；未知与实报零值分开。
  summary_calls?: number; // 已开始摘要次数，包含失败/取消。
  skills?: SkillSnapshot[]; // 本轮固定的实际技能快照；旧记录缺省时不推断。
  skill_resources?: SkillResourceSnapshot[]; // 本轮实际读取的技能资料。
  skill_error?: SkillFailure | null; // 所选技能读取失败的原因，无错误时为空。
}

/** 用户在宿主登记的稳定模型服务商标识。 */
export type ModelProvider = `custom-${string}`;

/** 主会话或子角色冻结的供应商和请求模型。 */
export interface ModelSelection {
  provider: ModelProvider; // 固定供应商标识。
  requested_model: string; // 提交给该供应商的模型标识。
}

/** 可独立配置的角色，缺项继承父会话。 */
export type RoleModels = Partial<Record<'explore' | 'review', ModelSelection>>;

/** 可序列化运行设置；前端从不接收密钥值。 */
export interface RunConfig {
  provider: ModelProvider | null; // 首次使用时为空，已有任务保存实际选择。
  requested_model: string | null; // 当前默认或已冻结的模型 ID。
  custom_providers?: Record<string, CustomProviderSettings>; // 运行历史中的自定义连接定义，无密钥。
  mcp_tools?: import('./mcpTypes').McpToolSelection[]; // 本轮选中的外部工具及版本。
  hooks: { rules: import('./hookTypes').HookRule[]; project_enabled: boolean; max_calls: number; max_seconds: number; max_context_bytes: number }; // 宿主扩展策略，只读。
  permission_policy: PermissionPolicy; // 当前宿主权限上限，只读。
  permission_mode: PermissionMode; // 当前会话权限模式。
  memory: MemoryPolicy; // 独立控制本轮读取与候选，宿主预算只读。
  planning_policy: 'auto' | 'required'; // 宿主只读策略，required时自动入口也必须先批准，浏览器不能覆盖。
  auto_repair: boolean; // 公开项目测试失败时最多自动修复两次，默认关闭，不重置预算。
  role_models: RoleModels; // 宿主或新会话固定的角色覆盖。
  tools: string[]; // 本次任务允许使用的工具集合。
  system_prompt: string; // 服务端系统提示词，只读展示。
  skill_roots?: string[]; // 宿主登记技能集合目录，只读且不能通过页面覆盖。
  skills?: string[]; // 本次选择的技能名称；空列表明确表示不加载。
  skill_auto?: boolean; // 交互式主运行是否可按任务启用技能。
  limits: RunLimits; // 每个任务独立的预算快照。
  generation?: { thinking?: 'enabled' | 'disabled' | null; reasoning_effort?: 'low' | 'medium' | 'high' | null; top_p?: number | null }; // 已冻结采样参数，仅由宿主配置。
  context: ContextPolicy; // 项目指令加载与整体输入预算快照。
}

/** 已登记产物；path 相对于 location 对应目录，由后端再次检查安全边界。 */
export interface ArtifactRef {
  location: 'workspace' | 'run'; // 工作区文件或运行内输出。
  path: string; // 安全的相对路径。
  kind: 'file' | 'stdout' | 'stderr'; // 产物用途。
}

/** 两种收尾入口的真实触发条件，用于显示预算决策。 */
export type BudgetHandoffTrigger = 'last_model_turn' | 'input_rejected';

/** 公开自测的实际结论，候选变化后由宿主标为未运行。 */
export type PublicSelfTestStatus = 'passed' | 'failed' | 'error' | 'not_run' | 'timed_out' | 'skipped' | 'no_tests' | 'all_skipped' | 'cancelled';

/** 一次真实公开自测的回执，与之后的官方独立评分分开保存。 */
export interface PublicSelfTestResult {
  status: PublicSelfTestStatus; // 实际结果，初始化失败和未运行分别记录。
  self_test_id?: string; // 关联开始、结束与失效事件的编号。
  source?: 'model' | 'handoff' | 'preflight'; // 模型命令、宿主收尾或零模型预检。
  selector?: string; // 本次采用的已冻结公开测试节点。
  tests_run?: number | null; // 实际执行数，未知不展示为零。
  exit_code?: number | null; // 子进程退出码，未取得时为 null。
  elapsed_ms?: number | null; // 本次自测实际耗时，单位毫秒。
  candidate_sha256?: string | null; // 受测候选指纹，候选变化后旧证据不可作为通过依据。
  reason?: string | null; // 宿主保存的具体失败或未执行原因。
  artifact_refs?: ArtifactRef[]; // 由 Run 已登记、可下载的实际日志。
}

/** 独立验收详情；退出码不存在时为 null，预览可能截断。 */
export interface VerificationResult {
  code_before?: string | null; // 开始时Git规范源码版本；未能完整核对时为null。
  code_after?: string | null; // 结束时版本；变化后不能把退出0解释为结束代码已通过。
  status: Exclude<ValidationStatus, 'unverified'>; // 内容通过、内容不符或验收执行异常。
  reason: string; // 宿主稳定原因码。
  exit_code: number | null; // 实际子进程退出码。
  stdout: string; // 有界标准输出预览。
  stderr: string; // 有界错误输出预览。
  timed_out: boolean; // 验收或整次运行是否超时。
  cancelled: boolean; // 是否收到明确取消。
  output_limit_exceeded: boolean; // 原始输出是否超过保存上限。
  cleanup_status: CleanupStatus; // 验收子进程的清理结论。
  elapsed_ms: number; // 从启动到清理完成的毫秒数。
  truncated: boolean; // 输出是否截断。
  artifacts: ArtifactRef[]; // 验收原始输出引用。
}

/** 对应某次代码版本的实际检查，0为首次，1/2为相应修复后的结果。 */
export interface VerificationAttempt {
  repair_attempt: number; // 检查时已经开始的修复次数，不是模型请求次数。
  result: VerificationResult; // 当次真实进程结果与独立原始输出引用。
}

/** 当前或最终执行结果；执行、验收和清理状态必须分别解释。 */
export interface RunResult {
  issue_prior_commands?: RepairReport['commands']; // 同一工单本次审批接续前的已执行命令。
  issue_build_attempts?: (VerificationAttempt & { run_id: string })[]; // 自动发现的独立构建历史，不能充当项目测试。
  issue_prior_attempts?: (VerificationAttempt & { run_id: string })[]; // 审批前的测试记录，不是本轮通过凭证。
  issue_baseline?: VerificationResult | null; // 普通修复首次改动前的实际进程回执。
  issue_baseline_run_id?: string | null; // 发生权限续轮时标明基线来源。
  issue_coverage_requested?: boolean; // 宿主是否已要求模型追加针对本工单的测试。
  hooks: import('./hookTypes').HookSnapshot; // 当轮固定生命周期扩展证据。
  team?: TeamState | null; // 当轮固定团队事实，历史不回查新轮。
  permissions: PermissionState; // 本轮权限和动作等待的固定事实。
  subagents?: SubagentRecord[]; // 本轮只读委派；次数及用量已经包含在本轮总数。
  subagent_report?: SubagentReport | null; // 仅子运行有固定交接报告，根运行为空。
  tasks?: TaskSnapshot; // 当轮固定任务快照；活动列表通过任务接口刷新。
  planning: PlanningState; // 规划、批准与等待的固定事实，不按最终回答猜测权限。
  schema_version: 1; // 当前记录格式版本。
  run_id: string; // 本次运行 UUID。
  execution_status: ExecutionStatus; // 模型工具循环的执行状态。
  validation_status: ValidationStatus; // 独立验收的结论。
  verification: VerificationResult | null; // 未运行验收或旧记录时为 null。
  verification_attempts: VerificationAttempt[]; // 全部实际检查，后续通过不覆盖此前失败。
  repair_attempts: number; // 已启动的自动修复次数，0至2，与用户轮次分别记录。
  cleanup_status: CleanupStatus; // 所有已执行进程合并后的最坏清理状态。
  stop_reason: string | null; // 宿主结束原因码。
  model_turns: number; // 已发起的逻辑模型轮次。
  http_attempts: number; // 实际 HTTP 尝试次数，含重试。
  connect_retries: number; // 请求发送前的额外建连，独立于生成轮次与 HTTP 尝试。
  tool_calls: number; // 已接纳的工具调用次数。
  final_answer: string | null; // 最终模型原文，界面按受限Markdown展示。
  response_model?: string | null; // 供应商最近一次执行响应的实际模型。
  artifacts: ArtifactRef[]; // 已登记的所有产物。
  artifact_status: 'pending' | 'complete' | 'incomplete'; // 文件收集状态，独立于执行和测试。
  artifact_warnings: string[]; // 采集受限或证据未完整保存的后端说明。
  usage: { prompt_tokens: number; completion_tokens: number; total_tokens: number }; // 已知 token 数。
  usage_complete: boolean; // false 时 token 数仅为已知部分。
  active_duration_seconds?: number; // 本次主动执行秒数；旧记录缺省不推断。
}

/** 子研究的分类发现；必要修复仍须符合父任务范围，可选建议不授予扩大范围的权限。 */
export interface SubagentFinding {
  category: 'required' | 'optional' | 'observation'; // 范围内必要修复、可选建议或观察。
  title: string; // 简短结论。
  detail: string; // 影响及依据，不包含整个工具输出。
  evidence_call_ids: string[]; // 宿主核验为当前子运行的真实成功读取编号。
}

/** 宿主固定的结构化交接报告，部分完成与子执行结束分别表达。 */
export interface SubagentReport {
  summary: string; // 研究结论，不代表父任务交付或验收。
  findings: SubagentFinding[]; // 各类发现分开显示。
  limitations: string[]; // 已知检查范围与不确定性。
  pending: string[]; // 仍需研究或处理的事项。
  evidence: {
    run_id?: string | null; // 宿主核验的证据执行段，可能来自同成员此前审批段。
    tool_call_id: string;
    tool: string;
    path: string | null;
    sha256: string | null;
    truncated: boolean;
  }[]; // 来自实际工具回执。
  partial: boolean; // true时不能把研究当作完整结论。
  reason: string | null; // 宿主部分完成原因，完整时为空。
}

/** 父运行内的只读委派快照，不是独立排队会话或任务完成结论。 */
export interface SubagentRecord {
  team_id?: string | null; // 持久团队归属，普通委派为空。
  team_member_id?: string | null; // 跨执行段稳定成员身份。
  run_id: string; // 只在父运行下读取的子编号。
  title: string; // 委派标题。
  objective: string; // 主Agent指定的研究范围。
  role: 'explore' | 'review' | 'develop'; // 探索、审阅或隔离开发。
  model: ModelSelection; // 委派接纳时冻结的模型配置。
  provider_name?: string | null; // 自定义服务商在委派当时的名称。
  response_model?: string | null; // 子运行收到的实际响应模型。
  task_id: string | null; // 可选关联工作项，不自动改变其状态。
  status:
    | 'running'
    | 'waiting_input'
    | 'completed'
    | 'failed'
    | 'cancelled'
    | 'timed_out'
    | 'limit_exceeded'
    | 'interrupted'; // 宿主执行状态。
  cleanup_status: CleanupStatus; // 子进程最坏清理状态；父结果已聚合。
  log_parent_id: string | null; // 子日志实际父归属，跨审批保留旧记录。
  workspace: string | null; // 开发子项独立工作区；只读为空。
  write_scope: string[]; // 文件写入范围，不等于命令沙箱。
  changed_paths: string[]; // 相对委派基线的固定变更。
  scope_violations: string[]; // 非空时阻止成果采纳。
  pending_action: PermissionAction | null; // 原动作由父会话统一审批。
  snapshot_status: 'pending' | 'ready' | 'error'; // 开发成果完整性，独立于报告及测试。
  stop_reason: string | null; // 结束原因，活动时为空。
  report: SubagentReport | null; // 统一交接报告，活动时可为空，失败保留部分证据。
  skill_names: string[]; // 明确选择的父级技能快照，不自动继承全部技能。
  parent_reserve: { model_turns?: number; tool_calls?: number; seconds?: number }; // 分配时父级保留值，不增加总额度。
  model_turns: number; // 已计入父总数的子模型次数。
  tool_calls: number; // 已计入父总数的子工具次数。
  http_attempts: number; // 子HTTP尝试次数。
  usage: { prompt_tokens?: number; completion_tokens?: number; total_tokens?: number }; // 已知token数。
  usage_complete: boolean; // 是否完整；失败轮不推算完整费用。
  elapsed_seconds: number; // 单调耗时，秒。
  event_count: number; // 已提交子事件数。
  max_model_turns: number; // 本次分配的轮数上限。
  max_tool_calls: number; // 本次分配的工具次数上限。
  timeout_seconds: number; // 本次分配的总时限，秒。
}

/** 单个子执行的有界报告及事件页；读取不会恢复执行。 */
export interface SubagentDetail {
  subagent: SubagentRecord; // 父日志中的最新快照。
  artifacts: ArtifactRef[]; // 子运行固定文件与命令原始输出。
  artifact_status: 'pending' | 'complete' | 'incomplete'; // 固定文件采集状态。
  artifact_warnings: string[]; // 有界的采集限制，不替代执行和检查结论。
  project?: ProjectReview | null; // 开发子成果的固定变更清单。
  report_page: {
    content: string;
    offset: number;
    next_offset: number | null;
    eof: boolean;
    total_bytes: number;
  }; // UTF-8字节分页。
  events: EventsResponse; // 当前子事件页，序号只属于该子运行。
  context: ContextView | null; // 子运行实际使用的约定、技能和记忆快照。
  warnings: string[]; // 记录损坏等读取提示。
}

/** 单个持久工作项；状态与实际项目检查结果分别展示。 */
export interface AgentTask {
  owner?: string | null; // 执行负责人；subagent前缀表示由开发子项持有。
  delegation_run_id?: string; // 最近开发成果来源，完成前须经采纳。
  integration_status?: string; // 宿主投影的最新采纳状态，独立于工作项完成。
  integration_id?: string | null; // 对应固定采纳记录；尚未准备时为空。
  id: string; // 跨运行稳定编号。
  display_id: number; // 清单内短编号。
  subject: string; // 标题。
  description: string; // 工作范围。
  acceptance: string[]; // 完成条件。
  parent_task_id: string | null; // 父任务，null 为顶层。
  depends_on: string[]; // 前置任务编号。
  status: 'pending' | 'in_progress' | 'completed' | 'cancelled'; // 工作进度。
  revision: number; // 修改时必须提交的当前版本。
  blocked_reason: string | null; // 宿主计算的阻塞原因。
  is_group: boolean; // 父任务由子项汇总。
  source: { plan_version: number; step_id: string } | null; // 批准方案来源。
  completion_summary: string | null; // 完成说明，保留旧证据。
  evidence_refs: { run_id?: string; tool_call_id?: string; kind?: string }[]; // 工具或人工确认。
  run_ids: string[]; // 实际推进过该项的运行。
}

/** 一次读取对应的任务清单版本。 */
export interface TaskSnapshot {
  revision: number; // 清单总体版本。
  items: AgentTask[]; // 当前或历史固定工作项。
}

/** 中断作业的宿主核对结果，ready 才能接纳用户发起的接续。 */
export interface JobRecovery {
  state: 'ready' | 'blocked' | 'queued' | 'accepted'; // 资源仍由原作业保留，直至后继认领。
  revision?: string; // 接续请求绑定的证据版本，待核对时为空。
  reason: string; // 页面显示的恢复点或待核对原因。
  recovered_writes?: number; // 已核对生效且原回执缺失的文件写入数。
  remaining_model_turns?: number; // 继承原预算后的剩余逻辑模型轮次。
  remaining_tool_calls?: number; // 继承原预算后的剩余工具调用次数。
  remaining_seconds?: number; // 剩余活动时限，单位为秒。
  usage_complete?: boolean; // false 表示中断前有未知的供应商用量。
  next_job_id?: string; // 用户接纳后用于定位后继作业。
  next_run_id?: string; // 后继作业预分配的运行编号，准备期间可能尚未创建。
}

/** 已接纳的后台运行请求；run_id 建立前也能定位作业。 */
export interface JobView {
  worker_id?: string | null; // 接纳此作业的执行节点，普通本机作业不填。
  sandbox_image?: string | null; // 节点命令的固定 Linux 镜像内容 ID。
  docker_image?: string | null; // 工单验收批次使用的本地 Linux 镜像 ID，null 表示本机。
  guidance?: {
    epoch: number; // 入队时冻结的项目代次。
    digest: string; // 已获批准的触发条件与执行步骤摘要。
    evolution: string; // 手动启用该策略的进化任务。
  } | null;
  created_at?: string; // 宿主接纳时的 ISO 时间；缺失时界面省略时间。
  automation?: AutomationOrigin; // 宿主自动化来源，普通作业省略。
  kind?: 'integration' | 'memory_consolidation' | 'issue_validation' | 'forge' | 'evaluation'; // 验收、成果和记忆作业共用队列。
  lab_id?: string; // 评测作业关联的实验或进化编号。
  evolution_target?: 'repair' | 'review'; // 决定自进化作业的详情分区。
  evolution_id?: string; // 仅进化作业具备，控制入口归属该任务。
  issue_id?: string; // 作业所属的工单，在首轮入队时已经固定。非工单任务可为空。
  phase?: string; // 验收作业当前命令与副本阶段。
  memory_state?: string; // 整理作业的当前草案阶段。
  memory_usage?: MemoryUsage; // 整理模型返回的已知 token 计数。
  memory_usage_complete?: boolean; // 失败或断流时可能只有部分用量。
  integration_id?: string; // 原集成记录，关联来源会话而不伪造新Run。
  result_integration_id?: string; // 撤销准备产生的反向候选编号。
  recovery_kind?: 'files' | 'process'; // 失联写回须逐文件核对；检查/准备只解除进程阻塞，不重放。
  recovery?: JobRecovery; // 手动隔离运行中断后的核对结果。
  recovery_from?: string; // 该作业是中断作业的后继时，指向其作业编号。
  approval_status?: string; // 等待作业所关联动作的当前状态，不改写旧Run的等待快照。
  wait_reason?: string | null; // 等待时区分动作审批、计划审批与问题回答。
  conversation_title?: string; // 已建立会话的人工有效标题；首轮排队尚无会话时省略。
  assigned_project?: { id: string; label: string; path: string; available: boolean } | null; // 会话当前整理归属，执行来源仍看project_id。
  id: string; // 同时是客户端幂等请求编号。
  run_id: string; // 宿主预分配的运行编号，queued/preparing 时尚未建立。
  session_id: string | null; // 首轮开始前为空。
  title: string; // 原始输入的精简标题。
  project_id: string; // 固定执行来源；删除后为空字符串，不再公开来源。
  project_label: string; // 接纳时的执行项目名，删除后显示已删除。
  status:
    | 'queued'
    | 'preparing'
    | 'running'
    | 'waiting_input'
    | 'completed'
    | 'failed'
    | 'cancelled'
    | 'interrupted'
    | 'needs_review'; // 真实队列状态。
  error: string | null; // 可处理的阻塞或异常原因。
  blocked_reason?: string | null; // 排队等待的资源或容量原因。
  blocked_by?: string | null; // 占用相关资源的作业，未知结果需先核对。
  validation_status: ValidationStatus; // 独立检查结论。
  execution_status: string | null; // null 表示尚未建立 Runner，不能打开不存在的运行。
}

/** 同仓库内由宿主登记并核验的采纳目标，不接受网页任意目录。 */
export interface IntegrationTarget {
  id: string; // 项目登记标识。
  label: string; // 项目显示名。
  path: string; // 真实代码根目录。
  repository: string; // 共享Git仓库目录。
  branch: string | null; // null表示分离HEAD，不隐式切分支。
  head: string; // 查询时实际提交。
}

/** 一次固定成果集成；写回事实和三类检查分别保存。 */
export interface IntegrationView {
  source_run_ids?: string[]; // 同一候选包含的固定开发子成果，缺省为单来源。
  parent_run_id?: string; // 该子成果集成所属父视图，顶层来源为空。
  candidate_fingerprint?: string | null; // 当前候选内容版本，旧检查不适用于新候选。
  last_job?: {
    id: string; // 最近实际后台作业编号。
    status: JobView['status']; // 排队、执行及需要人工核对的真实阶段。
    operation: string; // prepare/apply/check等固定集成动作。
    error: string | null; // 后端受控失败原因，null表示未报告错误。
    recovery_kind?: 'files' | 'process' | null; // 中断时区分文件回执与进程停止确认。
  } | null; // 当前记录最近作业，接纳不代表执行成功。
  source_test?: {
    status: string;
    applicable: boolean;
    run_id: string;
    code_before?: string | null;
    code_after?: string | null;
  }; // 固定来源运行的测试，与候选和目标检查分开。
  id: string; // 固定记录编号。
  run_id: string; // 来源成果所属运行。
  session_id: string; // 来源会话，不随目标选择迁移。
  target_id: string; // 已登记目标。
  target_label?: string; // 准备成功后固定的目标名称。
  revision: number; // 人工操作的乐观版本。
  status:
    | 'preparing'
    | 'conflicts'
    | 'ready'
    | 'applying'
    | 'applied'
    | 'undone'
    | 'already_applied'
    | 'needs_review'
    | 'failed'
    | 'stale'
    | 'cancelled'
    | 'abandoned'; // 采纳事实，不代表测试通过。
  kind: 'apply' | 'undo'; // 正向采纳或反向候选。
  undo_of?: string; // 反向候选对应的原记录。
  error: string | null; // 宿主受控说明。
  fingerprint: string | null; // 确认时绑定的最终差异指纹。
  source_tree?: string; // 来源固定成果树，不是当前工作树HEAD。
  target?: Pick<IntegrationTarget, 'path' | 'repository' | 'head' | 'branch'> & {
    fingerprint: string;
  }; // 准备时实际目标快照。
  workspace?: string; // 独立集成检查目录，仅供定位。
  conflicts: string[]; // 尚待明确解决的路径。
  files: { path: string; status: 'added' | 'modified' | 'deleted'; binary: boolean }[]; // 相对目标的完整最终变化。
  test_config: {
    argv: string[];
    timeout_seconds: number;
    python_executable: string | null;
    python_paths: string[] | null;
  } | null; // 原参数可审阅，页面不能改命令。
  checks: {
    evidence_id?: string; // 真实检查的输出目录编号；未配置测试时不生成。
    scope: 'candidate' | 'target'; // 集成候选和采纳后的实际目标分别记录。
    code_fingerprint: string; // 检查开始的代码版本。
    after_fingerprint?: string; // 检查结束版本；变化则不适用。
    applicable: boolean; // 退出0且代码稳定才可证明该版本通过。
    result: {
      status: 'passed' | 'failed' | 'error' | 'unverified';
      reason: string;
      stdout: string;
      stderr: string;
      artifacts?: ArtifactRef[]; // 本次检查登记的标准输出/错误输出，不使用来源Run路径。
      truncated?: boolean; // 预览截断时可下载固定原始输出。
    }; // 原始执行事实。
    created_at: string; // 实际检查时间。
    argv?: string[]; // 实际命令。
    cwd?: string; // 实际检查位置。
  }[];
  observations?: { path: string; state: 'before' | 'after' | 'external' }[]; // 对账只读观察，不能证明旧动作执行次数。
  applied_at: string | null; // 完整写回回执时间，未完整采纳为null。
  created_at: string; // 固定创建时间。
  updated_at: string; // 最新事实更新时间。
}

/** 当轮 Python 执行快照；源码目录和解释器从持久记录读取。 */
export interface PythonExecution {
  workspace: string; // 当轮实际工作区，作为源码目录边界。
  executable: string | null; // 当轮项目配置或 PATH 解析的解释器；null 表示未找到 Python。
  python_paths: string[]; // 当轮固定的源码导入目录，工作区根目录优先。
}

/** 用户确认的单条验收条件；修订已有条件时保留编号。 */
export interface IssueCriterion {
  id: string; // 工单内的稳定编号，排序和修订均不重新生成。
  text: string; // 用户可以观察的预期行为。
  checks: string[]; // 项目登记的多个检查名，全部通过才算修复，空列表表示待补检查。
}

/** 首轮和普通续轮共用的工单正文，原始描述由首轮 prompt 保存。 */
export interface IssueDraft {
  repair_limit?: number; // 公开回归、差分验收与 CI 共用的返修次数上限，未指定时为 2。
  delivery?: IssueDelivery; // 人工设定的交付范围；省略表示不限定路径且可提交测试。
  verification_mode: 'standard' | 'strict'; // 普通修复由宿主选择测试，严格验收使用固定检查。
  actual: string; // 报告中的实际表现。
  expected: string; // 期望恢复的行为。
  steps: string; // 复现步骤，未知时可为空。
  affected_version?: string; // 报告提及的版本，最多 200 字，不影响工作树的提交基线。
  constraints?: string; // 修复时需要遵守的已知约束，未提供时留空，最多 2000 字。
  criteria: IssueCriterion[]; // 最多十二项独立验收条件。
}

/** 只约束最终补丁，临时自测可在独立目录运行。 */
export interface IssueDelivery {
  paths: string[]; // 仓库相对路径，目录以斜杠结尾，空数组表示不限定。
  tests: boolean; // 关闭时常规测试文件不能进入候选。
}

/** 只读理解请求，工单页默认使用当前主模型，新任务页可指定模型与端点版本。 */
export interface IssueIntake {
  project_id: string; // 已登记的 Git 仓库编号。
  description: string; // 原文及用户明确选择的补充材料。
  verification_mode: IssueDraft['verification_mode']; // 模型不可修改该选择。
  model?: ModelSelection; // 只含连接编号和模型名。
  model_version?: string; // 提交时核对连接是否变更。
}

/** 固定在隔离工作树上的公开验证计划。 */
export interface IssueWorkflow {
  source: 'registered' | 'discovered' | 'none'; // 项目配置、自动发现或无入口。
  command: string[]; // 公开测试参数。
  tests: string[]; // 仓库内已有的测试文件样例。
  build: string[]; // 宿主自动选择的独立构建命令。
  unavailable: string[]; // 缺少受控启动器的入口，需人工核对。
  repeat_limit: number; // 停止自动返修所需的连续相同失败次数。
}

/** 报告中经宿主脱敏、截断的单次进程执行结果。 */
export interface RepairExecution {
  status: VerificationResult['status']; // 未执行时整条回执为 null。
  reason: string; // 环境受阻、空套件等原因与断言失败区分。
  exit_code: number | null; // 无退出码时不推断成功。
  elapsed_ms: number; // 进程实际耗时，单位毫秒。
  output: string; // 脱敏的输出尾部。
  truncated: boolean; // 是否仅包含部分输出。
}

/** 对单个候选和审阅版本派生的修复报告，模型判断与执行证据分开呈现。 */
export interface RepairReport {
  run_id: string; // 候选运行编号。
  version: number; // 审阅版本，变化后须重新核对。
  mode: IssueDraft['verification_mode']; // 当前修复策略。
  analysis: { cause: string; change: string; risk: string }; // 从模型回答中摘取的描述。
  files: ProjectReview['files']; // 相对原始提交的文件变化。
  test_files: string[]; // 新增或改动的测试路径。
  source: IssueWorkflow['source']; // 实际项目回归入口的来源。
  command: string; // 可公开展示的参数，未配置时为空。
  build_command: string; // 独立构建命令，未发现时为空。
  build_attempts: { attempt: number; result: RepairExecution; run_id: string }[]; // 各次构建回执与来源。
  baseline: RepairExecution | null; // 普通工单修复前的项目测试。
  baseline_run: string | null; // 权限续轮时标注原始运行。
  attempts: { attempt: number; result: RepairExecution; run_id: string }[]; // 首次和返修后的实测结果及所属运行。
  regression: RepairExecution | null; // 最终回归，未执行时为空。
  commands: { command: string; exit_code: number | null; ok: boolean; run_id: string }[]; // 受控命令的终态回执与来源。
  repair_attempts: number; // 当前运行段实际消耗的自动返修次数。
  stop_reason: string | null; // 结束原因。
  unverified: string[]; // 未取得逐项对照的预期行为。
  gaps: string[]; // 证据缺口和需要人工处理的事项。
  outside?: string[]; // 违反范围的完整文件列表，含重命名源路径。
  requires_ack: boolean; // 未选到独立检查的普通工单需要显式确认。
  can_approve: boolean; // 后端按当前候选和权限预检。
  blocked: string; // 无法批准的具体原因。
  accepted: boolean; // 此版本是否有人明确确认风险。
}

/** 随当次运行冻结的工单与检查定义。 */
export interface RunIssue extends IssueDraft {
  matched?: Record<string, string>; // 普通模式按验收条件编号唯一匹配的检查名。
  id: string; // 跨轮稳定工单编号。
  revision: number; // 用户修订后的工单版本。
  description: string; // 创建工单时的原始描述。
  commands: Record<string, string[]>; // 按检查名固定的已解析参数，审批时完整展示。
  timeout_seconds: number; // 每次检查允许执行的秒数。
}

/** 宿主在相同入口取得的两份验收证据。 */
export interface IssueCheck {
  criterion_id: string; // 绑定当前工单条件。
  check: string | null; // 与条件编号共同定位检查结果，未绑定条件的占位结果为空。
  argv: string[]; // 实际生效的参数列表。
  status: 'passed' | 'failed' | 'not_reproduced' | 'blocked' | 'unverified'; // 综合判定。
  reason: string; // 验收判定的稳定原因码。
  baseline: VerificationResult | null; // 原始提交实测，未执行时为空。
  candidate: VerificationResult | null; // 候选快照实测，未执行时为空。
}

/** 写入审阅决定时同时附上页面见到的版本，避免批准过期证据。 */
export interface IssueDecision {
  accept_unverified?: boolean; // 只在普通模式人工确认风险并批准时发送。
  version: number; // 读取证据时的记录版本。
  category?: '验收遗漏' | '交付越界' | '回归问题' | '实现质量' | '需求变更'; // 退回可选，需求变化不作为修复失败证据。
  decision: 'approve' | 'return' | 'defer'; // 批准、退回、暂缓。
  note: string; // 退回理由必填，其他决定可省略文字。
}

/** 单次候选的完整审阅记录，不能跨运行复用。 */
export interface IssueReview {
  accept_unverified?: boolean; // 仅表示本版补丁的人工确认，不能作为测试通过证据。
  docker_image?: string | null; // 本批原版与候选共用的容器环境，未执行时可缺省。
  phase?: string; // 当前验证阶段。
  job_status?: string; // 持久作业状态，与条件通过情况分离。
  steps?: {name:string;side:'baseline'|'candidate';at:string;result:VerificationResult|null}[]; // 每项开始和完成回执。
  repair?: {eligible:boolean;remaining:number;reason:string;failures:{id:string;kind:string;detail:string;fingerprint:string}[]}; // 宿主分类和剩余返修预算。
  checking: boolean; // 宿主正在执行本轮检查，重新进入页面后继续轮询。
  error: string | null; // 最近检查中断或报告存储异常时的可操作说明。
  check_request_id?: string; // 最近一次明确确认的批次，未检查时省略。
  version: number; // 检查或决定变更后递增。
  checks: IssueCheck[]; // 尚未触发检查时为空。
  category?: IssueDecision['category'] | null; // 当前决定的人工分类，独立于实际检查结果。
  decision: IssueDecision['decision'] | null; // 没有决定时为空。
  note: string; // 已记录的说明或返修要求。
  patch_sha256: string | null; // 本次被检查的补丁摘要。
}

/** API 统一任务视图；运行快照不随当前项目配置改变。 */
export interface RunView {
  issue_workflow?: IssueWorkflow | null; // 严格工单和其他任务留空。
  issue?: RunIssue | null; // Git 工单任务的固定修订，普通任务为空。
  composition: import('./composition').CompositionSnapshot; // 固定在本次运行的插件来源和版本。
  tool_sources?: Record<string, string> | null; // 启动时实际提供给本轮的工具及其实现。
  automation?: AutomationOrigin | null; // 首轮及人工接续的规则/触发来源，普通运行为空。
  run_id: string; // 可用于详情路由及订阅的 UUID。
  prompt: string; // 原始任务描述。
  workspace: string; // 工具、命令和验收实际使用的绝对目录。
  python_execution: PythonExecution | null; // 保存的解释器与源码目录；null 时不猜测历史执行环境。
  verification_kind: 'independent' | 'project_tests' | null; // 固定检查用途，公开项目测试才允许自动修复反馈。
  execution_mode?: 'local' | 'isolated' | null; // CLI没有网页来源时可为空；网页会话明确固定此值。
  source_path?: string | null; // 用户最初选择的目录。
  source_kind?: 'project' | 'workspace' | null; // 项目测试与普通验收文案的来源。
  local_changes?: LocalChangeView | null; // 原目录的本轮前后差异，隔离任务为空。
  created_at: string; // 带时区的创建时间。
  result: RunResult; // 持久化结果或安全构造的当前快照。
  phase: string; // 当前执行阶段。
  lifecycle?: import('./lifecycle').LifecycleStageTrace[]; // 每个阶段最近的已持久化诊断。
  event_count: number; // 已保存事件总数。
  last_seq: number; // 最近已保存事件序号。
  active: boolean; // 后台任务仍存活，验收期间也为 true。
  cancelling: boolean; // 已请求取消且正在等待清理。
  interrupted: boolean; // 服务重启等导致执行中断，不能伪称成功。
  warnings: string[]; // 宿主给出的受控提示。
  config: RunConfig; // 本次任务的配置快照。
  context: ContextView | null; // 聚合上下文证据；旧记录或尚未准备时为 null。
  project_workspace: ProjectWorkspace | null; // 当前会话工作树状态；旧轮无管理权限。
  project?: ProjectReview | null; // 项目任务的独立工作树与审阅证据；旧记录缺省。
  session_id?: string | null; // 线性会话根编号；旧接口可缺省。
  parent_run_id?: string | null; // 首轮为空，后续指向前轮。
  turn_index?: number; // 用户要求序号，不等于模型轮数。
  recovery_job_id?: string | null; // 中断时在队列查看核对与接续。
  recovery_source_id?: string | null; // 后继执行段引用的原中断运行。
}

/** 一条可按运行 ID 和连续序号去重的持久化事件。 */
export interface RunEvent {
  schema_version: 1; // 事件格式版本。
  run_id: string; // 所属任务 ID。
  seq: number; // 从 1 递增的序号。
  time_utc: string; // UTC 事件时间。
  elapsed_ms: number; // 单调时钟累计毫秒数。
  type: string; // 宿主事件类型。
  payload: Record<string, unknown>; // 不可信工具输出只按文本展示。
}

/** 宿主预设验收器；固定样例在名称与说明中标明适用范围。 */
export interface VerifierOption {
  id: string; // 可选验收器标识。
  label: string; // 面向用户的名称。
  description: string; // 适用范围与限制。
}

/** 会话级 Git 工作树生命周期；各轮代码证据单独保存。 */
export interface ProjectWorkspace {
  session_id: string; // 共享工作树所属会话，目录不再按轮新建。
  latest_run_id: string; // 唯一允许管理目录的最新轮。
  worktree: string; // 会话持续使用的实际目录。
  status: 'pending' | 'kept' | 'discarded'; // 最新代码的保留/丢弃状态。
}

/** 每轮独立固定的项目代码证据；旧轮只读。 */
export interface ProjectReview {
  session_id: string; // 工作树属于该会话；run_id 只标识本轮证据。
  run_id: string; // 对应任务 UUID。
  project_id: string; // 项目登记标识。
  project_label: string; // 运行时项目名称快照。
  repository: string; // 原始仓库目录。
  base_ref: string; // 用户选择的提交引用。
  base_commit: string; // 任务建立时解析的不可变提交哈希。
  source_dirty: boolean; // 建立任务时原目录是否含未提交改动。
  worktree: string; // 本任务独立工作树目录。
  status: 'pending' | 'kept' | 'discarded'; // 等待人工决定、保留或丢弃，独立于测试状态。
  snapshot_status: 'pending' | 'ready' | 'error'; // 补丁证据是否完成，未完成不能做审阅决定。
  files: { path: string; previous_path?: string | null; status: 'added' | 'modified' | 'deleted' | 'renamed'; binary: boolean }[]; // 相对基线的完整变更，重命名额外保留源路径。
  patch_available: boolean; // 是否可以下载运行记录内保存的完整补丁。
  warnings: string[]; // 快照或清理过程的受控说明。
}

/** 代码补丁的有界纯文本预览；完整文件通过附件单独下载。 */
export interface DiffResponse {
  content: string; // 未解析的安全文本，不作为 HTML 或 Markdown 执行。
  truncated: boolean; // true 时预览仅包含补丁前段。
  size_bytes: number; // 完整补丁 UTF-8 字节数。
}

/** 原生文件夹选择的临时草稿；确认创建前不写项目登记。 */
export interface ProjectSelection {
  selection_id: string; // 10分钟内可确认一次，重启后失效；页面不提交自由路径。
  label: string; // 新目录的默认名称或已绑定项目名称。
  path: string; // 由原生选择器核验的绝对目录，仅展示。
  existing_project_id: string | null; // 非空表示目录已绑定，确认时复用已有项目及名称。
}

/** 用户命名并绑定本机目录的项目；Git元数据仅在kind=project时存在。 */
export interface LocalProjectOption {
  python_executable?: string | null; // 用户明确设置的解释器；空值按 PATH，不执行程序。
  id: string; // 后续任务只提交这个稳定编号。
  label: string; // 用户可编辑的项目名称，独立于文件夹名称。
  path: string; // 真实本机路径，仅作展示。
  kind: 'project' | 'workspace'; // Git项目或普通目录。
  last_opened_at?: string | null; // 用户最后明确打开的时间，读取页面不更新。
  available?: boolean; // false表示路径或Git状态暂不可用。
  error?: string | null; // 不可用的具体原因。
  branch?: string | null; // Git分支。
  source_dirty?: boolean; // 原目录是否含未提交改动。
  head_commit?: string | null; // 当前Git提交。
  test_argv?: string[]; // 已固定的测试程序与参数；空数组表示未配置。
  test_command?: string; // 编辑用测试命令。
  issue_auto_repair?: boolean; // 每次手动验收最多接续一次行为返修。
  issue_repeat_limit?: number; // 连续相同故障的停止阈值。
  issue_commands?: Record<string, string>; // 用户登记的逐项检查名称与命令行。
  search_provider?: 'text' | 'python' | null; // 项目检索实现，空值跟随宿主。
  test_timeout_seconds?: number; // 项目测试的秒级期限。
}

/** 启动能力选项；密钥仅返回是否配置，不返回值。 */
/** 网关返回的节点公开能力，固定到本次连接，不向网页传递认证信息。 */
export interface WorkerNode {
  id: string; // 启动连接时指定并由上游核对的名称。
  role: 'operator' | 'viewer'; // 操作者可以投递，观察者只可查询。
  image: string; // 命令、回归和验收都会进入同一固定镜像的独立容器。
  projects: string[]; // 由节点维护者登记的完整项目编号。
  protocol: number; // 网关与节点公开数据格式版本。
}

export interface OptionsResponse {
  node?: WorkerNode; // 仅托管连接提供，缺省为普通本机运行。
  composition: import('./composition').CompositionSnapshot; // 当前宿主启动时生效的插件组合。
  tool_catalog: { id: string; label: string; plugin: string }[]; // 可被用户选择的基础工具目录。
  mcp_tools?: import('./mcpTypes').McpToolOption[]; // 当前宿主已审核启用的动态工具目录。
  desktop?: DesktopSettings; // 原生桌面宿主能力；独立浏览器服务不提供。
  recent_projects: LocalProjectOption[]; // 用户目录与宿主初始项目，按最近打开排序。
  folder_picker_available?: boolean; // 本机原生文件夹选择器是否受支持。
  config: RunConfig; // 服务端默认配置。
  model_providers: Record<ModelProvider, ModelProviderOption>; // 供应商默认模型和凭据配置状态。
  verifiers: VerifierOption[]; // 已登记验收程序。
  skills?: SkillOption[]; // 宿主技能目录元数据；正文只在所选运行中加载。
  active_run_ids: string[]; // 全部活动主运行，准备阶段由后台作业单独展示。
}

/** 供应商可公开的设置元数据，不含密钥与请求正文。 */
export interface ModelProviderOption extends CustomProviderSettings {
  api_key_env: string | null; // 独立 Web 和 CLI 的宿主变量名称，桌面或免密为空。
  key_configured: boolean; // 密钥格式符合本地要求，尚未代表远端认证成功。
  version: string; // 端点绑定版本，供编辑、探测与提交核对。
}

/** 用户可编辑的自定义端点定义，密钥单独保存。 */
export interface CustomProviderSettings {
  name: string; // 显示名称。
  base_url: string; // 兼容接口根地址。
  default_model: string; // 默认模型 ID。
  models: string[]; // 同连接登记的其他模型，默认模型单独保存。
  model_kinds?: Record<string, ModelKind>; // 已登记模型的用途，未标注的手工条目默认对话。
  auth: 'bearer' | 'none'; // 本机回环可免密。
  enabled: boolean; // 是否接受新任务和续跑。
}

/** 原生接口用途；服务商未标注的新模型需让用户分类后再加入对话选择器。 */
export type ModelKind = 'chat' | 'embedding' | 'rerank' | 'image' | 'tts' | 'decision' | 'unknown';

/** 从当前连接的远端目录发现的一条模型记录。 */
export interface DiscoveredModel {
  id: string; // 调用服务商时使用的完整标识。
  kind: ModelKind; // 已知用途或待分类，发现本身不修改已保存的目录。
}

/** 固定合成请求的探测结果，正文与供应商原始错误不会回传。 */
export interface ModelProbeResult {
  connection: 'passed' | 'failed' | 'not_tested'; // 请求是否到达接口。
  authentication: 'passed' | 'failed' | 'not_required' | 'not_tested'; // 凭据是否通过。
  stream: 'passed' | 'failed' | 'not_tested'; // 是否获得完整文字流。
  tools: 'passed' | 'failed' | 'not_tested'; // 是否返回匹配的模拟调用。
  error_code: string | null; // 统一错误码，成功时为空。
}
/** 桌面设置的公开部分；密钥只返回存在标记，会话令牌不进入前端状态。 */
export interface DesktopSettings {
  downloads_directory: string; // 已保存的绝对下载目录，默认优先使用 D 盘。
  data_directory: string; // 公开配置、日志与缓存根目录，只读展示。
  credential_source: 'electron_safe_storage'; // 密钥由 Electron 使用操作系统加密，页面不能回读正文。
}

/** 桌面跨启动保存的运行设置；不含技能选择、内部策略和任何凭据。 */
export interface DesktopRunSettings extends Pick<RunConfig, 'provider' | 'requested_model'> {
  role_models: RoleModels; // 后续会话的独立角色模型。
  tools: string[]; // 默认工具权限。
  limits: Pick<RunLimits, 'max_model_turns' | 'max_tool_calls' | 'run_timeout_seconds'>; // 三项总体预算。
}

/** 本浏览器下一次提交的配置；不修改服务器全局设置。 */
export interface ConfigOverrides {
  mcp_tools?: import('./mcpTypes').McpToolSelection[]; // 缺省继承；[] 关闭所有外部工具。
  permission_mode?: PermissionMode; // 仅覆盖下一轮会话模式，不接受宿主策略。
  memory?: Pick<MemoryPolicy, 'use' | 'capture'>; // 下一 Run 的两个选择，不允许修改内部记忆预算。
  auto_repair?: boolean; // 本轮明确开启/关闭自动修复；缺省继承宿主或前轮。
  provider?: ModelProvider; // 新会话和普通续轮可与模型一起指定，审批与恢复沿用原连接。
  requested_model?: string; // 缺省沿用宿主模型。
  role_models?: RoleModels; // 新会话角色覆盖，空映射代表全部继承。
  tools?: string[]; // 缺省沿用宿主工具。
  skills?: string[]; // 缺省继承宿主或前轮选择，[] 明确清空。
  skill_auto?: boolean; // 缺省继承，False 对应关闭本轮自动启用。
  limits?: Partial<RunLimits>; // 仅覆盖明确填写的预算字段。
  context?: Partial<ContextPolicy>; // 逐字段覆盖本次上下文策略，未设置字段沿用宿主默认。
}

/** 项目内的文件或闭区间行段；两个行号都为空表示引用整文件。 */
export interface ProjectFileRange {
  path: string; // 按项目根解释的斜杠分隔路径。
  start_line: number | null; // 从 1 开始的起始行。
  end_line: number | null; // 包含在范围内的结束行。
}

/** 已预览的选择；宿主接纳时使用 version 核对真实内容。 */
export interface ProjectFileReference extends ProjectFileRange {
  version: string; // 绑定文件、范围及执行来源的版本。
}

/** 预览和历史均显示宿主读取的正文。 */
export interface ProjectFileSnapshot extends ProjectFileReference {
  content: string; // 保存原始换行的 UTF-8 片段。
  commit: string | null; // 首轮 Git 隔离任务的提交，其他情况为空。
}

/** 新建按登记来源读取，续轮只传实际会话最新 Run。 */
export type ProjectFileTarget =
  | { workspace_id: string } // 普通目录。
  | { project_id: string; execution_mode: 'local' | 'isolated'; base_ref: string } // Git 原目录或固定基线。
  | { run_id: string }; // 已建立会话的当前工作区。

/** 文件选择器的一层受控目录。 */
export interface ProjectFileListing {
  entries: { path: string; kind: 'file' | 'directory' }[]; // 可访问的文件和子目录。
  next_offset: number | null; // 下一页起点，无后续时为空。
  scan_limited: boolean; // 目录超过宿主扫描上限时说明结果有限。
}

/** 一次预览返回可添加的版本或供缩小范围的片段。 */
export interface ProjectFilePreview {
  snapshot: ProjectFileSnapshot | null; // 超出单项大小限制时为空。
  line_count: number; // 原文件行数，空文件为零。
  excerpt: string; // 超限范围的开头，仅供预览。
}

/** 提交任务的受控 HTTP 请求体；不支持模型密钥或任意验收命令。 */
export type CreateRunRequest = {
  issue?: IssueDraft; // 仅允许在 Git 隔离模式提交，检查只能引用登记名称。
  mode?: 'auto' | 'plan'; // 自动允许Agent主动规划；plan明确要求先规划。
  prompt: string; // 非空任务文本。
  execution_mode?: 'local' | 'isolated'; // 默认所选目录；isolated 仅用于主动创建 Git 工作树。
  config: ConfigOverrides; // 仅影响本次任务的配置覆盖。
  model_versions?: Record<string, string>; // 页面看到的自定义端点版本，防止提交到变化后的地址。
  file_references?: ProjectFileReference[]; // 明确添加到本轮的项目资料，正文由宿主读取。
} & (
  | {
      workspace_id: string; // 普通任务的登记工作区 ID，与 project_id 互斥。
      verifier_id: string | null; // null 表示不做独立验收。
      project_id?: never; // 项目字段不能夹带进普通任务。
      base_ref?: never; // 普通任务没有 Git 提交基线。
    }
  | {
      project_id: string; // 代码任务的登记项目 ID，与 workspace_id 互斥。
      base_ref: string; // Git 提交基线，空白输入规范为 HEAD。
      workspace_id?: never; // 独立工作树由宿主创建，不能指定普通工作区。
      verifier_id?: never; // 项目只运行宿主登记的测试命令。
    }
);

/** 按序读取的事件分页结果。 */
export interface EventsResponse {
  items: RunEvent[]; // 按 seq 递增的事件页。
  has_more: boolean; // 是否还有更大的序号。
  last_seq: number; // 服务端已保存的最近序号。
}

/** 用户追加要求；请求编号在网络重试时保持，避免重复修改。 */
export interface FollowupRequest {
  issue?: IssueDraft; // 普通续轮修订；未提供时沿用父轮工单。
  resume?: boolean; // 仅安全暂停接续；沿用原预算，不与配置或批准决定混用。
  action_decision?: ActionDecision; // 与计划决定及配置覆盖互斥的动作审批。
  mode?: 'auto' | 'plan'; // auto不解除待批准状态；plan明确重新规划。
  decision?: HumanDecision; // 只有用户明确操作才携带计划批准。
  request_id: string; // 浏览器生成的 UUID。
  prompt: string; // 本次新增要求。
  config?: ConfigOverrides; // 默认沿用前轮，可用当前配置草稿覆盖。
  model_versions?: Record<string, string>; // 显式切换时冻结用户选择的端点版本，供宿主在接纳时核对。
  file_references?: ProjectFileReference[]; // 普通续轮的已核对项目文件或行段。
}

/** 交付索引由该轮固定证据生成，点击后才加载完整差异和输出。 */
export interface ConversationDelivery {
  changed_files: number | null; // 仅差异快照完整时计数，空值表示未知。
  artifacts: number; // 已登记的产物和输出数。
  has_verification: boolean; // 是否有可以定位的实际检查记录。
}

/** 连续对话的一轮；详细测试、事件与差异仍在独立运行详情。 */
export interface ConversationTurn {
  delivery: ConversationDelivery | null; // 执行中或记录不可读时为空。
  file_references?: ProjectFileReference[]; // 固定引用摘要；刚收到运行确认的本地投影等待会话刷新。
  stop_reason?: string | null; // 区分规划收尾、拒绝与开发结果；未建立终态时未知。
  run_id: string; // 本轮运行编号。
  parent_run_id: string | null; // 前轮编号。
  turn_index: number; // 从1开始的用户请求序号。
  prompt: string; // 用户要求。
  final_answer: string | null; // 尚无最终回答时为空。
  execution_status: ExecutionStatus | null; // 未建立可信运行记录时未知。
  validation_status: ValidationStatus | null; // 各轮独立验收结果。
  created_at: string | null; // 可信创建时间。
  interrupted?: boolean; // 本轮因服务中断缺少终态；旧接口可缺省。
  recovery_source_id?: string | null; // 宿主接续事件，不作为用户再次输入的消息。
}

/** 会话读取结果；可继续为初步条件，提交时后端会重新核验实际代码。 */
export interface ConversationView {
  title: string; // 后端统一的有效标题，人工命名优先。
  management: ConversationManagement; // 当前会话管理状态，与逐轮执行来源分开。
  source?: ConversationSource | null; // 用于返回所属项目和在相同来源新建会话。
  continuation_notice?: string | null; // 中断后可以普通发送继续时的非阻断提示。
  session_id: string; // 会话根编号。
  latest_run_id: string; // 只允许从最新轮次追加。
  turns: ConversationTurn[]; // 按用户要求顺序排列。
  can_continue: boolean; // 当前是否具备基本继续条件。
  blocked_code: string | null; // 阻止原因码。
  blocked_reason: string | null; // 受控中文提示。
  active_run_ids: string[]; // 当前会话活动运行集合。
}

/** 创建会话时固定的来源；编号、类型和路径必须同时匹配当前登记。 */
export interface ConversationSource {
  id: string; // 原宿主登记编号，普通文件夹和Git项目统一导航。
  kind: 'project' | 'workspace'; // 原目录类型。
  label: string; // 可读项目名称。
  path: string; // 原目录，而非逐轮派生目录。
  registered: boolean; // 当前登记是否仍指向相同目录。
  execution_mode: 'local' | 'isolated'; // 同一会话保持明确的执行方式，不猜测缺失模式。
}

/** 最新轮的有界导航状态，不携带完整回答和工具记录。 */
export interface ConversationRunState {
  issue: boolean; // 工单会话的独立测试结果是项目回归，不能用来推断工单已修复。
  execution_status: ExecutionStatus; // 最新轮执行结果。
  validation_status: ValidationStatus; // 最新轮独立验收结果。
  cleanup_status: CleanupStatus; // 最新轮清理结果。
  active: boolean; // 运行或整理快照期间为true。
  cancelling: boolean; // 是否已经明确请求取消。
  interrupted: boolean; // 本服务没有执行、且历史缺少可信终态。
  phase: string; // 当前真实阶段。
}

/** 一个会话只有一个入口，异常记录保留入口并显示受控原因。 */
export interface ConversationSummary {
  session_id: string; // 稳定会话编号。
  title: string; // 首次用户要求形成的标题。
  management: ConversationManagement; // 标题、整理归属、生命周期及后端可用操作。
  entry_run_id: string; // 正常进入最新轮，异常时进入可读轮次。
  latest_run_id: string | null; // 以权威会话关系为准，未知时为空。
  turn_count: number | null; // 已接纳用户轮数，记录损坏时未知。
  created_at: string; // 会话创建时间。
  updated_at: string; // 最后已落盘事件时间，查看不更新时间。
  source: ConversationSource | null; // 旧CLI记录可能没有项目来源。
  latest: ConversationRunState | null; // 最新轮不可核对时不显示旧轮通过。
  error: string | null; // 关联或记录异常的中文说明。
}

/** 按完整会话筛选、排序和分页之后的导航结果。 */
export interface ConversationPage {
  items: ConversationSummary[]; // 当前页每会话一条。
  total: number; // 筛选后的会话总数。
  active_run_ids: string[]; // 全部活动主运行编号。
}

/** 会话管理视图；整理项目不授予在另一个目录继续执行的权限。 */
export interface ConversationManagement {
  session_id: string; // 首轮UUID，所有管理操作绑定此编号。
  title: string; // 人工标题优先，默认标题来自首条需求。
  title_override: string | null; // null表示使用默认标题。
  assigned_project_id: string | null; // null表示未分组。
  assigned_project: { id: string; label: string; path: string; available: boolean } | null; // 整理归属快照。
  state: 'active' | 'archived' | 'trashed' | 'purging' | 'purged'; // 管理生命周期，独立于执行状态。
  pinned_at: string | null; // UTC置顶时间；归档及恢复保留。
  deleted_at: string | null; // UTC删除时间；恢复后清空。
  restore_state: 'active' | 'archived'; // 恢复时原管理状态。
  revision: number; // 人工变更版本，默认0。
  can_organize: boolean; // 后端核验作业、准备和清理后允许移动、归档或删除。
  blocked_reason: string | null; // 不可整理的真实原因。
  can_purge: boolean; // 回收站且工作树已处理才允许彻底删除。
  purge_blocked_reason: string | null; // 不可清理原因或上次清理错误。
  run_count: number; // 删除确认显示的轮次数。
  memory_references: number; // 另存项目记忆的引用数，清理不连带删除。
}

/** 明确的单条管理动作；执行来源不可在此修改。 */
export type ConversationAction =
  'rename' | 'move' | 'pin' | 'unpin' | 'archive' | 'unarchive' | 'trash' | 'restore';

/** 原目录相对本轮开始状态的变化，不提供自动保留、丢弃或回滚原目录操作。 */
export interface LocalChangeView {
  status: 'pending' | 'ready' | 'error'; // 差异报告采集状态，与执行/验收分开。
  files: { path: string; status: 'added' | 'modified' | 'deleted'; binary: boolean }[]; // 完整变化清单。
  patch_available: boolean; // 固定文本差异可读取；二进制仅列变化。
  warnings: string[]; // 超出范围或损坏时的受控提示。
}

/** 宿主记忆策略；只有 use/capture 允许页面覆盖，大小单位为 UTF-8 字节。 */
export interface MemoryPolicy {
  use: boolean; // 是否使用已确认项目知识。
  capture: boolean; // 是否允许 Agent 提出待审阅候选。
  max_input_bytes: number; // 自动注入总字节上限。
  max_entries: number; // 自动正文条数上限。
}

/** 类型决定结构、适用及呈现，不决定权限或确认状态。 */
export type MemoryType = 'rule' | 'decision' | 'fact' | 'reference' | 'experience';

/** 类型专属内容；后端再次验证它与 type 的对应关系。 */
export type MemoryDetails =
  | { topic: string; behavior: string; reason: string; exceptions: string } // 行为约定及例外。
  | { topic: string; choice: string; rationale: string; revisit_when: string } // 方案选择及原因。
  | { subject: string; attribute: string; value: string; observed_at: string | null } // 有来源的对象属性。
  | { target: string; purpose: string; consult_when: string } // 按需查阅入口。
  | { situation: string; action: string; outcome: string; limitations: string }; // 历史案例及边界。

/** 由宿主确定性核对的触发范围；空数组不限对应维度。 */
export interface MemoryScope {
  paths: string[]; // 工作区相对 glob，不捕获指纹。
  phases: ('planning' | 'execution' | 'verification')[]; // 宿主阶段。
  platforms: ('win32' | 'linux' | 'darwin')[]; // 实际执行平台。
}

/** 原子替代目标，必须显式选择且版本仍匹配。 */
export interface MemoryReplacement {
  id: string; // 同项目旧条目编号。
  revision: number; // 人工审阅时旧版本。
}

/** 可人工审阅的同主题冲突；仅保证确定性键与保守范围检查。 */
export interface MemoryConflict extends MemoryReplacement {
  title: string; // 旧条目的主题。
  type: MemoryType; // 旧主张的字段语义，不能随编辑草稿改类型。
  details: MemoryDetails; // 与新值对照的旧主张。
  applies_to: MemoryScope; // 判断范围是否需要收窄。
  branch: string | null; // 旧主张分支范围。
  commit: string | null; // 旧主张提交范围。
  expires_at: string | null; // 旧主张明确到期条件。
}

/** 人工内容草稿；来源证据和确认状态由宿主决定。 */
export interface MemoryContent {
  title: string; // 简短主题。
  content: string; // 可选补充说明，reference 不自动展开。
  type: MemoryType; // 专属处理策略。
  details: MemoryDetails; // 类型结构化主值。
  origin: 'user_correction' | 'user_confirmation' | 'tool_observation' | 'run_experience'; // 形成方式，不代表可信级别。
  tags: string[]; // 检索关键词。
  applies_to: MemoryScope; // 适用范围，与证据分开。
  evidence: string[]; // 需捕获指纹的相对文件。
  branch: string | null; // null 不限实际分支。
  commit: string | null; // null 不限实际 HEAD。
  expires_at: string | null; // null 不按时间失效。
}

/** 一个不可变修订的项目知识，当前可用性和冲突是只读派生值。 */
export interface MemoryEntry extends MemoryContent {
  id: string; // 项目内稳定编号。
  revision: number; // 修改必须匹配的版本。
  status: 'active' | 'proposed' | 'rejected' | 'deleted'; // 确认生命周期。
  evidence_refs: { path: string; sha256: string }[]; // 保存时证据指纹；仅事实据此阻止旧断言使用。
  source: {
    kind: string; // 保存方式，consolidation 表示后台草案经人工发布。
    run_id?: string; // 单一来源的运行编号。
    seq?: number | null; // 关联原事件序号。
    sha256?: string; // 单一来源的正文指纹。
    unavailable?: boolean; // 当前至少一个来源不可回读。
    refs?: MemoryEvidenceRef[]; // 整理采用的多个原始证据。
    topic?: string; // 整理发布时确认的主题。
    consolidation_id?: string; // 生成此版本的整理作业。
  }; // 宿主核验来源。
  replacements: MemoryReplacement[]; // 明确选择的替代目标。
  conflicts?: MemoryConflict[]; // 当前同主题冲突，候选审阅使用。
  content_sha256: string; // 内容和条件稳定摘要。
  created_at: string; // UTC 创建时间。
  updated_at: string; // 当前修订时间。
  unavailable_reason?: string | null; // 当前不可用原因，不改写历史。
  match_reasons?: string[]; // 当次采用的真实触发信号。
  presentation?: string; // 模型接收的类型呈现方式。
  usage_text?: string; // 实际供模型使用的中文类型说明，不堆叠存储元数据。
}

/** 当前项目列表响应；会话候选列表可不带分页字段。 */
export interface MemoryPage {
  scope_id: string; // 宿主绑定的项目归属。
  sequence: number; // 当前已提交序号。
  items: MemoryEntry[]; // 本页条目。
  total?: number; // 项目查询的总数。
  next_offset?: number | null; // 下一页位置，null 为结束。
}

/** 一次运行真正采用的固定依据，刷新历史不会查询当前记忆。 */
export interface MemorySnapshot {
  scope_id: string | null; // 两个选择都关闭时为空。
  sequence: number; // 出队执行时的读取版本界限。
  use: boolean; // 本轮读取选择。
  capture: boolean; // 本轮候选选择。
  selected: MemoryEntry[]; // 最近一次输入的类型视图，reference 补充正文不展开。
  uses?: {
    model_turn: number;
    phase: string;
    paths: string[];
    selected: MemoryEntry[];
    input_text: string;
    exposed_rule_ids: string[];
    topics?: MemoryTopic[]; // 实际送入本次请求的短索引。
    history_evidence_ids?: string[]; // 实际送入本次请求的历史工具结果。
  }[]; // 各次实际输入及完整可见约定，包含显式回读。
  skipped: { id: string; title: string; reason: string }[]; // 跳过原因。
  reads: {
    id: string;
    revision: number | null; // 原始历史证据没有知识修订。
    evidence?: MemoryEvidenceRef; // 读取历史时提供原始事件定位。
    content: string;
    sha256: string;
    size_bytes: number;
    next_offset: number | null;
    eof: boolean;
  }[]; // 实际读取的 UTF-8 分页。
  proposals?: MemoryEntry[]; // 本轮提出的候选事实，当前决定通过管理接口读取。
  history_cutoff?: number; // 本轮冻结的历史索引上界。
  history_searches?: { query: string; items: MemoryEvidenceRef[] }[]; // 实际历史检索及命中。
}

/** 可定位至真实运行及事件的历史证据引用。 */
export interface MemoryEvidenceRef {
  id: string; // 用于只读回读的稳定证据编号。
  run_id: string; // 来源运行。
  session_id: string; // 来源会话，删除时按此校验。
  seq: number; // 该运行的事件序号。
  sha256: string; // 摘录稳定指纹。
  kind: 'user' | 'assistant' | 'observation' | 'verification'; // 原始事件类别。
  captured_at: string; // UTC 运行创建时间。
  unavailable?: boolean; // 当前来源已隐藏或删除。
}

/** 由已确认条目派生的项目主题。 */
export interface MemoryTopic {
  title: string; // 主题标签。
  items: Pick<MemoryEntry, 'id' | 'revision' | 'title' | 'type'>[]; // 可按编号回读的固定修订。
  count: number; // 主题下完整条目数，可能大于展示上限。
}

/** 一次整理使用的供应商实际计数；字段缺省表示未知。 */
export interface MemoryUsage {
  prompt_tokens?: number; // 已知输入 token。
  completion_tokens?: number; // 已知输出 token。
  total_tokens?: number; // 供应商返回的总 token。
}

/** 项目整理的状态与计量，详情端点附带草案和原始证据。 */
export interface MemoryConsolidation {
  id: string; // 同一编号对应队列作业。
  status: JobView['status']; // 宿主排队或执行状态。
  state: string; // 草案待审、已发布、已拒绝等业务状态。
  trigger: 'manual' | 'idle'; // 用户发起或已开启的空闲整理。
  created_at: string; // 接纳时间。
  error: string | null; // 宿主受控错误。
  change_count: number; // 当前可审阅变更数。
  usage: MemoryUsage; // 模型响应实际用量。
  usage_complete: boolean; // 统计是否覆盖整个批次。
  model_calls: number; // 发出的逻辑调用数。
  http_attempts: number; // 真实传输尝试数，脚本模型为零。
  duration_seconds: number; // 准备、等待模型、核对合计秒数。
  inputs?: MemoryEvidenceRef[]; // 详情中实际使用的证据。
  changes?: {
    action: 'add' | 'replace' | 'retire'; // 替代多条时表示合并。
    topic: string; // 草案归属主题。
    reason: string; // 为何提出此变更。
    evidence_ids: string[]; // 在 inputs 中定位支撑证据。
    before: MemoryEntry[]; // 待替代或停用的旧修订。
    content: MemoryContent | null; // retire 时为空。
  }[];
  receipt?: { selected: number[]; sequence: number; state: string } | null; // 事务发布回执。
}

/** 项目记忆抽屉中可读取的主题、来源与后台整理状态。 */
export interface MemoryLibrary {
  sequence: number; // 当前项目记忆版本。
  topics: MemoryTopic[]; // 从当前已确认条目派生。
  sources: { run_id: string; session_id: string; created_at: string; evidence_count: number; title: string }[]; // 可选择整理的历史。
  idle_enabled: boolean; // 当前项目是否允许空闲整理。
  consolidations: MemoryConsolidation[]; // 最近整理状态，正文按需读取。
}

/** 发送后保持编号和载荷不变的人工变更请求。 */
export interface MemoryMutation {
  request_id: string; // 同一操作重试沿用此编号。
  expected_revision?: number; // 新增省略，修改必须填写。
  action?: 'edit' | 'accept' | 'reject' | 'delete'; // 新增省略，其余为明确用户决定。
  content?: MemoryContent; // edit 必填，accept 可先编辑。
  replacements?: MemoryReplacement[]; // 明确的冲突替代选择，省略沿用候选建议。
}


/** 一个成员的持久身份、当前归属和已计入父运行的累计用量。 */
export interface TeamMember {
  id: string; // 稳定编号，不随执行段变化。
  name: string; // 团队内唯一显示名。
  write_scope: string[]; // 不超出父授权的相对路径。
  status: string; // 空闲、运行、审批等待、失败、待核对或停止。
  active_run_id: string | null; // 实际在途段，空闲为空。
  task_id: string | null; // 当前独占工作项。
  runs: { run_id: string; parent_run_id: string; task_id: string }[]; // 真实子日志及关联工作项。
  summary: string; // 上一段固定交接摘要。
  model_turns: number; // 累计成员模型次数，不再叠加到父计数。
  tool_calls: number; // 累计成员工具次数。
  total_tokens: number; // 已知token数。
  usage_complete: boolean; // false时用量不完整。
}

/** C04工作项的团队授权；依赖仍来自原清单，ready仅表示固定成果可交接。 */
export interface TeamTask {
  task_id: string; // 既有清单编号。
  objective: string; // 本次执行目标。
  member_id: string | null; // 已认领/指定成员，未指定为空。
  write_scope: string[]; // 本项可写文件。
  depends_on: string[]; // C04前置编号。
  dependency_versions: Record<string, string>; // 本段使用的固定上游成果编号。
  state: string; // 等待、运行、成果就绪、失效、失败或待核对。
  run_id: string | null; // 本次成果执行编号。
  log_parent_id: string | null; // 子日志实际父归属。
  error: string | null; // 阻塞/停止/冲突原因。
}

/** 一个会话的唯一团队，负责人由当前会话主Agent固定，不接受消息改变权限。 */
export interface TeamState {
  id: string; // 团队稳定编号。
  title: string; // 批准范围内的团队目标。
  revision: number; // 人工管理操作绑定的版本。
  status: string; // active/stopping/stopped。
  generation: number; // 已发布的固定汇集代次。
  stage_run_id: string; // 宿主汇集成果编号，不是伪造的模型执行。
  stage_ready: boolean; // 全部授权项有效就绪才开放整体采纳。
  members: TeamMember[]; // 成员及累计事实。
  tasks: TeamTask[]; // 原任务的授权与执行状态。
  messages: { seq: number; sender: string; recipient: string; content: string; created_at: string }[]; // 有来源、顺序的持久消息。
  error: string | null; // 汇集冲突或来源失效。
  cleanup_status: string; // 保留或已明确回收。
}

/** 团队面板统一响应；历史使用当轮快照，stage为固定Git成果，不代表检查通过。 */
export interface TeamView {
  team: TeamState | null; // 尚未创建时为空。
  tasks: TaskSnapshot; // 同源C04清单。
  stage: ProjectReview | null; // 固定汇集差异。
  historical: boolean; // true禁止操作。
}

/** 当前宿主调度容量及用户明确选择的启动恢复策略。 */
export interface SchedulerView {
  max_concurrent_runs: number; // 主运行与集成作业合计上限，宿主控制。
  active_jobs: string[]; // 已取得资源的作业编号，包含准备和收尾。
  resume_on_start: boolean; // 只允许重启后重新核验未开始请求，不重放未知动作。
  paused: boolean; // 当前队列是否暂停出队，已在执行的工作仍正常收尾。
  model_limit: number; // 所有主运行与后代共享的模型并发上限。
  process_limit: number; // 命令、Hook 与验收共享的进程上限。
}
