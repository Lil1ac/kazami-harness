import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router';
import { afterEach, expect, it, vi } from 'vitest';
import { EvaluationsPage } from './EvaluationsPage';

const reportId = '00000000-0000-4000-a000-000000000001'; // 离线样例报告，不对应真实评测。
const runId = '00000000-0000-4000-a000-000000000002'; // 多次刷新时仍然指向同一试次。
const summary = {
  id: reportId, name: '公开示例行为对照', mode: 'scripted', model: 'offline', created_at: '2026-01-01T00:00:00Z',
  state: 'completed', experiment: { split: 'dev', repeats: 1 }, summary: { groups: [], paired: [] },
}; // 列表不携带逐次证据。
const pair = {
  primary: 'passed', neighbor: 'failed', kind: 'preserve', timing: 'before', reason: 'none', version: 1, feedback: true,
}; // 主例修好，但相邻行为没有保持。

/** 按 pairData 构造一份只含状态的合成试次，模拟入口信息和独立评分均来自服务端的情形。 */
function sample(pairData: object) {
  return {
    run_id: runId, case_id: '公开样例', repeat: 0, strategy: '候选', run_available: false,
    execution_status: 'failed', stop_reason: 'entry_unverified', success: false, grade: { status: 'not_scored' },
    known_tokens: 0, usage_complete: true,
    entry: { status: 'unverified', entry_kind: 'self', behavior_pair: pairData },
  };
}

/** 从真实列表路由打开合成报告。read 每次返回当前试次，返回值记录所有请求，禁止访问网络。 */
async function openReport(read: () => object[]) {
  const fetcher = vi.fn(/* 只模拟 HTTP 边界，页面与接口函数都使用产品代码。 */ async (path: string, init?: RequestInit) => {
    if ((init?.method ?? 'GET') !== 'GET') throw new Error('不允许写入');
    if (path === '/api/evaluations') return Response.json({ items: [summary], unreadable: 0 });
    if (path === '/api/evaluations/' + reportId) return Response.json({ ...summary, trials: read() });
    throw new Error('意外请求');
  });
  vi.stubGlobal('fetch', fetcher);
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter initialEntries={['/evaluations']}>
      <Routes><Route path="/evaluations/:evaluationId?" element={<EvaluationsPage />} /></Routes>
    </MemoryRouter>
  </QueryClientProvider>);
  fireEvent.click(await screen.findByRole('link', { name: summary.name }));
  fireEvent.click(await screen.findByText(/公开样例 · 候选 · 第 1 次/));
  return fetcher;
}

afterEach(/* 每个样例单独接管请求边界。 */ () => vi.unstubAllGlobals());

it('从评测列表打开并分开呈现主例、相邻行为和独立评分', /* 自验单项通过不能覆盖另一项失败。 */ async () => {
  await openReport(/* 模拟只读的冻结试次。 */ () => [sample(pair)]);
  const evidence = screen.getByRole('region', { name: '主例与相邻行为' });
  expect(evidence).toBeVisible();
  expect(within(evidence).getByText('主例')).toBeVisible();
  expect(within(evidence).getByText('通过')).toBeVisible();
  expect(within(evidence).getByText('相邻行为')).toBeVisible();
  expect(within(evidence).getByText('未通过')).toBeVisible();
  expect(evidence).toHaveTextContent('保持原有行为');
  expect(evidence).toHaveTextContent('首次源码修改前登记');
  expect(evidence).toHaveTextContent('证据版本 1');
  expect(evidence).toHaveTextContent('已发出差异提示');
  expect(screen.getByText(/交付未通过 · 独立评分未评分/)).toBeVisible();
});

it('刷新打开中的试次并通过受控链接导出当前报告', /* 同一编号重登后，新证据覆盖先前状态。 */ async () => {
  let current: object = pair;
  const requests = await openReport(/* 每次 GET 读取当前落盘版本。 */ () => [sample(current)]);
  current = { ...pair, neighbor: 'missing', kind: 'none', reason: 'duplicate', timing: 'after', version: 2, feedback: false };
  fireEvent.click(screen.getByRole('button', { name: '刷新报告' }));
  expect(await screen.findByText(/证据版本 2/)).toBeVisible();
  const evidence = screen.getByRole('region', { name: '主例与相邻行为' });
  expect(evidence).toHaveTextContent('未覆盖');
  expect(evidence).toHaveTextContent('观察项重复');
  expect(evidence).toHaveTextContent('首次源码修改后登记');
  expect(evidence).toHaveTextContent('未发出差异提示');
  expect(evidence).not.toHaveTextContent('保持原有行为');
  const link = screen.getByRole('link', { name: '导出行为对照 JSON' });
  expect(link).toHaveAttribute('download');
  expect(link).toHaveAttribute('href', '/api/evaluations/' + reportId + '/behavior-pairs.json');
  expect(requests.mock.calls.map(/* 仅读取列表一次、同一详情两次。 */ ([path]) => path)).toEqual([
    '/api/evaluations', '/api/evaluations/' + reportId, '/api/evaluations/' + reportId,
  ]);
});

it('失效和未决各自标识，额外回传的原文不会出现在对照试次中', /* 联动检查折叠内容和可见节点。 */ async () => {
  const raw = '原文不得显示';
  const trial = sample({ ...pair, primary: 'stale', neighbor: 'pending', kind: 'repair', timing: 'unknown',
    reason: 'changed', version: 3, expected: raw });
  await openReport(/* 故意模拟服务误带入口原文，页面仍只读状态。 */ () => [{
    ...trial, grade: { status: 'failed', stdout: raw }, host_entry: { status: 'error', output: raw },
    entry: { ...trial.entry, files: [raw], next_action: raw, repro_paths: [raw],
      baseline: { status: 'failed', command: raw }, candidate: { status: 'error', output: raw,
        observations: { operation: { actual: raw, expected: raw } } } },
  }]);
  const evidence = screen.getByRole('region', { name: '主例与相邻行为' });
  expect(evidence).toHaveTextContent('已失效');
  expect(evidence).toHaveTextContent('待验证');
  expect(evidence).toHaveTextContent('一并修复');
  expect(evidence).toHaveTextContent('重登后条件变化');
  expect(evidence).toHaveTextContent('登记时序未知');
  expect(screen.getByText(/交付未通过 · 独立评分未通过/)).toBeVisible();
  expect(screen.getByText(/独立入口复核 · 执行异常/)).toBeVisible();
  expect(document.body).not.toHaveTextContent(raw);
  expect(document.body).not.toHaveTextContent('交付文件');
  expect(document.querySelector('pre')).toBeNull();
});

it.each([
  ['absent', '未提供相邻证据'], ['unlocated', '公开依据无法定位'], ['invalid', '证据无效'],
  ['removed', '重登后移除观察项'], ['execution', '执行异常'], ['stale', '已失效'],
])('按白名单显示缺口或重登原因 %s，避免重复结果', /* 只解释当前证据，不据此推断评分。 */ async (reason, label) => {
  const neighbor = reason === 'execution' ? 'error' : reason === 'stale' ? 'stale' : 'missing';
  await openReport(/* 单项缺口不应改变主例。 */ () => [sample({ ...pair, reason, neighbor })]);
  const evidence = screen.getByRole('region', { name: '主例与相邻行为' });
  expect(within(evidence).getByText(label)).toBeVisible();
  expect(evidence).not.toHaveTextContent('证据已失效');
});

it('旧报告及无有效回执的试次均不推断对照状态、不开放导出', /* 畸形接口值不能变为用户可见文案。 */ async () => {
  const old = { ...sample(pair), entry: { status: 'unverified', files: ['公开文件'] } };
  const bad = [{ reason: '未知私有数据' }, { version: 0 }, { version: 2.5 }, { feedback: 'false' },
    { timing: 'constructor' }, { primary: 'true' }, { neighbor: '未通过' }, { kind: ['repair'] }];
  await openReport(/* 每条坏记录保留不同编号，试次展开互不干扰。 */ () => [old,
    ...bad.map(/* 合成不符合字段约束的回执。 */ (value, i) => ({
      ...sample({ ...pair, ...value }), run_id: runId.slice(0, -2) + (i + 1).toString(16) + '0', case_id: '异常记录 ' + i,
    }))]);
  expect(screen.getByText('交付文件 · 公开文件')).toBeVisible();
  expect(document.querySelector('[aria-label="主例与相邻行为"]')).toBeNull();
  expect(document.body).not.toHaveTextContent('未知私有数据');
  expect(screen.queryByRole('link', { name: '导出行为对照 JSON' })).toBeNull();
});
