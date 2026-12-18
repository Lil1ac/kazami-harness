/** 生成模型可描述的工单行为，所有动作在宿主内按顺序解释。 */
export interface Strategy {
  trigger: {
    event: string; // 首次请求或某类已完成工具事件。
    count: number; // 触发所需的最少事件数。
    remaining_tools: number | null; // 可选剩余工具次数上限。
  };
  steps: {
    action: string; // 提示、展示改动或收窄本轮工具。
    text: string; // 仅作用于当前请求的建议。
  }[];
}

/** 可追溯的行为摘要。请求序号从 1 开始，工具余量缺失时不得按 0 解释。 */
interface TraceSummary {
  result: string; // 宿主确认的检查、交付或 CI 结论。
  requests: number; // 可干预的执行请求数。
  tools: number; // 工具回执数。
  writes: number; // 写入成功次数。
  first_request_after_write: number | null; // 首次写入后第一次可干预的请求序号。
  max_lookup_failures: number; // 连续定位失败的最大值。
  max_reads_after_write: number; // 写入后连续定位的最大值。
  last_remaining_tools: number | null; // 最后一次可干预请求时的工具剩余次数。
}

/** 按轮次冻结的失败模式，簇成员和单例均为本地运行号。 */
export interface FailureAnalysis {
  method: string; // 后端冻结的特征与聚类算法版本。
  threshold: number; // 允许合并的簇内最大距离。
  runs: number; // 已核验的成功及失败轨迹数。
  failed: number; // 失败轨迹总数，也是分布比例的分母。
  unassigned: number; // 保留为单例的失败数。
  singles: string[]; // 未归组的失败轨迹。
  clusters: {
    id: string; // 本次分析内有效的排序编号，不假定跨代一致。
    label: string; // 观察到的共同行为，不能据此断言根因。
    count: number; // 所有命中该簇的失败轨迹数。
    families: number; // 去重后的独立题族数。
    losses: number; // 经过开发配对确认发生退化的失败轨迹数。
    loss_families: number; // 确认退化涉及的独立题族数。
    triggered: number; // 该簇中已知曾在开发配对中触发过策略的轨迹数。
    representative: string; // 代表轨迹编号，属于 members。
    members: string[]; // 组成该簇的运行编号。
  }[];
  target: string | null; // 本代优先提供给模型的模式，缺乏共性时为空。
  representatives: Record<string, TraceSummary>; // 以运行号查找代表轨迹或单例摘要。
  origins: Record<string, { batch_id: string | null; issue_id?: string | null }>; // 所属开发批次号，null 表示实际工单。
}

/** 冻结的 A/C 研究。工作台仅展示和下载，不能触发研究或发布候选。 */
export interface Study {
  title: string; // 研究识别名。
  protocol: string; // 冻结协议的 SHA-256 摘要，供比对下载报告。
  status: 'prepared' | 'running' | 'paused' | 'blocked' | 'completed'; // 研究阶段。
  simulated: boolean; // 离线演练必须与真实调用区分。
  dev: number; // 用于调优的开发题数。
  holdout: number; // 最终一次解封的独立题数。
  done: number; // 已结束的执行试次。
  max_trials: number; // 由冻结协议提供，本轮含开发和留出的试次上限为 132，提前停止可少于此值。
  reason: string | null; // 脱敏后的提议诊断、提前停止原因或计分说明。
  spent_microcredits?: number | null; // 账本累计已结算微点，不含预留。未计价时不显示。
  disqualified_rounds?: {
    number: number; // 触碰保护文件而停止的开发代次。
    arm: 'baseline' | 'candidate'; // 触发整代淘汰的父策略或候选。
    trials: number; // 已执行次数，含触碰保护文件的试次。
    microcredits: number; // 本代含提议、纠错及已执行试次的总微点，已包含在累计开销中。
  }[];
  recovered_first_a?: boolean; // 仅真实结案时可标记复用了修订前中断的首题 A。
  groups: {
    id: 'A' | 'C'; // 固定基线和聚类自进化，结案公告按此顺序提供两组结果。
    n: number; // 本组留出题的分母。
    delivered: number; // 补丁正确且正常交付的题数。
    correct: number; // 通过独立评分的补丁数。
    undelivered: number; // 正确却未交付的补丁数。
    triggered: number; // 留出集上实际触发的试次数。
    calls: number; // 留出集累计模型请求数。
    tokens: number; // 留出集累计 Token。
    seconds: number; // 留出集累计执行秒数。
    cost: number | null; // 留出集费用，单位为百万分之一点，未计价时为空。
    losses: number; // 相对初始基线的退化题数。
    development_calls: number; // 进化过程消耗的模型请求次数。
    development_tokens: number; // 进化过程消耗的 Token。
    development_cost: number | null; // 开发阶段费用，单位为百万分之一点，未计价时为空。
    policy: string | null; // 最终候选摘要，空值表示沿用初始策略。
    eligible: boolean; // 是否满足与 A 比较的研究准入条件，不会启用该策略。
    reasons: string[]; // 不满足要求的公开理由，基线和准入组为空。
  }[];
  contrasts: {
    name: 'C-A'; // 唯一比较为聚类自进化减去固定基线。
    delta: number; // 完整交付率差，单位为百分点。
    low: number; // 95% 配对区间下限，单位为百分点。
    high: number; // 95% 配对区间上限，单位为百分点。
    p: number; // McNemar 检验的 p 值，范围 0 至 1。
    wins: number; // 候选独有的交付次数。
    losses: number; // 对照独有的交付次数。
  }[];
  cases: { id: string; A: boolean; C: boolean }[]; // 各题编号和两组完整交付结果。
  patterns: { label: string; before: number; after: number }[]; // C 组起始、末轮开发集失败数。
}

/** 只使用本地可核验证据。人工结论、自动检查和缺失数据分别显示。 */
export interface CandidateFeedback {
  kind: 'failure' | 'success' | 'excluded'; // 复盘采样分类，独立于人工批准。
  tags: string[]; // 已观察的分类，不传递原始工具参数或退回正文。
  reason: string; // 排除依据，纳入时为空串。
  category: string | null; // 维护者填写的退回类型。
  calls: number; // 实际执行请求数，排除压缩等内部调用。
  triggered: number; // 其中使用策略的请求数。
  tokens: number | null; // 完整回执中的本轮总量，未知时不估算。
}

/** 策略签发后的一页普通工单运行，不含留出试次或开发集数据。 */
export interface StrategyImpact {
  more: boolean; // 是否还有下一页。
  offset: number; // 以运行轮次为单位，从零开始。
  items: {
    issue: string; // 仅限可见工单。
    run: string; // 每次实际签发保留一行，返修轮不合并。
    epoch: number; // 入队时固定的项目代次。
    status: string; // 作业当前状态。
    decision: string | null; // 审阅决定。
    adopted: boolean; // 已有实际应用记录。
    feedback: CandidateFeedback | null; // 缺少运行证据时未知。
  }[];
}

/** 按项目区分可用来源和可回到的进化任务。 */
export interface EvolutionIndex {
  study: Study | null; // 独立研究结果，不计入可启用的项目任务。
  issues: { id: string; title: string; project: string }[]; // 未进入留出集的可见工单。
  batches: { id: string; name: string; project: string }[]; // 已完成的单项目开发实验。
  items: {
    id: string; // 进化任务标识。
    project: string; // 生效范围。
    updated: string; // 最近一次状态变化。
    status: string; // 当前控制或人工决定状态。
    pending_activation: boolean; // 已通过独立验收且基线未更新，启用前仍须复核完整证据。
    best: number; // 保留代次，0 为项目基线。
    count: number; // 已完成初筛的代数。
  }[];
}

/** 选题与授权范围只在创建时提交，之后只提交版本化控制请求。 */
export interface Settings {
  source: {
    issue_id?: string | null; // 主工单和实验批次必须二选一。
    batch_id?: string | null; // 单项目开发批次。
    related?: string[]; // 共同复盘的其他工单，同项目最多追加七张。
    proof?: string; // 选题时一并核对的证据摘要。
  };
  dev_cases: string[]; // 多轮开发配对的题目。
  test_cases: string[]; // 最终独立验收题。
  rounds: number; // 最多迭代的代数，每代最多额外发起一次纠错请求。
  patience: number; // 连续未提升停止线。
  repeats: number; // 每题每组重复次数。
  max_model_calls: number; // 含提议的请求总上限。
  max_known_tokens: number; // 结算后停止发单的阈值。
  max_seconds: number; // 累计执行时限，秒。
  max_cost_cents: number | null; // 可选美元分上限。
  max_cost_credits: number | null; // 可选点数上限，与美元分互斥。
}

/** 仅展示宿主核算的交付和资源用量。 */
interface Score {
  delivery: number; // 完整交付次数。
  truth: number; // 补丁正确次数。
  regression: number; // 回归通过次数。
  calls: number; // 已结算请求次数。
  tokens: number; // 结算 token。
  cost?: number; // 有相同计价口径才返回。
}

/** 一次开发或验收批次的结果。 */
interface Summary {
  totals: { baseline: Score; candidate: Score }; // 该代父版本和候选合计。
  triggered: number; // 真实执行请求命中的试次数。
  improved: number; // 命中且有新增交付的配对数。
}

/** 一次提议或纠错的脱敏检查结果，不含模型原文或失败输入。 */
export interface ProposalCheck {
  code:
    // 宿主返回的校验结论，只有 ok 可进入后续筛选。
    | 'ok'
    | 'truncated'
    | 'tool_calls'
    | 'incomplete'
    | 'empty'
    | 'too_long'
    | 'invalid_json'
    | 'invalid_schema';
  fields: string[]; // 仅列出宿主允许公开的字段路径，无法定位时为空。
}

/** 一个代次的变更、回放和开发证据。 */
export interface Generation {
  number: number; // 第一次提议从 1 开始。
  parent: number; // 从哪一代继续，0 代表初始基线。
  status: string; // 初筛、配对、保留或淘汰。
  proposal: { name: string; hypothesis: string; strategy: Strategy } | null; // 格式无效不保存模型原文。
  diagnostics: ProposalCheck[]; // 同一代按首次请求、可选纠错的顺序保存。
  reason: string | null; // 保留或淘汰依据。
  analysis: FailureAnalysis; // 该代提出策略时冻结的失败分布。
  replay: {
    failed_hits: number; // 命中任意失败轨迹的数量。
    failed: number; // 总共回放的失败轨迹数。
    other_hits: number; // 同时会触发的成功轨迹数。
    runs: number; // 历史回放的总轨迹数。
    target_hits: number; // 命中本代目标簇的数量。
    target_runs: number; // 目标簇轨迹数，无目标时为 0。
  } | null; // 重复或无效提议未回放。
  batch_id: string | null; // 有配对时可回到试次报告。
  feedback?: Summary & { losses: number }; // 只使用开发配对的反馈。
}

/** 独立留出结果逐题保存，允许从当前决定回到原报告核实。 */
interface Verdict extends Summary {
  eligible: boolean; // 独立评分和用量是否达到采用要求。
  unit: string | null; // 两组统一的计量单位，未计价时为空。
  reasons: string[]; // 包括尚未结束、逐题回退以及成本退化。
  pairs: {
    case_id: string; // 题号关联冻结标题。
    repeat: number; // 协议中的重复编号。
    triggered: boolean; // 该题是否真实使用策略。
    loss: boolean; // 独立正确、完整交付或回归出现退化。
    baseline: { delivery: boolean; run_id: string }; // 基线交付。
    candidate: { delivery: boolean; run_id: string }; // 最终候选交付。
  }[];
}

/** 进化详情。来源回收时只返回撤销当前版本所需字段。 */
export interface Evolution {
  target: 'review' | 'repair'; // 后端以冻结计划中的进化类型为准。
  id: string; // 冻结任务编号。
  digest: string; // 防止把决定应用到不同的计划。
  version: number; // 防止重复启动或旧标签页覆盖新决定。
  project: string; // 项目编号。
  active_digest?: string | null; // 已经签发过的策略摘要，回滚后仍保留历史使用记录。
  current_epoch: number; // 当前生效版本，回滚后也递增。
  status: string; // 队列和人工决定状态。
  stage: string; // 生成、回放、开发或独立验收。
  control: 'cancel' | 'pause' | null; // 试次边界生效的用户请求。
  plan: {
    config: Settings; // 授权的题集和上限。
    analysis: FailureAnalysis; // 初始来源的失败分析，后续各代保留独立快照。
    epoch: number; // 最初的项目代次。
    baseline: Strategy | null; // 无已启用策略时为空。
    workspace: string | null; // 内置样本没有可发布的工作区。
    engine: { model: string; provider: string }; // 本次冻结的模型配置。
    bindings: Record<'dev' | 'test', Record<string, { title: string }>>; // 冻结的题目版本。
  } | null;
  usage?: {
    calls: number; // 计入上限的预留总数。
    generated: number; // 提议请求数量。
    pending: number; // 预留或未知用量。
    tokens: number; // 已结算 token。
    seconds: number; // 累计执行秒数。
    cost: number | null; // 可核对金额，无计价时为空。
    unit: string | null; // 百万分之一点或皮美元。
  };
  best: number; // 当前保留的代数，0 为没有改进。
  draft?: { diagnostics: ProposalCheck[] }; // 待纠错或待初筛的提议，筛选后移入 rounds。
  rounds: Generation[]; // 全部已处理的候选，含淘汰原因。
  final: { batch_id: string } | null; // 唯一的独立验收。
  progress: { done: number; total: number } | null; // 当前批次已完成试次和计划试次。
  comparison: Verdict | null; // 独立验收结论。
  eligible: boolean; // 同时满足项目版本、真实题、计量和独立验收。
  reason: string | null; // 任务未继续的原因。
  stop: string | null; // 调优阶段结束条件。
  job: string | null; // 最近一次后台作业。
  history: { action: string; note: string; at: string }[]; // 人工决定，回收来源时隐藏。
}

export const triggers: Record<string, string> = {
  start: '首次执行请求',
  after_write: '写入成功',
  lookup_failed: '连续定位失败',
  reads_after_write: '写入后连续读取或检索',
  after_tool: '工具执行结束',
}; // 对应执行器的触发事实。
export const steps: Record<string, string> = {
  hint: '提示',
  review_changes: '查看写入摘要',
  read_only: '只读复查',
  search_only: '仅检索',
}; // 工具收窄只影响该步所在轮次。

/** 根据 policy 拼出完整的触发次数和预算条件，返回可供维护者核对的文字。 */
export function triggerText(policy: Strategy): string {
  const { event, count, remaining_tools: limit } = policy.trigger;
  return (
    (triggers[event] ?? event) +
    (event === 'start' ? '' : '至少 ' + count + ' 次') +
    (limit === null ? '' : '，剩余工具次数为 1 至 ' + limit)
  );
}

/** 按服务端冻结的 unit 显示整数费用 cost，缺失金额或未知单位都不推算。 */
export function charge(cost: number | null | undefined, unit: string | null) {
  if (cost == null) return '未计价';
  if (unit === 'microcredits')
    return (cost / 1e6).toLocaleString(undefined, { maximumFractionDigits: 6 }) + ' 点';
  if (unit === 'usd_picos')
    return (cost / 1e10).toLocaleString(undefined, { maximumFractionDigits: 10 }) + ' 美分';
  return '未计价';
}
