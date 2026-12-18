import { useState } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { Alert, Button, Input, Modal } from 'antd';
import { Link } from 'react-router';
import { errorMessage } from '../api';
import type { IssueDelivery } from '../types';
import { send } from './issueBook';
import './Assistant.css';

/** 用户选定的某个工单版本。 */
export interface Reference {
  id: string; // 工单编号，不能以短号执行。
  version: number; // 来自本次看见的状态。
  title: string; // 不作为后端请求参数。
  project_id: string; // 用户核对跨项目同号工单时使用。
}

/** 宿主已确认的投递目标与唯一回执。 */
export interface Receipt {
  issue_id: string; // 对应请求项的本地编号。
  request_id?: string; // 接纳后可用于核对幂等性。
  channel?: 'start' | 'followup' | 'steer'; // 只有反馈复用活动运行。
  run_id?: string; // 作业可能仍在排队，反馈则立即可定位。
  job_id?: string | null; // 实时反馈没有新作业。
  error?: string; // 无法接纳的逐项原因，不影响同批其他任务。
  uncertain?: boolean; // 接纳状态未知时允许只读核对原回执。
}

/** 内部确认参数只允许原样送回，不用标题或列表位置推算目标。 */
export interface Proposal {
  plans: {
    target: { issue_id: string; channel: NonNullable<Receipt['channel']> }; // 只显示宿主选定的渠道。
    project: string; title: string; base: string; stage: string; // 项目、工单、固定基线与状态。
    delivery: IssueDelivery; checks: string[]; repairs: number; // 已登记的范围及返修额度。
    message: string; // 该张工单最终收到的指令。
  }[]; // 可再次核对并接纳的工单。
  blocked: { issue_id: string; reason: string }[]; // 明确排除，绝不降级执行。
  confirmation: { request_id: string; items: unknown[]; stamps: string[] } | null; // 重试复用。
}

/** 三个渠道的展示名称，保持与后端投递语义一致。 */
export const channels = { start: '新建独立工作树', followup: '继续原会话', steer: '补充运行中意见' };

/** 以 receipt 的作业或运行编号生成可追踪链接，失败时只显示原因。 */
export function ReceiptLink({ receipt }: { receipt: Receipt }) {
  if (receipt.error) return <span role="alert">{receipt.error}</span>;
  return receipt.job_id ? <Link to={'/jobs/' + receipt.job_id}>查看作业</Link>
    : <Link to={'/runs/' + receipt.run_id}>查看会话</Link>;
}

/** 助手批量投递和单张工单的实时反馈使用同一确认流程，关闭不会撤回已入队的动作。 */
export function ActionComposer({ selected, initial, initialPlan, close, after }: {
  selected: Reference[]; // 在打开时固定的工单及版本。
  initial: string; // 用户自己填写的意见，默认仅首修允许留空。
  initialPlan?: Proposal; // 明确的首修指令已由查询宿主生成预览，修改意见后废弃。
  close: () => void; // 关闭本地预览。
  after?: () => void; // 完成后失效上层查询，不二次触发模型。
}) {
  const cache = useQueryClient();
  const [suggested, setSuggested] = useState(initialPlan); // 自然语言预览也必须由用户点击确认。
  const [note, setNote] = useState(initial); // 模型返回值不可代替用户填入要求。
  const preview = useMutation({
    retry: false,
    mutationFn: /* 预览不创建任务。 */ () => send<Proposal>('/api/assistant/preview', {
      items: selected.map(/* 仅提交所见编号、版本和用户要求。 */ row =>
        ({ issue_id: row.id, version: row.version, message: note.trim() })),
    }),
  });
  const plan = preview.data ?? suggested;

  /** 投递有了可信回执后刷新相关目录和作业，避免重放上次提问或继续使用旧工单版本。 */
  function refresh() {
    for (const key of ['assistant-history', 'assistant-home', 'issue-list', 'issue-book', 'jobs', 'forge']) {
      void cache.invalidateQueries({ queryKey: [key] });
    }
    after?.();
  }

  const submit = useMutation({
    retry: false,
    mutationFn: /* 确认重试沿用同一批编号与指纹。 */ () =>
      send<{ items: Receipt[] }>('/api/assistant/confirm', plan!.confirmation),
    onSuccess: refresh,
  });
  const lookup = useMutation({
    retry: false,
    mutationFn: /* 对部分回执不确定的批次只读核对，不重启已明确被拒绝的工单。 */ () =>
      send<{ items: Receipt[] }>('/api/assistant/receipts', plan!.confirmation),
    onSuccess: refresh,
  });
  const result = submit.data ?? lookup.data;
  const receipts = result?.items.map(/* 只用查询结果替换未知项，保留原有的逐项阻塞原因。 */ item =>
    item.uncertain ? lookup.data?.items.find(/* 按工单编号而非回包顺序。 */ r => r.issue_id === item.issue_id) ?? item : item);
  const uncertain = receipts?.some(/* 只读核对无需第二次确认派发。 */ item => item.uncertain);
  const busy = submit.isPending || preview.isPending || lookup.isPending;
  /** 从当前预览选择项解析 id 的可见名称，找不到时只显示短号。 */
  function name(id: string) {
    return selected.find(/* 同批不重复。 */ r => r.id === id)?.title ?? id.slice(0, 8);
  }
  return <Modal open title={result ? '投递结果' : plan ? '核对执行计划' : '给工单发要求'} width={650}
    onCancel={close} closable={!busy} mask={{ closable: !busy }} keyboard={!busy}
    footer={result ? <div className="desk-actions">
      <Button type={uncertain ? 'default' : 'primary'} disabled={busy} onClick={close}>完成</Button>
      {uncertain && <Button type="primary" loading={lookup.isPending}
        onClick={/* 只核对已登记批次，不提交新任务。 */ () => lookup.mutate()}>核对原请求</Button>}
    </div> : <div className="desk-actions">
      <Button disabled={busy} onClick={close}>取消</Button>
      {plan && !submit.isError && <Button disabled={busy} onClick={/* 重新编辑后必须重新预览。 */ () => { setSuggested(undefined); preview.reset(); }}>修改意见</Button>}
      {submit.isError && <Button loading={lookup.isPending} disabled={submit.isPending}
        onClick={/* 整批响应丢失时也只能走只读接口。 */ () => lookup.mutate()}>核对原请求</Button>}
      {plan ? (!submit.isError || lookup.isError) &&
        <Button type="primary" disabled={!plan.confirmation || lookup.isPending} loading={submit.isPending}
          onClick={/* 只有明确确认或明确重新提交才有写入权限。 */ () => { lookup.reset(); submit.mutate(); }}>
          {submit.isError ? '重新提交原请求' : '确认投递 ' + plan.plans.length + ' 张'}</Button> :
        <Button type="primary" loading={preview.isPending} onClick={/* 前端不推断投递方向。 */ () => preview.mutate()}>预览执行计划</Button>}
    </div>}>
    <div className="desk-list desk-plan">
      {!result && !plan && <>
        {selected.map(/* 单独列出跨项目的同名工单。 */ item =>
          <div key={item.id}><small>{item.project_id} · {item.id.slice(0, 8)}</small>　{item.title}</div>)}
        <Input.TextArea autoFocus maxLength={8000} aria-label="本次要求" autoSize={{ minRows: 3, maxRows: 8 }}
          disabled={busy} placeholder="输入本次要求。初次修复留空时沿用已确认工单。"
          value={note} onChange={/* 确认前只改草稿。 */ e => setNote(e.target.value)} />
        {selected.length > 1 && <small>每张选中工单都会收到同一段要求，请勿加入其他项目的私有信息。</small>}
      </>}
      {plan?.blocked.map(/* 无论投递是否完成都保留排除项。 */ item =>
        <Alert key={item.issue_id} type="warning" title={name(item.issue_id) + ' · ' + item.reason} />)}
      {!result && plan?.plans.map(/* 明确列出版本和投递方向。 */ entry =>
        <article key={entry.target.issue_id}>
          <strong>{entry.title}</strong>　{channels[entry.target.channel]}
          <small>{entry.project} · {entry.base.slice(0, 10)} · {entry.stage} · 返修上限 {entry.repairs} 次</small>
          <small>交付 {entry.delivery.paths.join('、') || '全仓库'}{entry.delivery.tests ? '' : '，排除测试文件'}
            {' · '}登记检查 {entry.checks.join('、') || '未匹配'}</small>
          <p>{entry.message}</p>
        </article>)}
      {receipts?.map(/* 单张失败独立报告。 */ item =>
        <article key={item.issue_id}>{name(item.issue_id)}　<ReceiptLink receipt={item} /></article>)}
      {submit.isError && !result && <Alert type="warning" title={lookup.isError
        ? '暂时无法核对。重新提交将沿用原编号，尚未接纳的任务可能开始执行。'
        : '未收到投递结果，请先核对原请求。'} />}
      {(preview.error || lookup.error) && <Alert type="error" title={errorMessage(preview.error || lookup.error)} />}
    </div>
  </Modal>;
}
