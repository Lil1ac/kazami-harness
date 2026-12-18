import { useState } from 'react';
import { Link } from 'react-router';
import type { FailureAnalysis } from './evolution';
import { page, percent } from './labData';

/** 按快照 analysis 中的 run 跳转，后端在所指批次内重新核对试次归属。 */
function tracePath(analysis: FailureAnalysis, run: string) {
  const batch = analysis.origins[run].batch_id;
  return batch
    ? page + 'report&id=' + encodeURIComponent(batch) + '&trial=' + encodeURIComponent(run)
    : '/runs/' + encodeURIComponent(run);
}

/** 从 analysis 读取 run 的公开计数。单例与簇代表共用展示，未知额度不按 0 次处理。 */
function TraceFacts({ analysis, run }: { analysis: FailureAnalysis; run: string }) {
  const trace = analysis.representatives[run];
  return (
    <div className="evo-trace">
      <div className="evo-metrics">
        <b>{trace.result}</b>
        <Link to={tracePath(analysis, run)} title={run}>
          查看轨迹 {run.slice(0, 8)}
        </Link>
      </div>
      <div className="evo-metrics">
        <span>可干预请求 {trace.requests} 次</span>
        <span>工具回执 {trace.tools} 次</span>
        <span>成功写入 {trace.writes} 次</span>
        {trace.first_request_after_write !== null && (
          <span>写入后首个可干预请求为第 {trace.first_request_after_write} 次</span>
        )}
        <span>最多连续定位失败 {trace.max_lookup_failures} 次</span>
        <span>写入后最多连续读取或检索 {trace.max_reads_after_write} 次</span>
        <span>
          末次请求剩余工具额度{' '}
          {trace.last_remaining_tools === null ? '未知' : trace.last_remaining_tools + ' 次'}
        </span>
      </div>
    </div>
  );
}

/** analysis 是本代生成前的冻结分布。仅在展开时加载单例和成员链接，控制多代长报告的页面规模。 */
export function EvolutionPatterns({ analysis }: { analysis: FailureAnalysis }) {
  const [expanded, setExpanded] = useState(false); // 只在本地展开，不会触发评测请求。
  const { clusters, failed, unassigned } = analysis;
  if (!failed) return <p className="evo-muted">暂无有效的失败轨迹。</p>;
  return (
    <details
      className="evo-patterns"
      onToggle={/* 沿用浏览器的键盘和焦点行为。 */ (e) => setExpanded(e.currentTarget.open)}
    >
      <summary>
        失败模式 · {failed} 条失败轨迹 · {clusters.length} 簇 · {unassigned} 条未归组
      </summary>
      {expanded && (
        <div className="evo-distribution">
          {clusters.map(
            /* 分母包含所有未归组的失败，同一题重复运行只计入轨迹数。 */ (cluster) => (
              <details className="evo-cluster" key={cluster.id}>
                <summary>
                  <span className="evo-pattern-heading">
                    <span>
                      <b className={cluster.id === analysis.target ? 'evo-target' : ''}>
                        {cluster.id}
                        {cluster.id === analysis.target && ' · 优先分析'}
                      </b>{' '}
                      {cluster.label}
                    </span>
                    <span>
                      {cluster.count} 条 · {cluster.families} 个题族
                    </span>
                    <meter
                      aria-label={cluster.id + ' ' + cluster.label + '占全部失败的比例'}
                      min={0}
                      max={failed}
                      value={cluster.count}
                    />
                    <span>{percent(cluster.count / failed)}</span>
                  </span>
                </summary>
                <div className="evo-cluster-body">
                  <div className="evo-metrics">
                    <span>代表轨迹</span>
                    {cluster.losses > 0 && (
                      <span className="evo-warn">
                        已确认退化 {cluster.losses} 条，涉及 {cluster.loss_families} 个题族
                      </span>
                    )}
                    {cluster.triggered > 0 && <span>已有 {cluster.triggered} 条触发过策略</span>}
                  </div>
                  <TraceFacts analysis={analysis} run={cluster.representative} />
                  <details>
                    <summary>全部 {cluster.count} 条轨迹</summary>
                    <div className="evo-metrics">
                      {cluster.members.map(
                        /* 按运行编号定位，不展示原始请求、题面或工具参数。 */ (run) => (
                          <Link to={tracePath(analysis, run)} key={run} title={run}>
                            {run.slice(0, 8)}
                          </Link>
                        ),
                      )}
                    </div>
                  </details>
                </div>
              </details>
            ),
          )}
          {unassigned > 0 && (
            <details className="evo-cluster" open={!clusters.length}>
              <summary>保留 {unassigned} 条单例</summary>
              <div className="evo-cluster-body">
                {analysis.singles.map(
                  /* 单例仍可参加反馈，每条都保留原始运行入口。 */ (run) => (
                    <TraceFacts key={run} analysis={analysis} run={run} />
                  ),
                )}
              </div>
            </details>
          )}
        </div>
      )}
    </details>
  );
}
