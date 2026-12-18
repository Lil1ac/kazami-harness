import { Alert } from 'antd';
import { duration, executionFailureLabel } from '../format';
import type { RepairExecution, RepairReport } from '../types';

const sources = { registered: '项目登记', discovered: '自动发现', none: '未发现测试入口' }; // 测试入口来源，同通过状态独立。
const changes = { added: '新增', modified: '修改', deleted: '删除', renamed: '重命名' }; // 相对固定基线的变化。

/** 按真实回执 result 展示 label 对应的一次进程，未运行和空套件均不能贡献通过结果。 */
function Execution({ label, result }: { label: string; result: RepairExecution | null }) {
  if (!result) return <span className="muted">{label} · 未执行</span>;
  const state =
    result.status === 'passed'
      ? '通过'
      : result.status === 'failed'
        ? '未通过'
        : executionFailureLabel(result.reason) || '执行异常';
  return (
    <details>
      <summary>
        {label} · {state} · {duration(result.elapsed_ms)}
      </summary>
      <p className="muted">
        {result.exit_code === null ? '无退出码' : '退出码 ' + result.exit_code}
        {result.truncated ? ' · 已截断' : ''}
      </p>
      {result.output && <pre>{result.output}</pre>}
    </details>
  );
}

/** 展示报告中的模型解释与真实证据，readOnly 为真时隐藏当前工作树的批准提示。 */
export function RepairEvidence({
  report,
  readOnly,
}: {
  report: RepairReport; // 当前候选的只读报告。
  readOnly: boolean; // 历史轮次和已批准的版本只回看证据。
}) {
  const { analysis, commands, files, test_files: tests } = report;
  const stop = executionFailureLabel(report.stop_reason);
  return (
    <div className="issue-report">
      {(analysis.cause || analysis.change || analysis.risk) && (
        <section className="issue-explanation">
          <h3>Agent 修复说明</h3>
          {analysis.cause && (
            <div>
              <b>根因</b>
              <p>{analysis.cause}</p>
            </div>
          )}
          {analysis.change && (
            <div>
              <b>改动</b>
              <p>{analysis.change}</p>
            </div>
          )}
          {analysis.risk && (
            <div>
              <b>风险</b>
              <p>{analysis.risk}</p>
            </div>
          )}
        </section>
      )}
      {!!report.outside?.length && <Alert type="error" title="请返修越界文件"
        description={report.outside.map(/* 包括重命名的源路径。 */ (path) => <p key={path}><code>{path}</code></p>)} />}
      {!!files.length && (
        <details>
          <summary>
            变更文件 · {files.length} 个，含测试 {tests.length} 个
          </summary>
          {files.map(
            /* 真实差异由 Git 快照给出。 */ (file) => (
              <p key={file.path}>
                {changes[file.status]}　<code>{file.previous_path && file.previous_path + ' → '}{file.path}</code>
              </p>
            ),
          )}
        </details>
      )}
      <section>
        <h3>执行记录</h3>
        <p className="muted">
          {sources[report.source]} · 自动返修 {report.repair_attempts} 次
        </p>
        {report.command && <code>{report.command}</code>}
        {report.mode === 'standard' && <Execution label="修复前" result={report.baseline} />}
        {report.baseline_run && report.baseline_run !== report.run_id && (
          <a href={'/runs/' + report.baseline_run}>查看修复前测试的来源</a>
        )}
        {report.build_command && (
          <>
            <code>{report.build_command}</code>
            {!report.build_attempts.length && <Execution label="项目构建" result={null} />}
            {report.build_attempts.map(
              /* 只引用真实执行过构建的轮次。 */ (item) => (
                <div key={item.run_id + '-' + item.attempt}>
                  <Execution
                    label={item.attempt ? '返修 ' + item.attempt + ' 后构建' : '首次构建'}
                    result={item.result}
                  />
                  {item.run_id !== report.run_id && (
                    <a href={'/runs/' + item.run_id}>查看构建记录</a>
                  )}
                </div>
              ),
            )}
          </>
        )}
        {report.attempts.length ? (
          report.attempts.map(
            /* 按实际执行顺序保留失败。 */ (item, index) => (
              <div key={index}>
                <Execution
                  label={item.attempt ? '返修 ' + item.attempt + ' 后回归' : '首次回归'}
                  result={item.result}
                />
                {item.run_id !== report.run_id && (
                  <a href={'/runs/' + item.run_id}>查看审批前的测试记录</a>
                )}
              </div>
            ),
          )
        ) : (
          <Execution label="项目回归" result={report.regression} />
        )}
        {!!report.attempts.length && !report.regression && <p>本轮未执行回归。</p>}
        {!!commands.length && (
          <details>
            <summary>工具命令 · {commands.length} 条</summary>
            {commands.map(
              /* 不把模型输出或受理消息当作真实成功。 */ (item, index) => (
                <p key={index}>
                  {item.ok ? '成功' : '未通过'} · {item.exit_code ?? '无退出码'}　
                  <code>{item.command}</code>
                  {item.run_id !== report.run_id && (
                    <a href={'/runs/' + item.run_id}>查看命令记录</a>
                  )}
                </p>
              ),
            )}
          </details>
        )}
        {stop && <p>{stop}</p>}
      </section>
      {!!(report.unverified.length + report.gaps.length) && (
        <section className="issue-unverified">
          <h3>尚未逐项验证的行为与风险</h3>
          <ul>
            {[...report.unverified, ...report.gaps].map(
              /* 缺少独立证据的行为仍需人工核对。 */ (item, i) => (
                <li key={i}>{item}</li>
              ),
            )}
          </ul>
        </section>
      )}
      {report.accepted && <span>已由人工确认未验证项。</span>}
      {!readOnly && report.blocked && <Alert type="warning" title={report.blocked} />}
    </div>
  );
}
