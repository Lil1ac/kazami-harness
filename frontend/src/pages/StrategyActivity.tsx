import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link } from 'react-router';
import { errorMessage, request } from '../api';
import { base, label } from './labData';
import type { StrategyImpact } from './evolution';

const size = 20; // 每页最多回查二十轮真实工单，不遍历全部日志。

/** 展示 id 对应策略的签发记录。观测按轮次计数，未能读到运行事件时保留空值。 */
export function StrategyActivity({ id }: { id: string }) {
  const [offset, seek] = useState(0); // 与后端一致，使用从零开始的行偏移。
  const query = useQuery({
    queryKey: ['lab', 'strategy-activity', id, offset],
    queryFn: /* 仅取本页可见记录，离开时取消。 */ ({ signal }) => request<StrategyImpact>(
      base + '/evolutions/' + encodeURIComponent(id) + '/impact?offset=' + offset + '&limit=' + size, { signal }),
    retry: false,
  });
  const rows = query.data?.items ?? [];
  const observed = rows.filter(/* 区分未知和已核对零次。 */ row => row.feedback != null);
  const used = observed.filter(/* 统计至少一次使用的轮次。 */ row => row.feedback!.triggered > 0).length;
  return <section className="lab-panel" aria-label="实际工单使用记录">
    <div className="lab-row">
      <h3>实际工单使用记录</h3>
      <button type="button" disabled={query.isFetching}
        onClick={/* 以本次页码重新读取，不发起模型请求。 */ () => void query.refetch()}>刷新记录</button>
    </div>
    {query.isPending && <p role="status">核对执行事件…</p>}
    {query.error && <p role="alert">{errorMessage(query.error)}</p>}
    {query.data && !query.error && <>
      {!rows.length ? <p>本页暂无可见记录。</p> : <>
        <p className="evo-muted">
          本页签发 {rows.length} 轮，已核对 {observed.length} 轮，其中 {used} 轮实际触发。
          返修单独计数，日常工单的结果不能证明策略提升。
        </p>
        {rows.map(/* 指向原工单和运行，人工反馈与执行事实分列。 */ row =>
          <div className="lab-row" key={row.run}>
            <Link to={'/issues/' + row.issue}>工单 {row.issue.slice(0, 8)}</Link>
            <span>v{row.epoch}</span>
            {row.feedback ? <>
              <Link to={'/runs/' + row.run}>使用 {row.feedback.triggered} / {row.feedback.calls} 次</Link>
              <span>{row.feedback.kind === 'excluded' ? row.feedback.reason :
                row.feedback.kind === 'success' ? '行为验收通过' : row.feedback.tags.join(' · ')}</span>
              {row.feedback.tokens !== null && <span>{row.feedback.tokens.toLocaleString('zh-CN')} token</span>}
            </> : <span>{label(row.status)} · 触发情况未知</span>}
            <span>{row.adopted ? '已采纳' : row.decision ? label(row.decision) : '未决定'}</span>
          </div>)}
      </>}
    </>}
    {(query.data?.more || offset > 0) && <div className="lab-row">
      <button type="button" disabled={offset === 0 || query.isFetching}
        onClick={/* 回到上一页。 */ () => seek(offset - size)}>上一页</button>
      <span>第 {offset / size + 1} 页</span>
      <button type="button" disabled={!query.data?.more || query.isFetching}
        onClick={/* 仅在有更多回执时翻页。 */ () => seek(offset + size)}>下一页</button>
    </div>}
  </section>;
}
