import { fireEvent, render, screen, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';
import { SingleStudy } from './SingleStudy';

/** 根据 sealed 指定阅读阶段，模拟公开 API。返回请求桩供测试校验只读行为。 */
function show(sealed: boolean) {
  const arms = ['H0', 'A', 'B', 'C'];
  const score = { wins: [], losses: [], ties: 12, delta_pp: 0 };
  const data = {
    state: sealed ? 'running' : 'complete', started: sealed ? 4 : 48, calls: 122, max_calls: 2880,
    max_trials: 48, requested: 'ecnu-plus', trials: [],
    batches: [{
      id: 'single', kind: 'development', finished: sealed ? 2 : 48, sealed,
      groups: arms.map(/* 保持各组分母一致。 */ arm => ({ arm, observed: 12, delivered: 4, resolved: 6,
        valid: 12, verified: 7, verified_delivery: 4, complete: 12, tokens: 120 })),
      comparisons: arms.slice(1).map(/* 三个候选共用 H0。 */ arm => ({ arm, reference: 'H0',
        matched: 12, cost_matched: 12, tokens: 120, reference_tokens: 120, delivered: score, resolved: score })),
    }],
    effects: sealed ? null : {
      groups: arms.map(/* 按行只展示适用字段。 */ arm => ({ arm, triggered: 8, reviewed: 4, supplemented: 3,
        offloaded: 5, reserved: 4, rejected: 1, reproduced: 11, false_verified: 2, verified_valid: 7, budget_exit: 2 })),
      pairs: [{ arm: 'B', usage_n: 10, input_delta_pct: -12.35, seconds_delta_pct: 10,
        uncached_delta_pct: null, rereads_delta: 0 }],
    },
  };
  const fetcher = vi.fn(/* 仅返回固定脱敏记录。 */ async () => Response.json(data));
  vi.stubGlobal('fetch', fetcher);
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <SingleStudy />
  </QueryClientProvider>);
  return fetcher;
}

afterEach(/* 释放本地请求桩。 */ () => { vi.unstubAllGlobals(); });

it('单项封存阶段只展示进度，不暴露分组成绩、下载或原件', /* 验证只读页面。 */ async () => {
  const read = show(true);
  expect(await screen.findByText('2 / 48')).toBeVisible();
  expect(screen.getByText('4 / 48')).toBeVisible();
  expect(screen.queryByRole('link')).toBeNull();
  expect(screen.queryByText(/逐次证据/)).toBeNull();
  expect(screen.queryByText(/A 对 H0/)).toBeNull();
  expect(read).toHaveBeenCalledOnce();
});

it('单项解封展示三个同期对照和各自机制，点开配对无需模型请求', /* 观察缺测与实际零值。 */ async () => {
  const read = show(false);
  fireEvent.click(await screen.findByText(/A 对 H0/));
  expect(screen.getByText(/B 对 H0/)).toBeVisible();
  expect(screen.getByText(/C 对 H0/)).toBeVisible();
  expect(screen.getByText(/提醒复查 4 · 追加验证 3/)).toBeVisible();
  expect(screen.getByText('归档旧回执 5')).toBeVisible();
  expect(screen.getByText(/预留 4 · 整批退出 1/)).toBeVisible();
  const changes = within(screen.getByRole('region', { name: '用量完整的配对变化' }));
  expect(changes.getByText('10/12')).toBeVisible();
  expect(changes.getByText('—')).toBeVisible();
  expect(changes.getByText('0')).toBeVisible();
  expect(changes.getByText('+10%')).toBeVisible();
  expect(screen.getByRole('link', { name: 'JSON' })).toHaveAttribute('href', '/api/lab/versions/single/download/json');
  expect(read).toHaveBeenCalledOnce();
});

