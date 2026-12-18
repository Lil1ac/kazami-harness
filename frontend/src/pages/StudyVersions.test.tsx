import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';
import { StudyVersions } from './StudyVersions';

const endpoint = '/api/lab/versions/study'; // 所有请求由本地桩截获。

/** 构造当前处于盲测的快照。开发组含一条计量不全的结果，正式组只能展示健康信息。 */
function sample() {
  const score = { wins: [{ case: 'sample-1', repeat: 1 }], losses: [], ties: 0, delta_pp: 100 };
  return {
    protocol: 'a'.repeat(64), requested: 'ecnu-plus', active: 'formal', state: 'running',
    started: 5, max_trials: 20, calls: 51, max_calls: 200, archives: { H0: 'b'.repeat(64) },
    control: { manual: false, safety: false, enabled: true },
    batches: [
      { id: 'dev1', kind: 'development', arms: ['H0', 'H1'], started: 2, finished: 2, eligible: 1, planned: 1, sealed: false,
        stable: 0, repeats: 1,
        groups: ['H0', 'H1'].map(/* 两组同一题，H1 缺用量仍然有评分。 */ (arm, n) => ({
          arm, observed: 1, valid: 1, complete: 1 - n, delivered: n, resolved: n,
          verified: n, verified_delivery: n, tokens: n ? 70 : 100,
        })),
        comparisons: [{ arm: 'H1', reference: 'H0', matched: 1, cost_matched: 0, resolved: score,
          delivered: score, tokens: null, reference_tokens: null }] },
      { id: 'formal', kind: 'formal', arms: ['H0', 'Hstar', 'M'], started: 3, finished: 1, eligible: 4, planned: 5,
        stable: 1, repeats: 3, sealed: true, comparisons: [], groups: [] },
    ],
    trials: ['H0', 'H1'].map(/* 按组构造独立回执。 */ (arm, n) => ({
      arm, case: 'sample-1', report: 'receipt-' + arm, batch: 'dev1', repeat: 1, valid: true,
      calls: 10, complete: !n, tokens: n ? 70 : 100, responses: { sample: 10 }, tools: 8, seconds: 12,
      reconnects: 1, peak: null, cached: null, uncached: null, rereads: null, verified: false,
      resolved: !!n, delivered: !!n, stop: n ? 'final_answer' : 'max_tool_calls', patch: 'c'.repeat(64),
    })),
  };
}

/** 在独立的查询缓存中挂载 data，返回读写请求桩，模拟控制标记的持久化。 */
function show(data: ReturnType<typeof sample>) {
  const fetcher = vi.fn(/* 只改变人工标记，不创建执行。 */ async (path: string, init?: RequestInit) => {
    if (path === endpoint + '/control') {
      const payload = JSON.parse(String(init?.body));
      data.control.manual = payload.action === 'pause';
      return Response.json(data.control);
    }
    return Response.json(data);
  });
  vi.stubGlobal('fetch', fetcher);
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <StudyVersions />
  </QueryClientProvider>);
  return fetcher;
}

afterEach(/* 避免网络夹具污染其他页面。 */ () => { vi.unstubAllGlobals(); });

it('盲测期仅显示进度与预算，切换开发组可核对胜负和用量下限', /* 点击筛选不能触发新的请求。 */ async () => {
  const read = show(sample());
  expect(await screen.findByText(/留出结果尚未解封/)).toBeVisible();
  expect(screen.getByText(/未启动 15 次/)).toBeVisible();
  expect(screen.queryByRole('region', { name: '本批分组成绩' })).toBeNull();
  expect(screen.queryByText(/逐次证据/)).toBeNull();
  expect(screen.getByText('149')).toBeVisible();
  fireEvent.change(screen.getByLabelText('选择实验批次'), { target: { value: 'dev1' } });
  const summary = within(screen.getByRole('region', { name: '本批分组成绩' }));
  expect(screen.queryByText(/未启动/)).toBeNull();
  expect(summary.getByText('≥70')).toBeVisible();
  fireEvent.click(screen.getByText(/H1 对 H0/));
  expect(screen.getByText(/正常交付 · 1 胜/)).toBeVisible();
  expect(screen.getByText(/用量完整 0 对/)).toBeVisible();
  fireEvent.click(screen.getByText(/逐次证据/));
  expect(screen.getByText('receipt-H1')).toBeVisible();
  expect(screen.getByRole('link', { name: '公开试次 CSV' })).toHaveAttribute('href', endpoint + '/download/csv');
  expect(read).toHaveBeenCalledTimes(1);
});

it('消融的未启动数按全部合格题的重复轮次计算', /* 四题两轮三组共 24 次，已有三次发单。 */ async () => {
  const data = sample();
  Object.assign(data.batches[1], { id: 'ablation', kind: 'ablation', repeats: 2, stable: 0 });
  data.active = 'ablation';
  show(data);
  expect(await screen.findByText(/未启动 21 次/)).toBeVisible();
});

it('人工暂停与恢复绑定协议，安全暂停时禁止解除', /* 验证控制请求和刷新后状态。 */ async () => {
  const data = sample();
  const read = show(data);
  fireEvent.click(await screen.findByRole('button', { name: '暂停派发' }));
  const resume = await screen.findByRole('button', { name: '解除人工暂停' });
  await waitFor(/* 确认重拉后的标记状态已经生效。 */ () => expect(resume).toBeEnabled());
  fireEvent.click(resume);
  await screen.findByText(/人工暂停已解除/);
  expect(read.mock.calls.filter(/* 只核查写请求。 */ ([, init]) => init?.method === 'POST')
    .map(/* 去掉 HTTP 元数据，拒绝路径与其他命令。 */ ([path, init]) => [path, JSON.parse(String(init?.body))]))
    .toEqual([['pause'], ['resume']].map(/* 对应两次显式点击。 */ ([action]) =>
      [endpoint + '/control', { action, protocol: data.protocol }]));
  data.control.safety = true;
  fireEvent.click(screen.getByRole('button', { name: '刷新' }));
  expect(await screen.findByText(/安全暂停中/)).toBeVisible();
  expect(screen.queryByRole('button', { name: /人工暂停|暂停派发/ })).toBeNull();
});

it('正式首试分别展示交付下限、三轮稳定性和无效项', /* 模拟宿主完成解封后的视图。 */ async () => {
  const data = sample();
  data.state = 'complete';
  data.control.enabled = false;
  Object.assign(data.batches[1], {
    sealed: false, started: 18, finished: 18,
    groups: [{ arm: 'Hstar', observed: 4, valid: 3, complete: 3, delivered: 2, resolved: 3,
      verified: 2, verified_delivery: 2, stable: 1, any3: 1, all3: 0, tokens: 830 }],
  });
  Object.assign(data.trials[0], { batch: 'formal', arm: 'Hstar', valid: false, complete: false, stop: 'model_timeout' });
  show(data);
  const table = within(await screen.findByRole('region', { name: '本批分组成绩' }));
  expect(table.getByText('2/5')).toBeVisible();
  expect(table.getByText('0/1')).toBeVisible();
  expect(table.getByText('≥830')).toBeVisible();
  fireEvent.click(screen.getByText(/逐次证据/));
  expect(screen.getByText('不可判定')).toBeVisible();
  expect(screen.getByText('模型超时')).toBeVisible();
  expect(screen.queryByRole('button', { name: '暂停派发' })).toBeNull();
});
