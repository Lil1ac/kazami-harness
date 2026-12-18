import { Tag } from 'antd';
import { useId } from 'react';
import { contextActionLabel, formatContextBytes } from '../context';
import type { ContextView, WorkSummary } from '../types';

/** 摘要字段只作为历史工作记录展示，宿主验收状态继续单独显示。 */
const summaryLabels: Record<keyof WorkSummary, string> = {
  goal: '历史目标',
  decisions: '已有决策',
  changes: '已有修改',
  evidence: '历史证据',
  open_issues: '未解决问题',
  next_steps: '待办',
};

/** 展示持久化输入变换与证据引用；不推断摘要代表本轮测试通过。 */
export function CompressionActions({ context }: { context: ContextView }) {
  const headingId = useId(); // 同屏可能展开多轮或子运行，各自关联本区标题。
  const actions = context.actions ?? []; // 旧记录不从配置补造事件。
  // 按稳定编号解析父任务和折叠记录，即使多个任务同名也能对应正确的范围。
  const titles = new Map(context.scopes.map((scope) => [scope.scope_id, scope.title]));
  return (
    <section className="context-compression" aria-labelledby={headingId}>
      <h3 id={headingId}>上下文压缩记录</h3>
      {context.scopes.length > 0 && (
        <section aria-label="子任务范围">
          <h4>子任务范围</h4>
          {context.scopes.map(/* 一个回执对应同一范围的最新状态。 */ (scope) => (
            <details key={scope.scope_id} className="context-action">
              <summary>{scope.title} <Tag>{scope.result === null ? '进行中' : '已结束'}</Tag></summary>
              {scope.parent_id && <p>父任务 · {titles.get(scope.parent_id)}</p>}
              {scope.task_id && <p>清单项 · {scope.task_id}</p>}
              {scope.result && <p>{scope.result}</p>}
              {scope.reference && <code>{scope.reference}</code>}
            </details>
          ))}
        </section>
      )}
      {context.reads.length > 0 && (
        <details className="context-action">
          <summary>
            原文回读（{(context.read_count ?? 0) > context.reads.length ? '最近 ' : ''}
            {context.reads.length} 条记录）
          </summary>
          {context.reads.map(/* 事件序号标识每次实际取回的字节页。 */ (read) => (
            <p key={read.seq}>事件 #{read.seq} · 字节 [{read.offset}, {read.next_offset}) · <code>{read.reference}</code></p>
          ))}
        </details>
      )}
      {context.offload_count != null && context.read_count != null && context.deduplicate_count != null && (
        <p>
          外置 {context.offload_count} 次 · 回读 {context.read_count} 页 · 去重 {context.deduplicate_count} 次
        </p>
      )}
      {context.action_count !== undefined && (
        <p className="muted">
          已记录 {context.action_count} 次变换 · 摘要调用 {context.summary_calls ?? 0} 次
          {context.action_count > actions.length ? ' · 当前展示最近 ' + actions.length + ' 条' : ''}
        </p>
      )}
      {!actions.length && <p className="muted">此记录没有可展示的压缩事件。</p>}
      {actions.map(
        /* 固定范围和来源摘要使刷新仍指向同一原始证据。 */ (action, index) => (
          <details
            className="context-action"
            key={action.kind + ':' + action.reference + ':' + index}
          >
            <summary>
              <Tag color={action.kind === 'summary_failed' ? 'warning' : undefined}>
                {contextActionLabel(action.kind, action.reason)}
              </Tag>
              {formatContextBytes(action.before_bytes)} → {formatContextBytes(action.after_bytes)}
            </summary>
            <p className="muted">
              原始消息范围 [{action.source_start}, {action.source_end}) · 拟请求第{' '}
              {action.model_turn} 轮
            </p>
            {action.scope_id && <p>子任务 · {titles.get(action.scope_id)}</p>}
            {action.duplicate_of != null && <p>与原始消息 #{action.duplicate_of} 的输出相同</p>}
            <p className="muted">
              证据引用：<code>{action.reference}</code>
            </p>
            {action.reason && !['input_budget', 'command_excerpt', 'read_checkpoint'].includes(action.reason) && (
              <p className="stop-reason">
                {action.reason === 'inherited'
                  ? '来源已核验，复用前轮摘要，未额外调用模型。'
                  : '原因：' + action.reason}
              </p>
            )}
            {action.summary && (
              <dl className="context-summary">
                {(Object.keys(summaryLabels) as (keyof WorkSummary)[]).map(
                  /* 整理内容只按纯文本渲染，保留与宿主事实的边界。 */ (key) => (
                    <div key={key}>
                      <dt>{summaryLabels[key]}</dt>
                      <dd>
                        {typeof action.summary![key] === 'string' ? (
                          action.summary![key]
                        ) : (
                          <ul>
                            {(action.summary![key] as string[]).map(
                              /* 同一字段允许重复条目，索引只用于展示。 */ (text, item) => (
                                <li key={item}>{text}</li>
                              ),
                            )}
                          </ul>
                        )}
                      </dd>
                    </div>
                  ),
                )}
              </dl>
            )}
          </details>
        ),
      )}
    </section>
  );
}
