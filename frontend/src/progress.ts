import type { RunEvent } from './types';

/** 执行阶段来自预算控制器；不从模型生成的自然语言猜测进展。 */
const phases: Record<string, string> = {
  explore: '定位问题', reproduce: '复现问题', edit: '修改代码',
  verify: '验证改动', deliver: '交付', blocked: '执行受阻',
};

/** 仅阶段改变时没有原因码；干预事件提供下一步可理解的处理说明。 */
const reasons: Record<string, string> = {
  repeated_tool: '重复调用，复用已有结果', cycle: '检测到重复操作序列', stalled: '持续探索未获得新证据',
  no_candidate: '预算已过半，尚无源码改动', narrow_scope: '缩小探索范围', tool_reserve: '工具余额不足，优先验证和交付',
  model_reserve: '模型轮次临近上限', time_reserve: '运行时间将用尽', context_reserve: '输入接近上下文上限',
  batch_too_large: '整批未执行，请求减少工具数', verified: '入口已复验，准备交付', no_progress: '多次提醒后仍无进展',
  candidate_changed: '候选补丁已变化，需重新验证',
  entry_unverified: '交付入口未通过验证', delivery_blocked: '复验受阻',
  delivery_reserve: '为入口复验留位', delivery_replan: '保留复验机会，请重新选择操作',
  batch_rejected: '整批超出工具余量，未执行',
};

/** 仅显示宿主确认的交付条件，不从文件名、工具名称或模型答复推断验证结果。 */
const deliveryStates: Record<string, string> = {
  baseline_missing: '基线尚未登记', baseline_invalid: '基线未能复现问题', edit_needed: '基线已复现',
  verify_pending: '候选待复验', verify_failed: '候选复验未通过', comparison_blocked: '公开对照仍有风险',
  coverage_blocked: '验证覆盖不足', review_pending: '可补充验证', candidate_changed: '补丁已变化',
  verified: '当前补丁已复验',
};

/** 仅接受 value 中非负安全整数作为宿主次数或时长，拒绝将缺失值当成零。 */
function count(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;
}

/** 将单条进度 payload 转为标题，区分真实耗尽、可重选和整批拒绝。未知字段不回显。 */
export function progressLabel(payload: RunEvent['payload']): string {
  const { phase, reason, delivery_state: state, batch_size: batch, delivery_stagnant_calls: stagnant } = payload;
  const current = typeof phase === 'string' && Object.hasOwn(phases, phase) ? phases[phase] : '执行进度';
  const delivery = typeof state === 'string' && Object.hasOwn(deliveryStates, state) ? deliveryStates[state] : '';
  let detail = typeof reason === 'string' && Object.hasOwn(reasons, reason) ? reasons[reason] : '';
  if (reason === 'tool_reserve' && payload.remaining_tool_calls === 0) detail = '工具额度已用尽';
  if (reason === 'stalled' && count(stagnant) && stagnant >= 8) detail = '连续 ' + stagnant + ' 次工具调用未推进交付';
  if (reason === 'delivery_blocked' && delivery) detail = delivery;
  if (reason === 'delivery_replan' && count(batch)) detail = '整批 ' + batch + ' 次未执行，保留复验机会';
  if (reason === 'batch_too_large' && count(batch)) detail = '整批 ' + batch + ' 次超额，请减少工具数';
  if (reason === 'batch_rejected' && count(batch)) detail = '整批 ' + batch + ' 次超额，未执行';
  if (reason === 'delivery_reserve' && payload.reserved_tool_calls === 1) detail = '候选待复验，预留 1 次工具';
  // 入口受阻和资源耗尽可以同时发生。只补充尚未在标题中交代的原因。
  const blocker = phase === 'blocked' && detail && delivery && state !== reason && detail !== delivery ? delivery : '';
  return [current, detail || delivery, blocker].filter(Boolean).join(' · ');
}

/** 取 events 中最近的预算快照，扣除后续已登记的工具、轮次与实际经过的秒数。资料不全时隐藏。 */
export function progressSnapshot(events: RunEvent[]) {
  let tools = 0;
  let turns = 0;
  for (let i = events.length - 1; i >= 0; i--) {
    const event = events[i];
    if (event.type === 'tool_requested') tools++;
    if (event.type === 'model_request_started') turns++;
    if (event.type !== 'agent_progress') continue;
    const { remaining_tool_calls: t, remaining_model_turns: m, remaining_seconds: s } = event.payload;
    if (!count(t) || !count(m) || !count(s)) return null;
    const elapsed = Math.floor((events[events.length - 1].elapsed_ms - event.elapsed_ms) / 1000);
    const remaining = Math.max(0, t - tools);
    const title = remaining === 0 && tools > 0 && event.payload.reserved_tool_calls === 1
      ? progressLabel({ ...event.payload, reason: null }) : progressLabel(event.payload);
    return { title, tools: remaining, turns: Math.max(0, m - turns),
      seconds: Math.max(0, s - elapsed) };
  }
  return null;
}
