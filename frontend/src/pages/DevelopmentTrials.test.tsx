import { fireEvent, render, screen, within } from '@testing-library/react';
import { expect, it } from 'vitest';
import { DevelopmentTrials, type Development } from './DevelopmentTrials';
import { progressLabel, progressSnapshot } from '../progress';
import type { RunEvent } from '../types';

/** 每组独立的简短样本；返回值含两个不同的评分批次，便于检查切换时的分母。 */
function sample(): Development {
  const row = {
    case: 'issue-123', repeat: 1, report: 'first', model: 'qwen4', valid: true, resolved: true,
    responses: { qwen4: 11, 'qwen4-35b-a3b': 1 },
    delivered: false, verified: false, stop: 'max_tool_calls', calls: 12, reconnects: 1,
    tools: 40, tokens: 1200, complete: true, peak: 200, cached: 850, uncached: 70, rereads: 1, seconds: 123,
  };
  return { requested: 'ecnu-plus', base: 'abc', candidate: 'def', trials: [
    { ...row, batch: 'dev', arm: 'C' },
    { ...row, batch: 'paired', arm: 'D', report: 'pair', verified: true, delivered: true, stop: 'final_answer' },
    { ...row, batch: 'diagnosis', arm: 'B', report: 'extra', valid: false, cached: null, uncached: null },
  ] };
}

it('只统计当前批次，补丁与正常交付分开显示', /* 初始对照和校准不得混表。 */ () => {
  render(<DevelopmentTrials data={sample()} />);
  const metrics = within(screen.getByRole('region', { name: '开发集指标' }));
  expect(metrics.getAllByText('1/1')).toHaveLength(4);
  expect(metrics.getByText('D · 优化版')).toBeVisible();
  fireEvent.change(screen.getByLabelText('选择开发批次'), { target: { value: 'dev' } });
  expect(metrics.getAllByText('1/1')).toHaveLength(2);
  expect(metrics.getAllByText('0/1')).toHaveLength(2);
  fireEvent.click(screen.getByText(/逐题明细/));
  expect(screen.getByText('qwen4-35b-a3b × 1')).toBeVisible();
  expect(screen.getByText('未交付')).toBeVisible();
  expect(screen.getByText('未验证')).toBeVisible();
  expect(screen.getByText('工具用尽')).toBeVisible();
  fireEvent.change(screen.getByLabelText('选择开发批次'), { target: { value: 'diagnosis' } });
  expect(metrics.getByText(/B′/)).toBeVisible();
  expect(screen.getByText('— / —')).toBeVisible();
  expect(screen.getByRole('link')).toHaveAttribute('href', '/api/lab/versions/download/trials');
});

it('进度快照按后续实际请求扣减，建连不重复扣模型轮次', /* 模拟同一时间线上真实提交的序号。 */ () => {
  const items = ['agent_progress', 'model_request_started', 'model_connect_retry', 'tool_requested'].map(
    /* 构造类型 type 和序号 i 对应的运行事件。 */ (type, i): RunEvent => ({
      type, run_id: 'test', schema_version: 1, seq: i + 1, time_utc: '', elapsed_ms: 1000 * i,
      payload: i === 0 ? { phase: 'verify', reason: 'tool_reserve',
        remaining_tool_calls: 3, remaining_model_turns: 5, remaining_seconds: 120 } : {},
    }));
  expect(progressSnapshot(items)).toMatchObject({ tools: 2, turns: 4, seconds: 117 });
  expect(progressLabel({ phase: 'verify', reason: 'tool_reserve' })).toContain('优先验证');
  expect(progressSnapshot(items.slice(1))).toBeNull();
});
