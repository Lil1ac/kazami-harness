import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import { expect, it, vi } from 'vitest';
import { getOptions, request } from '../api';
import { options } from '../test/fixtures';
import { AssistantPage } from './AssistantPage';

vi.mock('../api', /* 保留真实错误解析和请求序列化。 */ async original => ({
  ...(await original<typeof import('../api')>()),
  request: vi.fn(),
  getOptions: vi.fn(),
}));

/** mode 缺省模拟整批断线，partial 表示单项未知，offline 表示回执也不可达，viewer 表示只读待办，返回请求记录。 */
function setup(mode?: 'partial' | 'viewer' | 'offline') {
  vi.mocked(getOptions).mockResolvedValue({
    ...options, recent_projects: [{ kind: 'project', id: 'shop', label: '商店', path: '/shop', available: true }],
    node: mode === 'viewer'
      ? { id: 'ro', role: 'viewer', projects: ['shop'], image: 'sha256:' + 'a'.repeat(64), protocol: 1 }
      : undefined,
  });
  const row = { id: 'issue-1', title: '库存未恢复', stage: '待修复', next: '开始修复', version: 3, project: '商店', project_id: 'shop' };
  const log: { path: string; body: Record<string, unknown> }[] = []; // 不记录任何真实项目。
  vi.mocked(request).mockReset().mockImplementation(/* 只用本地接口响应。 */ async (path, options) => {
    const body = JSON.parse(String(options?.body ?? '{}'));
    log.push({ path, body });
    if (path.endsWith('/history')) return [];
    const plan = {
      plans: [{ ...row, target: { issue_id: row.id, channel: 'start' }, base: 'a'.repeat(40),
        delivery: { paths: ['src/'], tests: false }, message: '修复库存', repairs: 1, checks: ['取消订单'] }],
      blocked: [], confirmation: { request_id: 'preview', stamps: ['stamp'], items: body.items },
    };
    if (path.endsWith('/query')) return { scope: '进行中', keyword: '', items: [row], total: 1, answer: '一张工单',
      proposal: body.message === '开始修复 #17' && !body.scope ? plan : undefined,
      pending: mode === 'viewer' ? { manual: 2 } : {}, missing: [], ambiguous: [] };
    if (path.endsWith('/preview')) return plan;
    if (path.endsWith('/receipts') && mode === 'offline') throw Error('未找到原请求');
    if (path.endsWith('/receipts')) return { items: [{ issue_id: row.id, job_id: 'resolved', channel: 'start' }] };
    if (path.endsWith('/confirm')) {
      if (mode === 'partial') return { items: [{ issue_id: row.id, error: '未确认接纳结果', uncertain: true }] };
      if (log.filter(/* 仅首次确认出现短线。 */ r => r.path === path).length === 1) throw Error('断线');
      return { items: [{ issue_id: row.id, job_id: 'job-1', channel: 'start' }] };
    }
    throw Error(path);
  });
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><AssistantPage /></MemoryRouter></QueryClientProvider>);
  return log;
}

it('只读角色仅看到待办计数和详情，不能跳转到需授权的操作', /* 页面查询不启动模型。 */ async () => {
  setup('viewer');
  expect(await screen.findByText('待处理报告 2 条')).toBeVisible();
  expect(screen.queryByRole('link', { name: /待处理报告|开始修复/ })).toBeNull();
  expect(screen.queryByRole('button', { name: '发要求' })).toBeNull();
  expect(screen.getByRole('link', { name: '查看详情' })).toHaveAttribute('href', '/issues/issue-1');
});

it('部分回执未知时只查询原批次，不重新派发', /* HTTP 202 也可能含未确认项。 */ async () => {
  const log = setup('partial');
  fireEvent.click(await screen.findByLabelText('引用 商店 库存未恢复'));
  fireEvent.click(screen.getByRole('button', { name: '发要求' }));
  fireEvent.click(screen.getByRole('button', { name: '预览执行计划' }));
  fireEvent.click(await screen.findByRole('button', { name: '确认投递 1 张' }));
  fireEvent.click(await screen.findByRole('button', { name: '核对原请求' }));
  expect(await screen.findByText('查看作业')).toHaveAttribute('href', '/jobs/resolved');
  const writes = log.filter(/* 只统计实际派发。 */ row => row.path.endsWith('/confirm'));
  expect(writes).toHaveLength(1);
  expect(log.find(/* 读取原摘要和请求编号。 */ row => row.path.endsWith('/receipts'))?.body).toEqual(writes[0].body);
});

it('选中引用后追问只读进度，模型开关只影响主动提问', /* 核对跨轮引用和脱敏提问开关。 */ async () => {
  const log = setup();
  fireEvent.click(await screen.findByLabelText('引用 商店 库存未恢复'));
  fireEvent.change(screen.getByLabelText('向全局助手提问'), { target: { value: '哪些在等我' } });
  fireEvent.click(screen.getByText('模型理解问题'));
  fireEvent.click(screen.getByText('追问所选'));
  await screen.findByText('本次提问');
  expect(log.find(/* 只检查用户开启的提问。 */ r => r.body.interpret)?.body)
    .toMatchObject({ references: ['issue-1'], message: '哪些在等我' });
  expect(log.every(/* 没有隐式投递。 */ r => !r.path.endsWith('/confirm'))).toBe(true);
});

it('明确首修指令只打开预览，整批响应丢失后只读核对已有回执', /* 查询不能代替确认。 */ async () => {
  const log = setup();
  await screen.findByText('一张工单');
  fireEvent.change(screen.getByLabelText('向全局助手提问'), { target: { value: '开始修复 #17' } });
  fireEvent.click(screen.getByRole('button', { name: '查询' }));
  const submit = await screen.findByRole('button', { name: '确认投递 1 张' });
  expect(log.every(/* 首次预览不接纳。 */ r => !r.path.endsWith('/confirm'))).toBe(true);
  fireEvent.click(submit);
  fireEvent.click(await screen.findByRole('button', { name: '核对原请求' }));
  expect(await screen.findByText('查看作业')).toHaveAttribute('href', '/jobs/resolved');
  expect(log.filter(/* 只请求一次确认。 */ r => r.path.endsWith('/confirm'))).toHaveLength(1);
  expect(screen.queryByText('未收到投递结果，请先核对原请求。')).toBeNull();
});

it('预览只展示固定范围和动作，确认和回执都丢失时仅允许显式重投原请求', /* 两步确认期间不改变已选项目。 */ async () => {
  const log = setup('offline');
  fireEvent.click(await screen.findByLabelText('引用 商店 库存未恢复'));
  fireEvent.click(screen.getByRole('button', { name: '发要求' }));
  fireEvent.change(screen.getByLabelText('本次要求'), { target: { value: '修复库存' } });
  fireEvent.click(screen.getByRole('button', { name: '预览执行计划' }));
  await screen.findByText(/交付 src\//);
  expect(log.at(-1)?.body.items).toEqual([{ issue_id: 'issue-1', version: 3, message: '修复库存' }]);
  fireEvent.click(screen.getByRole('button', { name: '确认投递 1 张' }));
  fireEvent.click(await screen.findByRole('button', { name: '核对原请求' }));
  fireEvent.click(await screen.findByRole('button', { name: '重新提交原请求' }));
  await waitFor(/* 接纳后保留任务入口。 */ () => expect(screen.getByText('查看作业')).toHaveAttribute('href', '/jobs/job-1'));
  const confirmations = log.filter(/* 仅取有副作用的请求。 */ r => r.path.endsWith('/confirm'));
  expect(confirmations).toHaveLength(2);
  expect(confirmations[0].body).toEqual(confirmations[1].body);
});
