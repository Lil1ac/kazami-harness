/** 行为对照只解释宿主返回的枚举，避免将观察值、来源或原始脚本混入页面。 */
export const pairLabels = {
  result: {
    passed: '通过', failed: '未通过', missing: '未覆盖', stale: '已失效', error: '执行异常', pending: '待验证',
  }, // 两个观察分别判定，不能互相推断。
  kind: { preserve: '保持原有行为', repair: '一并修复', none: '' }, // 仅在已登记时解释相邻行为的目标。
  timing: { before: '首次源码修改前登记', after: '首次源码修改后登记', unknown: '登记时序未知' }, // 以当前证据版本为准。
  reason: {
    none: '', absent: '未提供相邻证据', duplicate: '观察项重复', unlocated: '公开依据无法定位',
    invalid: '证据无效', removed: '重登后移除观察项', changed: '重登后条件变化',
    execution: '执行异常', stale: '证据已失效',
  }, // 缺口和重登变化只解释证据本身，不影响独立评分。
} as const;

/** 单个试次的脱敏对照回执，旧试次缺省整项。 */
export interface BehaviorPair {
  primary: keyof typeof pairLabels.result; // 主例在当前候选上的结果。
  neighbor: keyof typeof pairLabels.result; // 相邻行为独立的验证结果。
  kind: keyof typeof pairLabels.kind; // 相邻行为需保持、修复或尚未登记。
  timing: keyof typeof pairLabels.timing; // 当前版本登记相对首次源码修改的先后。
  reason: keyof typeof pairLabels.reason; // 证据缺口或重登变更，none 表示无额外说明。
  version: number; // 当前证据版本，从 1 开始。
  feedback: boolean; // 仅说明是否曾发出差异提示，不推断模型已接收或修正。
}

/** 校验接口值 value 的七个展示字段；缺失或越界时不展示、不提供对照下载入口。 */
export function isBehaviorPair(value: unknown): value is BehaviorPair {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false;
  const { primary, neighbor, kind, timing, reason, version, feedback } = value as Partial<BehaviorPair>;
  return typeof primary === 'string' && Object.hasOwn(pairLabels.result, primary)
    && typeof neighbor === 'string' && Object.hasOwn(pairLabels.result, neighbor)
    && typeof kind === 'string' && Object.hasOwn(pairLabels.kind, kind)
    && typeof timing === 'string' && Object.hasOwn(pairLabels.timing, timing)
    && typeof reason === 'string' && Object.hasOwn(pairLabels.reason, reason)
    && typeof version === 'number' && Number.isSafeInteger(version) && version > 0
    && typeof feedback === 'boolean';
}

/** 根据已校验的 pair 返回当前版本的简要结果、补充原因和时序；失效或异常只解释一次。 */
export function pairSummary(pair: BehaviorPair) {
  const { primary, neighbor, reason, timing, feedback, version, kind } = pair;
  const results = [primary, neighbor];
  const repeated = (reason === 'execution' && results.includes('error'))
    || (reason === 'stale' && results.includes('stale'));
  const brief = '主例' + pairLabels.result[primary] + ' · 相邻行为' + pairLabels.result[neighbor];
  const cause = repeated ? '' : pairLabels.reason[reason];
  const metadata = ['证据版本 ' + version, pairLabels.timing[timing], feedback ? '已发出差异提示' : '未发出差异提示'].join(' · ');
  return { brief, cause, metadata, detail: [brief, pairLabels.kind[kind], cause, metadata].filter(Boolean).join(' · ') };
}

/** 仅使用入口回执的汇总项，不将断言名、期望值、绝对路径或补丁内容投影到摘要。 */
export interface BehaviorEvidence {
  checks: number; // 当前脚本登记的验收项数，不是官方测试数。
  baseline_failures: number; // 基线与预期不符的项数。
  preserved: number; // 基线已通过且在同一候选上保持通过的项数。
  patch_sha256?: string | null; // 尚未复验时为空，不把初始保持数零展示为失败。
  risks: string[]; // 只解释宿主已定义的风险码。
  weakening: boolean; // 验收可能放宽的提示，不能替代实际复验或评分结论。
  review: 'none' | 'requested' | 'supplemented' | 'limited'; // 是否建议或已完成补充验证。
}

/** 风险只描述可观察到的差异，不判断用例作者的意图。 */
const riskLabels: Record<string, string> = {
  criteria_removed: '验收项减少', expectation_changed: '预期或检查类别变化',
  weaker_check: '同一补丁更换用例后才通过', coarse_result: '只核对了真假值',
  missing_control: '缺少已有行为对照', entry_changed: '两次调用的入口不同',
  entry_unobserved: '未确认相同入口',
};

/** 把未知来源的 value 限定为可展示的数字和枚举。缺少回执返回 null，风险与补充状态分开保留。 */
export function behaviorSummary(value: unknown) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const { checks, baseline_failures: failures, preserved, risks, review, weakening, patch_sha256 } =
    value as Partial<BehaviorEvidence>;
  const counts: string[] = [];
  if (typeof checks === 'number' && Number.isSafeInteger(checks) && checks > 0) {
    counts.push('验收 ' + checks + ' 项');
    if (typeof failures === 'number' && Number.isSafeInteger(failures) && failures >= 0 && failures <= checks) {
      counts.push('基线未通过 ' + failures + ' 项');
      const existing = checks - failures;
      if (existing && typeof patch_sha256 === 'string' && /^[a-f0-9]{64}$/.test(patch_sha256)
          && typeof preserved === 'number' && Number.isSafeInteger(preserved) && preserved >= 0 && preserved <= existing)
        counts.push('已有行为保持 ' + preserved + '/' + existing);
    }
  }
  const notes = new Set<string>();
  if (weakening === true) notes.add('验收条件可能放宽');
  if (Array.isArray(risks)) {
    for (const risk of risks)
      if (typeof risk === 'string' && Object.hasOwn(riskLabels, risk)) notes.add(riskLabels[risk]);
  }
  const status = review === 'requested' ? '建议补充验证' : review === 'supplemented' ? '已补充验证'
    : review === 'limited' ? '未确认补充验证' : '';
  const detail = [counts.join(' · '), [...notes].join('、'), status].filter(Boolean).join(' · ');
  return detail ? { detail, brief: status || [...notes][0] || counts[0] } : null;
}

/** 返回命令回执 result 的行为摘要。含对照字段即限制原文展示，损坏值不能退回到旧回执。 */
export function toolBehavior(result: unknown) {
  const data = (result as { data?: { behavior?: unknown; behavior_pair?: unknown } } | null)?.data;
  if (data && Object.hasOwn(data, 'behavior_pair')) {
    if (!isBehaviorPair(data.behavior_pair)) return { paired: true, brief: '行为对照不可用', detail: '行为对照不可用' };
    const { brief, detail } = pairSummary(data.behavior_pair);
    return { paired: true, brief, detail };
  }
  const summary = behaviorSummary(data?.behavior);
  return summary && { paired: false, ...summary };
}
