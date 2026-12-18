import { useMutation, useQueryClient } from '@tanstack/react-query';
import { useNavigate } from 'react-router';
import { send } from './issueBook';
import type { Strategy } from './evolution';

export const base = '/api/lab'; // 仅访问同源本地宿主。
export const page = '/evaluations?lab='; // 所有页面可按 URL 恢复。
export const states: Record<string, string> = {
  ready: '待启动',
  queued: '排队中',
  running: '运行中',
  completed: '已完成',
  blocked: '已阻断',
  cancelled: '已取消',
  paused: '已暂停',
};
export const modes: Record<string, string> = {
  search: '代码定位',
  validation: '验收放行',
  agent: 'Agent 修复',
};
/** 显示可读的工作流名称，未知插件和服务继续保留原始标识。 */
export function label(value: string) {
  const names: Record<string, string> = {
    guidance: '工单策略',
    search: '检索',
    validation: '放行规则',
    workflow: '流程',
    context_policy: '上下文',
    review: '审阅',
    model: '模型',
    memory: '冻结历史',
    collaboration: '只读委派',
    repair: '返修',
    text: '字面量',
    python: 'Python 定义',
    'search.text': '文本检索',
    'search.python': 'Python 定义检索',
    regression: '仅回归',
    criteria: '回归与行为验收',
    plain: '普通任务',
    issue: '结构化工单',
    off: '关闭',
    window: '滑动窗口',
    masking: '遮蔽',
    hybrid: '混合压缩',
    scoped: '按范围压缩',
    rules: '规则审阅',
    failed: '未通过',
    error: '异常',
    passed: '通过',
    approve: '已批准',
    defer: '已暂缓',
    return: '已退回',
    reserved: '已预留',
    unknown: '待核账',
    settled: '已结算',
    not_sent: '未发出',
    batch_model_limit: '已用完模型请求额度。',
    batch_known_token_threshold: '已达到已结算 Token 停止线。',
    batch_time_limit: '已达到累计执行时限。',
    batch_cost_limit: '剩余费用不足以预留下一次模型请求。',
    unknown_usage: '无法核实模型用量，已停止后续请求。',
    evaluation_rate_mismatch: '计费超出预留金额，已停止后续请求。',
    generation_interrupted: '策略生成中断，已保留请求账本。',
  };
  return names[value] || states[value] || value;
}
export const metrics: Record<string, string> = {
  recall: '文件 Recall@3',
  hit1: '首个文件命中率',
  precision: '标注行精确率',
  line_recall: '标注行召回率',
  line_iou: '行号交并比',
  symbol_precision: '符号精确率',
  symbol_recall: '符号召回率',
  correct: '判定正确率',
  coverage: '条件通过率',
  target: '目标行为通过率',
  regression: '回归通过率',
  patch: '生成补丁',
  delivery: '完整交付率',
  truth: '独立解决率',
};
/** 冻结前后所有页面共用的项目级检查名称。 */
export interface Project {
  id: string; // 宿主分配的稳定编号。
  checks: string[]; // 按已登记的公开检查名记录。
  regression: boolean; // 回归检查状态或是否已登记。
}
/** 题库列表隐藏独立评分源码和参考答案。 */
export interface Entry {
  id: string; // 宿主分配的稳定编号。
  title: string; // 题库显示名。
  family: string; // 同源题族，同一批次仅保留一个版本。
  split: string; // 开发集或独立测试集。
  category: string; // 人工设置的缺陷类别。
  difficulty: string; // 供分层分派使用的难度。
  project: string; // 登记项目编号。
  revision: string; // 绑定的需求修订号或题目内容摘要。
  version: number; // 同一题目递增修订号。
  mode: string; // 定位、验收或模型修复。
  archived: boolean; // 归档后只可查看历史。
  builtin: boolean; // 固定离线样本标记。
  preflight?: {
    // 预检结果，尚未执行时缺省。
    valid: boolean; // 是否有效或有效样本数。
    reasons: string[]; // 预检失败原因列表。
    certificate?: string; // 预检成功后绑定环境的摘要。
    facts: Record<string, Fact>; // 原版与参考版各项检查回执。
  };
}
/** 单次命令结果，独立检查不展示正文。 */
export interface Fact {
  status: string; // 该记录最后一次已保存的状态。
  reason: string; // 阻断或偏差原因，正常时可空。
  ms: number; // 本次耗时或相对运行起点的毫秒数。
  detail?: string; // 仅指公开输出摘要。
}
/** 题库维护者可修改的公开输入、来源、独立标注与版本。 */
export interface Draft {
  title: string; // 题库显示名。
  project: string; // 登记项目编号。
  family: string; // 同源题族，同一批次仅保留一个版本。
  category: string; // 人工设置的缺陷类别。
  difficulty: string; // 供分层分派使用的难度。
  split: string; // 开发集或独立测试集。
  issue?: string; // 关联工单号，直接制题时可省略。
  run?: string; // 关联实际运行编号。
  prompt: string; // 经确认可发送给模型的题面。
  base: string; // 修复前的 Git 提交。
  candidate: string; // 可选待检提交，不与运行同时指定。
  reference: string; // 参考修复提交，留空采用候选运行。
  checks: string[]; // 按已登记的公开检查名记录。
  hidden: string; // 独立检查的登记名。
  marker: string; // 原版预期出现的失败片段。
  query: string; // 两组共用的检索标识符。
  targets: string[]; // 目标文件和从 1 开始的行号。
  symbols: string[]; // 涉及的符号名。
  cause: string; // 用于核对判断的根因描述。
  defects: string[]; // 已复核标准缺陷编号。
  reviewed: boolean; // 维护者已核对全部标注。
  history: string; // 人工选择并冻结的公开历史。
  revision?: string; // 绑定的需求修订号或题目内容摘要。
}
/** 研究索引只包含进度，封卷后另行读取复核记录。 */
export interface Study {
  id: string; // 宿主分配的稳定编号。
  name: string; // 显示名称。
  submitted: number; // 已提交的答卷数。
  pending: number; // 已领取未交卷的数量。
  people: number; // 去重的参与者人数。
  closed: boolean; // 封卷后不可再次提交。
}
/** 题库及实验列表，历史批次独立于本次筛选。 */
export interface Index {
  cases: Entry[]; // 活动与归档题目版本。
  experiments: {
    // 批次进度摘要。
    id: string; // 宿主分配的稳定编号。
    name: string; // 显示名称。
    status: string; // 该记录最后一次已保存的状态。
    mode: string; // 定位、验收或模型修复。
    total: number; // 已计划试次数量。
    done: number; // 当前分派完成情况。
  }[];
  projects: Project[]; // 可用于制题的项目。
  studies: Study[]; // 受控研究列表，开发练习独立保存。
  model?: string; // 当前组模型，留空继承宿主。
}
/** 每组只允许选择服务端接受的维度。 */
export interface Arm {
  guidance?: Strategy | null; // 由自进化任务冻结的触发条件和步骤，普通组没有额外策略。
  id: string; // 宿主分配的稳定编号。
  search: string; // 实际选择的检索提供者。
  validation: string; // 判定放行所需的公开检查。
  workflow: string; // 普通提示或结构化工单流程。
  context_policy: string; // 上下文投影策略。
  review: string; // 关闭、规则或独立模型审阅。
  model: string; // 当前组模型，留空继承宿主。
  repair: boolean; // 最多再依据公开失败返修一轮。
  memory: boolean; // 只注入当前题目的冻结历史。
  collaboration: boolean; // 允许在宿主授权内只读委派。
}
/** 试次聚合只显示有分母的数值。 */
export interface Group {
  id: string; // 宿主分配的稳定编号。
  finished: number; // 已落盘的试次数。
  planned: number; // 计划样本数。
  valid: number; // 是否有效或有效样本数。
  invalid: number; // 材料或评分不可用的次数。
  pending: number; // 尚无最终结果，含运行中和未启动。
  solved: number; // 独立目标和回归共同通过的次数。
  delivered: number; // 在解决基础上获准交付的次数。
  changed_checks: number; // 候选触碰受保护测试的失败数。
  p50: number | null; // 整次耗时中位数，毫秒。
  p95: number | null; // 整次耗时第 95 百分位，毫秒。
  missed: number; // 错误放行数。
  rejected: number; // 错误拒绝数。
  tokens: number; // 已有用量回执的 token 数。
  calls: number; // 已发送模型请求数。
  known_cost: number; // 按本批费用单位累计的已知金额。
  cost_complete: boolean; // 费用是否有完整回执。
  per_success?: number; // 每个成功交付的总摊销成本。
  [field: string]: string | number | boolean | null | undefined;
}
/** 时间线事件的实际序号可直接用于定位运行。 */
export interface Step {
  seq: number; // 对应 Run 内事件序号。
  stage: string; // 出现事件或偏差的阶段。
  run?: string; // 关联实际运行编号。
  name?: string; // 显示名称。
  event: string; // 运行时原始事件类型。
  ms: number; // 本次耗时或相对运行起点的毫秒数。
  ok?: boolean; // 工具是否成功，非工具事件无值。
  step?: number; // 工单策略执行的步骤，从 1 开始。
  status?: string; // 记录执行步骤准备或跳过的原因。
  digest?: string; // 本次工单实际携带的策略摘要，关联签发版本。
  remaining_tools?: number | null; // 发出本次模型请求时剩余的工具次数。
  guidance_applied?: boolean; // 只有实际发出的请求才能确认策略已使用。
  conditions?: { id: string; exact: boolean }[]; // 条件级观察或检查结论。
  missing?: string[]; // 曾出现但本次未匹配到原文的条件。
}
/** 偏差顺序来自原始运行记录。 */
export interface Deviation {
  stage: string; // 出现事件或偏差的阶段。
  reason: string; // 阻断或偏差原因，正常时可空。
  seq?: number; // 对应 Run 内事件序号。
  run?: string; // 关联实际运行编号。
}
/** 同题同次只按稳定 ID 对照，详情含延迟加载的独立证据。 */
export interface Trial {
  guidance_applied?: boolean; // 至少一个实际模型请求携带该策略。
  run_id: string; // 预分配的试次运行编号。
  case_id: string; // 不可变题目版本。
  repeat: number; // 从零开始的重复编号。
  title: string; // 题库显示名。
  strategy: string; // 当前试次所属组。
  ms: number; // 本次耗时或相对运行起点的毫秒数。
  failure?: string; // 首处观察到的偏差。
  valid: boolean; // 是否有效或有效样本数。
  cost?: number; // 已知费用，未知不记为零。
  tokens: number; // 已有用量回执的 token 数。
  calls: number; // 已发送模型请求数。
  patch?: boolean; // 是否形成文件变更。
  target?: boolean; // 独立目标行为是否通过。
  regression?: boolean; // 回归检查状态或是否已登记。
  allowed?: boolean; // 本组是否建议放行。
  truth?: boolean; // 独立行为及回归是否都通过。
  delivery?: boolean; // 是否达到完整交付判据。
  query?: string; // 两组共用的检索标识符。
  matches?: number; // 工具实际返回的命中总数。
  recall?: number; // 前三文件覆盖率。
  hits?: { path: string; line_number: number; line: string }[]; // 按工具顺序保留的命中摘要。
  targets?: string[]; // 目标文件和从 1 开始的行号。
  blocks?: Block[]; // 逐文件差异。
  checks?: Record<string, Fact>; // 按已登记的公开检查名记录。
  conditions?: { id: string; text: string; pass: boolean }[]; // 条件级观察或检查结论。
  deviations?: Deviation[]; // 按发生顺序记录的偏差。
  trace?: { events: Step[] }; // 与实际运行关联的阶段轨迹。
  reviews?: { approve: boolean; findings: string[] }[]; // 不含隐藏评分的审阅意见。
  attempts?: { run: string; status: string; failed: string[] }[]; // 首次修复与可选返修结果。
}
/** 文件差异与可选的变更意图。 */
export interface Block {
  file: string; // 副本内相对路径。
  diff: string; // 统一差异文本。
  intent?: string; // 分组展示时的变更意图。
}
/** 两组按题聚合后的配对差值与有效分母。 */
export interface Pair {
  a: string; // 基准组编号。
  b: string; // 对照组编号。
  metric: string; // 配对比较的主指标。
  changes: string[]; // 实际发生变化的策略维度。
  planned: number; // 计划样本数。
  valid: number; // 是否有效或有效样本数。
  delta: number | null; // 对照组减基准组的题内均值之差。
  ci: number[] | null; // 完整配对时的题级重采样区间。
  outcomes: Record<string, string>; // 每题胜负或持平。
}
/** 版本、预算和试次在预览后固定，只允许切换运行状态。 */
export interface Batch {
  evolution_id?: string | null; // 自进化批次只在所属进化任务中控制。
  id: string; // 宿主分配的稳定编号。
  digest: string; // 用户确认的完整协议指纹。
  environment: string; // 运行环境和评测代码摘要。
  status: string; // 该记录最后一次已保存的状态。
  reason?: string; // 阻断或偏差原因，正常时可空。
  seconds: number; // 已累计的活动秒数。
  control?: string; // 等待试次结束生效的控制请求。
  job?: string; // 本次消费批次的队列记录。
  protocol: {
    // 冻结后的运行协议。
    name: string; // 显示名称。
    mode: string; // 定位、验收或模型修复。
    split: string; // 开发集或独立测试集。
    repeats: number; // 每题每组独立重复次数。
    seed: number; // 平衡执行顺序与重采样用的固定种子。
    groups: Arm[]; // 按组别划分的策略或结果。
    max_seconds: number; // 整批执行时间上限，秒。
    max_model_calls: number; // 模型请求数上限，包含委派和审阅。
    max_known_tokens: number; // 已知用量的停止线。
    max_cost_cents?: number; // 美元分上限，不与积分同时设置。
    max_cost_credits?: number; // 积分上限，不与美元分同时设置。
  };
  schedule: { run_id: string; case_id: string; strategy: string; repeat: number }[]; // 按实际执行次序冻结的试次。
  trials: Trial[]; // 已结算试次及证据引用。
  plans: Record<string, { service: string; model?: string; provider?: string; plugins: string }>; // 各组服务、模型及插件指纹。
  bindings: Record<
    // 各题所用版本、基线和证书。
    string,
    { revision: string; title: string; certificate: string; base: string; builtin: boolean }
  >;
  ledger: {
    // 逐请求预留和结算记录。
    status: string; // 该记录最后一次已保存的状态。
    tokens?: number; // 已有用量回执的 token 数。
    reserve: number; // 本次发单前的费用预留。
    unit?: string; // 最小费用单位，未计价时无值。
    charge?: number; // 有回执时的实际结算金额。
    purpose: string; // 模型调用用途。
    run_id: string; // 预分配的试次运行编号。
  }[];
  summary: { groups: Group[]; pairs: Pair[]; failures: Record<string, number> }; // 按组、配对和偏差汇总。
}

/** 按用户操作调用 path 并将结果跳转到指定 to，失效缓存只重新读取，失败不重放。 */
export function useLabChange() {
  const cache = useQueryClient();
  const navigate = useNavigate();
  return useMutation({
    mutationFn: /* 单次写入返回可导航的编号。 */ (arg: {
      path: string;
      body?: unknown;
      to?: string;
    }) => send<{ id?: string }>(base + arg.path, arg.body ?? {}),
    onSuccess: /* 保留同批次的详情位置。 */ (data, arg) => {
      void cache.invalidateQueries({ queryKey: ['lab'] });
      if (arg.to) void navigate(page + arg.to.replace('{id}', data.id || ''));
    },
    retry: false,
  });
}
/** 展示比例 v，计算缺失时保留横线。 */
export function percent(v: unknown) {
  return typeof v === 'number' ? (v * 100).toFixed(1) + '%' : '—';
}
/** 将维护者输入的 value 解析为去掉空白的多项标注。 */
export function words(value: string) {
  return value
    .split(/[,，\n]/)
    .map(/* 消除粘贴空格。 */ (x) => x.trim())
    .filter(Boolean);
}
