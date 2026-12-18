import { fireEvent, render, screen } from '@testing-library/react';
import { expect, it } from 'vitest';
import type { LifecycleStageTrace } from '../lifecycle';
import { LifecycleDiagnostics } from './LifecycleDiagnostics';
import { CompositionDetails } from './CompositionDetails';
import { options } from '../test/fixtures';

it('显示实际执行来源并以最新轨迹覆盖同一阶段，保留窗口外阶段', () => {
  // 启动诊断已离开实时事件窗口，仍可从服务器快照查看。
  const snapshot: LifecycleStageTrace[] = [
    {
      stage: 'start',
      seq: 8,
      components: [
        { name: 'permission.resume', source: 'runtime.core', outcome: 'proceed' },
      ],
    },
    {
      stage: 'before_finish',
      seq: 12,
      components: [
        { name: 'hooks.stop', source: 'runtime.hooks', outcome: 'replan' },
      ],
    },
  ];
  const live: LifecycleStageTrace[] = [
    {
      stage: 'before_finish',
      seq: 450,
      components: [
        {
          name: 'hooks.stop',
          source: 'runtime.hooks',
          outcome: 'wait',
          reason: 'action_approval',
        },
      ],
    },
  ];
  render(<LifecycleDiagnostics snapshot={snapshot} live={live} />);
  expect(screen.getByText('启动与接续 · #8')).toBeInTheDocument();
  expect(screen.getByText('runtime.core')).toBeInTheDocument();
  expect(screen.getByText('交付前检查 · #450')).toBeInTheDocument();
  expect(screen.getByText(/等待动作审批/)).toBeInTheDocument();
  expect(screen.queryByText(/重新决策/)).not.toBeInTheDocument();
});

it('按角色展开当轮装配清单，即使组件尚未执行也能查到来源', () => {
  // 模拟一次尚未进入验收阶段的历史运行；无需访问当前宿主即可显示声明来源。
  render(<CompositionDetails snapshot={{
    ...options.composition,
    stages: [{ id: 'verify.example', plugin: 'test.verify' }],
    roles: { root: { verify: ['verify.example'] } },
  }} showStages />);
  fireEvent.click(screen.getByText('插件组合 · workbench'));
  const role = screen.getByText('主 Agent');
  expect(role.closest('details')).not.toHaveAttribute('open');
  fireEvent.click(role);
  expect(role.closest('details')).toHaveAttribute('open');
  expect(screen.getByText('独立验收与交接')).toBeInTheDocument();
  expect(screen.getByText('verify.example').parentElement).toHaveTextContent('test.verify');
});
