import { useState, type ReactNode } from 'react';
import { Button, Drawer } from 'antd';
import { ExpandOutlined } from '@ant-design/icons';
import type { ActionDecision, HumanDecision, PlanningState, RunView } from '../types';
import { PermissionPanel } from './PermissionPanel';
import { PlanningPanel } from './PlanningPanel';
import './ConversationReview.css';

/** 最新轮的审阅区域。父组件按请求编号挂载，换请求时清空回答和反馈。 */
interface ConversationReviewProps {
  run: RunView; // 最新轮持有的固定动作，优先于计划。
  planning: PlanningState; // 已合并任务进度的计划快照。
  title: string; // 与顶栏一致的阅读入口名称。
  open: boolean; // 路由要求放大阅读时为真。
  onExpand?: (trigger: HTMLElement) => void; // 保存原按钮，便于放大结束后恢复焦点。
  onClose?: () => void; // 只退出放大阅读，不取消审批。
  onClosed?: () => void; // 退出动画结束后交还焦点。
  disabled: boolean; // 归档、在途、未确认等状态下锁定所有决定。
  onAction: (action: ActionDecision['action']) => void; // 明确操作后由发送器绑定动作指纹。
  onDecision: (action: HumanDecision['action'], text: string) => void; // 提交绑定当前问题或计划的决定。
  feedback: ReactNode; // 受理、重试及错误只在当前可见面板显示一次。
}

/** 将同一个待处理请求显示在消息末尾或抽屉中，切换视图只保留草稿，不发出任何决定。 */
export function ConversationReview({
  run, planning, title, open, onExpand, onClose, onClosed, disabled, onAction, onDecision, feedback,
}: ConversationReviewProps) {
  const draft = useState({ answer: '', editing: false }); // 放大和返回时保留尚未提交的回答与修改意见。
  const panel = run.result.permissions.pending ? (
    <PermissionPanel run={run} disabled={disabled} onDecision={onAction} inline={!open} />
  ) : (
    <PlanningPanel runId={run.run_id} state={planning} disabled={disabled}
      onDecision={onDecision} draft={draft} />
  );
  return (
    <>
      <section className="conversation-review" aria-label={title} data-expanded={open}>
        {onExpand && (
          <Button className="review-expand" type="text" size="small" icon={<ExpandOutlined />}
            title="放大查看" aria-label="放大查看"
            onClick={/* 此按钮始终存在，关闭后仍有原始焦点。 */ (event) => onExpand(event.currentTarget)}
          />
        )}
        {open ? <span className="review-placeholder">{title}</span> : <>{panel}{feedback}</>}
      </section>
      <Drawer title={title} className="decision-drawer" open={open}
        focusable={{ focusTriggerAfterClose: false }} onClose={onClose}
        afterOpenChange={/* 只在退出动画结束后恢复焦点。 */ (visible) => {
          if (!visible) onClosed?.();
        }}
        styles={{ wrapper: { width: 'min(100vw, 760px)' }, body: { padding: 0 } }}
      >
        {open && <>{feedback}<div className="decision-document">{panel}</div></>}
      </Drawer>
    </>
  );
}
