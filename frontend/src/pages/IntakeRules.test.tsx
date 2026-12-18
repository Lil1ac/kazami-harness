import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import { expect, it, vi } from 'vitest';
import { request } from '../api';
import { ForgeRules } from './ForgeSettings';
import { PendingItem } from './ForgeIntake';
import { cleanIntake, initialIntake, TapdRules } from './IntakeRules';

vi.mock('../api', /* 仅替换网络边界。 */ async original => ({
  ...(await original<typeof import('../api')>()), request: vi.fn(),
}));

/** 按 element 挂载隔离缓存和路由，选项查询只提供一个双来源项目，不会创建真实网络请求。 */
function show(element: React.ReactNode) {
  vi.mocked(request).mockReset().mockImplementation(/* 记录真实序列化的请求。 */ async url =>
    url === '/api/forge' ? {
      bindings: [{ project: 'demo', repo: 'demo/project', minutes: 0, enabled: true }], rules: [],
      events: ['cancelled', 'failed', 'superseded'].map(/* 用同一项目验证三种终止原因。 */ status => ({
        id: status, project: 'demo', status, kind: 'issues', at: '2026-12-16T01:02:03Z',
      })),
      tapd: [{ name: '演示', version: 'v1', project: 'demo' }], tapd_rules: [],
      available_checks: { demo: { 编辑态: ['python', 'check.py'] } },
    } : {});
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter>{element}</MemoryRouter></QueryClientProvider>);
}

/** 读取提交到 path 的首份请求体，尚未提交时返回 undefined，便于等待异步渲染。 */
function sent(path: string) {
  const entry = vi.mocked(request).mock.calls.find(/* 限定同源业务路由。 */ c => c[0] === '/api/forge/' + path);
  return entry && JSON.parse(String(entry[1]?.body));
}

it('旧投递停止后区分取消、失败和授权失效', /* 只读展开，不请求同步。 */ async () => {
  show(<ForgeRules />);
  fireEvent.click(screen.getByText('GitHub 事件与自动返修'));
  expect(await screen.findByText(/投递失效/)).toBeVisible();
  expect(screen.getByText(/已取消/)).toBeVisible();
  expect(screen.getByText(/同步未完成，可手动补查/)).toBeVisible();
  expect(sent('projects/demo/sync')).toBeUndefined();
});

it('接单前只允许保存暂停规则，并清理空行与失效授权', /* 从实际表单提交。 */ async () => {
  show(<TapdRules />);
  fireEvent.click(screen.getByText('TAPD 经办人同步'));
  fireEvent.change(await screen.findByLabelText('当前处理人'), { target: { value: ' 张三 ' } });
  fireEvent.change(screen.getByLabelText('缺陷状态'), { target: { value: 'new， open' } });
  fireEvent.click(screen.getByText('保存为暂停'));
  await waitFor(/* 首次保存不会触发模型。 */ () =>
    expect(sent('projects/demo/tapd-rules')).toEqual({ owner: '张三', statuses: ['new', 'open'], minutes: 0, intake: initialIntake }));
  expect(sent('projects/demo/tapd-rules/enable')).toBeUndefined();
  expect(cleanIntake({ ...initialIntake, checks: ['编辑态'], delivery: { paths: [' src/ ', ' '], tests: false } }))
    .toMatchObject({ checks: [], delivery: { paths: ['src/'], tests: false } });
});

it('待澄清项只能提交当前版本的回答，不代替用户发布评论', /* 逐项核对版本和正文。 */ async () => {
  const preview = vi.fn();
  show(<PendingItem item={{ id: 'ticket', version: 'seen', project: 'demo', number: '123', url: '', source: 'tapd',
    stage: 'questions', title: '订单异常', questions: ['哪个页面？'], error: '' }} preview={preview} />);
  const confirm = screen.getByRole('button', { name: '补充并继续' });
  expect(confirm).toBeDisabled();
  fireEvent.change(screen.getByLabelText('哪个页面？'), { target: { value: '详情页' } });
  fireEvent.click(confirm);
  await waitFor(/* 验证请求字段与旧预览绑定。 */ () =>
    expect(sent('pending/ticket')).toEqual({ version: 'seen', action: 'retry', text: '详情页' }));
  expect(preview).not.toHaveBeenCalled();
});
