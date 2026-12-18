import { useState } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { Alert, Button, Input, Modal, Select } from 'antd';
import { Link } from 'react-router';
import { errorMessage } from '../api';
import { send, type Summary } from './issueBook';

/** 预览绑定的目标，运行或工单变更后必须重新选择。 */
interface Target {
  issue_id: string; // 选中的工单。
  version: number; // 服务端接纳时再次核对的工单版本。
  run_id: string | null; // 未开工时为空。
  channel: 'start' | 'followup' | 'steer'; // 新工作树、续轮或原运行中的收件箱。
}

/** 查询和澄清共用同一只读响应。 */
interface Preview {
  matches: Summary[]; // 只展示当前可见的工单。
  action: 'new' | 'clarify' | 'status' | 'work'; // 只有 work 才能确认投递。
  target: Target | null; // 非执行动作没有写入目标。
  reason: string; // 当前进度或需要澄清的原因。
}

/** 已接单回执，排队时只跳转作业而不抢先读取运行目录。 */
interface Receipt {
  job_id: string | null; // 运行中补充没有新作业。
  run_id: string; // 原会话或新轮次。
  issue_id: string; // 固定归属。
}

/** 先预览后投递；project 继承列表筛选，close 关闭弹窗，create 将消息送入现有建单表单。 */
export function IssueRouter({
  project,
  close,
  create,
}: {
  project: string; // 留空时允许跨项目搜索。
  close: () => void; // 只清理本地预览。
  create: (message: string) => void; // 不自动写入工单。
}) {
  const cache = useQueryClient();
  const [message, setMessage] = useState('');
  const [intent, setIntent] = useState('auto');
  const lookup = useMutation({
    mutationFn: /* 每次选择都重新读取进度和版本，生成一次确认号。 */ async (issue_id?: string) => {
      const query = { message: message.trim(), project_id: project, intent, issue_id };
      const plan = await send<Preview>('/api/issue-routing/preview', query);
      return { query, plan, request_id: crypto.randomUUID() };
    },
  });
  const delivery = useMutation({
    mutationFn: /* 响应丢失时保留同一个确认号，避免重复工作树。 */ () => {
      const { query, plan, request_id } = lookup.data!;
      return send<Receipt>('/api/issue-routing/dispatch', {
        ...query,
        target: plan.target,
        request_id,
      });
    },
    onSuccess: /* 重新读取投递后的进度。 */ async () => {
      await cache.invalidateQueries({ queryKey: ['issue-list'] });
      await cache.invalidateQueries({ queryKey: ['issue-book'] });
    },
  });
  const busy = lookup.isPending || delivery.isPending;
  const plan = lookup.data?.plan;
  const receipt = delivery.data;
  const failure = delivery.error || lookup.error;
  /** 文本和意图变更均使上次确认无效；清理旧回执后才能重新预览。 */
  function reset() {
    lookup.reset();
    delivery.reset();
  }
  return (
    <Modal
      open
      title="工单助手"
      onCancel={close}
      footer={null}
      mask={{ closable: !busy }}
      closable={!busy}
      keyboard={!busy}
    >
      <div className="ib-stack ib-assistant">
        <Input.TextArea
          aria-label="工单消息"
          placeholder="例如，查看 #17 进度，或请补查只读字段"
          rows={3}
          maxLength={16000}
          value={message}
          disabled={busy}
          onChange={
            /* 修改后撤销原选择。 */ (event) => {
              setMessage(event.target.value);
              reset();
            }
          }
        />
        <div className="ib-row">
          <Select
            aria-label="消息意图"
            value={intent}
            disabled={busy}
            options={[
              { value: 'auto', label: '自动判断' },
              { value: 'status', label: '查询进度' },
              { value: 'work', label: '提交要求' },
              { value: 'new', label: '新建工单' },
            ]}
            onChange={
              /* 用户可以纠正识别。 */ (next) => {
                setIntent(next);
                reset();
              }
            }
          />
          <Button
            type={plan ? 'default' : 'primary'}
            loading={lookup.isPending}
            disabled={!message.trim() || busy || !!receipt}
            onClick={
              /* 预览不创建作业。 */ () => {
                delivery.reset();
                lookup.mutate(undefined);
              }
            }
          >
            预览去向
          </Button>
        </div>
        {failure && <Alert type="error" showIcon title={errorMessage(failure)} />}
        {receipt ? (
          <div className="ib-row ib-result" role="status">
            <strong>{receipt.job_id ? '作业已接收' : '已投递到当前运行'}</strong>
            {receipt.job_id ? (
              <Link to={'/jobs/' + receipt.job_id}>查看作业</Link>
            ) : (
              <Link to={'/runs/' + receipt.run_id}>打开会话</Link>
            )}
            <Link to={'/issues/' + receipt.issue_id}>查看工单</Link>
          </div>
        ) : (
          plan && (
            <>
              {plan.action !== 'work' && <div>{plan.reason}</div>}
              {plan.matches.map(
                /* 标明仓库和来源，防止同号工单串线。 */ (item) => (
                  <div className="ib-row ib-result" key={item.id}>
                    <Link to={'/issues/' + item.id}>
                      {item.project_id} · {item.source || item.id.slice(0, 8)} · {item.title}
                    </Link>
                    <span>{item.stage}</span>
                    {plan.action === 'clarify' && (
                      <Button
                        disabled={busy}
                        aria-label={'选择 ' + item.project_id + ' ' + item.title}
                        onClick={/* 固定用户选择后重新预览。 */ () => lookup.mutate(item.id)}
                      >
                        选这张
                      </Button>
                    )}
                    {plan.action === 'status' && item.latest && (
                      <Link to={'/jobs/' + item.latest.job}>查看作业</Link>
                    )}
                  </div>
                ),
              )}
              {plan.action === 'new' && (
                <Button
                  type="primary"
                  onClick={/* 交给现有编辑器校验。 */ () => create(message.trim())}
                >
                  填写工单
                </Button>
              )}
              {plan.target && (
                <Button
                  type="primary"
                  loading={delivery.isPending}
                  onClick={/* 显式确认后才提交。 */ () => delivery.mutate()}
                >
                  {
                    { start: '确认启动修复', steer: '确认补充到当前运行', followup: '确认续修' }[
                      plan.target.channel
                    ]
                  }
                </Button>
              )}
            </>
          )
        )}
      </div>
    </Modal>
  );
}
