import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { makeIssue, makeProject, makeRun } from '../test/fixtures';
import { RunStatus, StateBreakdown, runSummary } from './RunStatus';

describe('执行、验收与清理状态', /* 用户必须能够区分执行完成与内容通过。 */ () => {
  it('completed 且未验收时明确显示未验收', /* 禁止把模型完成当成通过。 */ () => {
    render(
      <>
        <RunStatus run={makeRun()} />
        <StateBreakdown run={makeRun()} />
      </>,
    );
    expect(screen.getByText('完成 · 未验收')).toBeInTheDocument();
    expect(screen.getByText('未验收')).toBeInTheDocument();
  });
  it('只有已结束、验收通过且清理安全才显示通过', /* 三个事实缺一不可。 */ () => {
    const run = makeRun();
    run.result.validation_status = 'passed';
    expect(runSummary(run).label).toBe('验收通过');
    run.active = true;
    run.phase = 'verification';
    expect(runSummary(run).label).toBe('验收中');
    run.active = false;
    run.result.cleanup_status = 'unknown';
    expect(runSummary(run).label).toBe('需检查清理');
  });
  it('中断和取消中的任务不伪装成成功', /* 服务器重启与清理期间需要明确说明。 */ () => {
    expect(runSummary(makeRun({ interrupted: true })).label).toBe('运行已中断');
    expect(runSummary(makeRun({ active: true, cancelling: true })).label).toBe('正在取消');
  });
});

it('项目测试通过后仍明确等待人工审阅', () => {
  // 测试和人工接受独立，不能用测试绿色结果覆盖未审阅状态。
  const run = makeRun({ project: makeProject() });
  run.result.validation_status = 'passed';
  render(
    <>
      <RunStatus run={run} />
      <StateBreakdown run={run} />
    </>,
  );
  expect(screen.getAllByText('测试通过')).toHaveLength(2);
  expect(screen.getByText('等待审阅')).toBeInTheDocument();
  expect(screen.getByText('审阅')).toBeInTheDocument();
  run.active = true;
  run.phase = 'project_snapshot';
  expect(runSummary(run).label).toBe('整理代码改动');
});

it('工单详情与会话列表只说明项目回归的实际状态', () => {
  // 工单验收仍待执行，公开测试通过不代表条件已修复。
  const run = makeRun({ project: makeProject(), issue: makeIssue() });
  run.result.validation_status = 'passed';
  render(<><RunStatus run={run} /><StateBreakdown run={run} /></>);
  expect(screen.getAllByText('项目回归通过')).toHaveLength(2);
  expect(screen.queryByText('测试通过')).not.toBeInTheDocument();
  expect(runSummary({ ...run, issue: true, project: true }).label).toBe('项目回归通过');
  run.result.validation_status = 'failed';
  expect(runSummary(run).label).toBe('项目回归未通过');
  run.active = true;
  run.phase = 'verification';
  expect(runSummary(run).label).toBe('项目回归中');
});

it('修复阶段明确显示次数，重新测试期间继续展示测试状态', () => {
  // 不能把原模型回答或旧检查通过视为整个任务已完成。
  const run = makeRun({ active: true, source_kind: 'project', phase: 'model_request' });
  run.result.execution_status = 'running';
  run.result.repair_attempts = 1;
  expect(runSummary(run).label).toBe('正在修复 1/2');
  run.phase = 'verification';
  expect(runSummary(run).label).toBe('测试中');
});


it('区分交付失败与无进展收尾，正常任务不继承旧原因', () => {
  // 同一候选在重试时可能发生状态变化，优先检查执行终态。
  const run = makeRun();
  run.result.execution_status = 'failed';
  run.result.stop_reason = 'candidate_changed';
  expect(runSummary(run).label).toBe('验证后补丁已变化');
  run.result.execution_status = 'limit_exceeded';
  run.result.stop_reason = 'batch_rejected';
  expect(runSummary(run).label).toBe('工具批次超出余量，整批未执行');
  run.result.stop_reason = 'max_tool_calls';
  expect(runSummary(run).label).toBe('达到工具次数限制');
  run.result.stop_reason = 'no_progress';
  expect(runSummary(run).label).toBe('多次提醒后仍无进展');
  run.result.execution_status = 'completed';
  expect(runSummary(run).label).not.toBe('多次提醒后仍无进展');
});

it('模型证书错误直接说明原因，同时保持活动和清理状态优先', () => {
  // 用户无需展开诊断即可识别证书问题；活动及清理未确认时不提前显示终态。
  const run = makeRun();
  run.result.execution_status = 'failed';
  run.result.stop_reason = 'model_tls_verification';
  render(<RunStatus run={run} />);
  expect(screen.getByText('模型服务证书校验失败')).toBeInTheDocument();
  run.active = true;
  expect(runSummary(run).label).toBe('运行中');
  run.active = false;
  run.result.cleanup_status = 'unknown';
  expect(runSummary(run).label).toBe('需检查清理');
});
