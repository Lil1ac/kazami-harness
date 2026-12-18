import { page, states } from './labData';

/** 演进过程可调整的审阅动作。模型、裁判和输出格式均由后台固定。 */
export interface Policy {
  dimensions: string[]; // 数组顺序即检查顺序。
  reasoning: string[]; // 可为空，表示直接检查。
  evidence: string[]; // 需要在问题正文给出的依据。
  deduplicate: boolean; // 合并同一根因。
  suppress_speculation: boolean; // 无复现路径时过滤猜测。
  guidance: string; // 由允许的场景组合而成，可留空。
}

/** 与调用一同保存的策略，启用或回滚不改动历史。 */
export interface ReviewStamp {
  epoch: number; // 项目版本代次，基础版本为零。
  evolution: string | null; // 来源任务，基础审阅为空。
  digest: string; // 编译后指令摘要。
  strategy: Policy; // 审阅当时的完整配置。
}

export const reviewHome = page + 'evolution&kind=review'; // Web 与桌面统一使用的审阅策略入口。
export const statuses: Record<string, string> = {
  ...states,
  ready: '待确认',
  active: '已启用',
  rejected: '已拒绝',
  rolled_back: '已回滚',
  superseded: '已替换',
  kept: '保留',
  discarded: '淘汰',
  testing: '配对中',
  screened: '已筛选',
  invalid: '无效',
  accepted: '验收通过',
  failed: '未通过',
}; // 区分试验结论和项目实际使用状态。
const terms: Record<string, string> = {
  requirement_coverage: '需求覆盖',
  boundary_conditions: '边界输入',
  regression: '行为回归',
  hardcoding: '样例硬编码',
  exceptions: '异常分支',
  state_consistency: '状态一致性',
  trace_execution: '推演路径',
  construct_counterexample: '构造反例',
  compare_behavior: '比较前后行为',
  verify_root_cause: '核验根因',
  cause: '代码根因',
  trigger: '触发条件',
  impact: '影响',
  deduplicate: '合并同因',
  suppress_speculation: '过滤推测',
  dimensions: '检查顺序',
  reasoning: '推理步骤',
  evidence: '证据',
  guidance: '指导语',
}; // 展示宿主指令的含义，不在浏览器拼装执行提示词。

/** 把字段值 value 还原为有序检查步骤，布尔开关保留明确的开关状态。 */
export function term(value: string | string[] | boolean): string {
  if (typeof value === 'boolean') return value ? '开启' : '关闭';
  if (Array.isArray(value)) return value.map(term).join(' → ') || '无';
  return terms[value] || value || '无';
}

/** 按 stamp 当时的版本生成可追溯名称，同一策略回滚重启时显示新的代次。 */
export function policyLabel(stamp: ReviewStamp) {
  return stamp.evolution
    ? '项目策略 V' + stamp.epoch + ' · ' + stamp.digest.slice(0, 8)
    : '基础策略';
}

/** 一份已冻结的标注样本，留出材料被使用后不能重新选择。 */
export interface ReviewSample {
  id: string; // 标注编号。
  project: string; // 绑定的项目。
  family: string; // 原工单或独立题族。
  split: 'dev' | 'test'; // 创建题目时确定。
  title: string; // 题目标题。
  positive: boolean; // 是否有已确认的缺陷。
  used: boolean; // 是否与已用留出材料或另一分区的已用来源同源。
  builtin: boolean; // 演示题不可启用。
}

/** 审阅任务的可见材料目录，不含答案与待审代码。 */
export interface Catalog {
  samples: ReviewSample[]; // 当前可用标注。
  reports: {
    id: string; // 任务或来源记录的唯一编号。
    title: string; // 来源工单标题。
    sample: string; // 生成报告使用的冻结标注编号。
    project: string; // 策略所属的项目编号。
    updated: string; // 报告、标注与归属。
    metrics: { false_positives: number; false_negatives: number }; // 只列已判定结果。
  }[];
  items: {
    id: string; // 任务或来源记录的唯一编号。
    project: string; // 策略所属的项目编号。
    status: string; // 当前阶段的处理结果。
    updated: string; // 可打开的任务。
    epoch: number; // 快照对应的项目代次，基础策略从零开始。
    best: number; // 保留的开发代次，零表示尚无入选者。
    count: number; // 项目代次及任务最佳代、已完成代数。
  }[];
}

/** 逐次审阅的计数。 */
export interface Counts {
  root_hits: number; // 根因命中。
  false_positives: number; // 误报。
  false_negatives: number; // 漏报。
  pending_findings: number; // 根因未决、尚不能计入误报的意见数。
  pending_defects: number; // 可能改变匹配的未决端点。
}

/** 相同题单的汇总值，比例以 0 到 1 保存。 */
interface Totals extends Counts {
  f1: number;
  precision: number; // 根因命中数占审阅意见总数的比例。
  recall: number; // 根因命中数占标准缺陷总数的比例。
  location_f1: number;
  missed_rate: number; // 未提任何意见的有缺陷试次占比。
  false_alarm: number; // 无缺陷试次中产生误报的比例。
  calls: number; // 记入总账的模型调用次数。
  tokens: number; // 已结算的 Token 总数。
  elapsed_ms: number; // 审阅和独立复核耗时合计，单位为毫秒。
  positives: number; // 有已知缺陷的试次数，含重复运行。
  negatives: number; // 正负试次数，禁止缺组时将零解释为完美表现。
  cost: number | null; // 计价最小单位，未计价为空。
}

/** 单次审阅的证据入口。 */
export interface Trial {
  slot: string; // 唯一试次编号。
  metrics: Counts; // 单次计数。
  signals: string[]; // 错误表现。
}

/** 同一个分区完成配对后才有比较结论。 */
export interface Comparison {
  families: number; // 去重的独立题族。
  interval: [number, number] | null; // 题族配对重采样区间。
  delta: number; // 根因 F1 的绝对变化量。
  totals: { baseline: Totals; candidate: Totals }; // 开发比较父代，验收比较初始策略。
  pairs: { title: string; repeat: number; baseline: Trial; candidate: Trial }[]; // 同题同轮的试次。
}

/** 实际失败记录按问题类别和位置聚合。 */
export interface Analysis {
  families: number; // 可用题族总数。
  clusters: { reason: string; topic: string; location: string; families: number }[]; // 不提供源码。
}

/** 一代开发或最终验收的进度和决策。 */
export interface Generation {
  status: string; // 当前阶段的处理结果。
  reason?: string; // 晋升状态和依据。
  number?: number; // 开发代次，从一开始，最终验收无此字段。
  parent: number; // 父策略代次，初始版本为零。
  proposal?: { name: string; hypothesis: string; strategy: Policy }; // 解析失败时为空。
  analysis?: Analysis; // 本代生成前的匿名失败分布。
  changes?: Record<string, [string | boolean | string[], string | boolean | string[]]>; // 相对父版本的变更。
  comparison?: Comparison; // 未完成时没有结果。
}

/** 执行和发布共用不可变计划和乐观版本。 */
export interface Task {
  target: 'review' | 'repair'; // 按真实任务类型定位详情页，防止链接的分区参数不匹配。
  id: string; // 任务或来源记录的唯一编号。
  version: number; // 操作必须提交此版本，过期则刷新。
  digest: string; // 冻结方案摘要，各控制操作必须原样提交。
  project: string; // 策略所属的项目编号。
  status: string; // 当前阶段的处理结果。
  stage: string; // 当前处于提议、筛选、开发配对、独立验收还是结束。
  control: string | null; // 任务和异步控制状态。
  job?: string; // 只在首次提交后产生。
  current_epoch: number; // 项目此刻的版本号，启用和回滚均递增。
  eligible: boolean; // 当前任务是否可申请启用，提交时后台重新核对。
  best: number; // 入选策略代号，零代表尚未保留任何策略。
  reason?: string; // 异常或未通过的原因，无异常时为空。
  stop?: string; // 阻断或停止原因。
  plan: null | {
    epoch: number; // 快照对应的项目代次，基础策略从零开始。
    baseline: Policy; // 本次实验启动时的项目审阅策略。
    engine: { provider: string; model: string }; // 冻结的模型服务商和请求模型。
    analysis: Analysis; // 冻结的开发集复盘摘要，不含留出题。
    bindings: Record<string, ReviewSample>; // 样本快照。
    config: {
      reports: string[]; // 仅限开发集的已判定报告编号。
      dev_cases: string[]; // 逐代筛选所用的标注样本编号。
      test_cases: string[]; // 报告、开发和留出编号。
      rounds: number; // 进化代数上限，默认三代。
      repeats: number; // 每种策略在每个样本上的独立执行次数。
      patience: number; // 代数、重复次数和连续未提升限制。
      tolerance: number; // 精确率与召回率可下降的百分点，默认为零。
      overhead: number; // Token 和已计价费用可增加的百分比，默认二十。
      min_families: number; // 独立验收最少题族数，默认三个。
      max_model_calls: number; // 全阶段共享的模型请求总上限，含纠错。
      max_known_tokens: number; // 已结算 Token 达到此值时不再发单。
      max_seconds: number; // 允许的总执行秒数。
      max_cost_cents: number | null; // 美分上限，空值表示不按美分计价。
      max_cost_credits: number | null; // 计费上限互斥。
    };
  };
  usage?: {
    generated: number; // 提议和纠错的请求数。
    reviewed: number; // 独立审阅请求数，不含裁判。
    judged: number; // 独立根因复核请求数。
    calls: number; // 记入总账的模型调用次数。
    tokens: number; // 已结算的 Token 总数。
    pending: number; // 待结算或用量未知的请求数。
    cost: number | null; // 已结算的费用，未计价时为空。
    unit: string | null; // 费用单位，未配置计价时为空。
    seconds: number; // 累计执行秒数，不含主动暂停。
  }; // 总账。
  progress?: { done: number; total: number; judging: boolean }; // 在途分区。
  rounds: Generation[]; // 按生成顺序保留的全部开发代次。
  final?: Generation; // 开发各代与一次留出。
  history: { action: string; note: string; at: string }[]; // 人工决定。
}
