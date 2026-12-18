import { useState } from 'react';
import { Alert, Button, Checkbox, Input, Modal, Select, Segmented } from 'antd';
import { Link } from 'react-router';
import { changeIssueMode, editableIssue, issueProblem, newCriterion } from '../issues';
import type { IssueCriterion, IssueDraft, IssueDelivery } from '../types';
import { useWorkerNode } from '../hooks/useWorkerNode';
import './Issue.css';

/** 受控模式选择，运行后的严格工单无法降级。 */
export function VerificationMode({ mode, onChange, disabled }: {
  mode: IssueDraft['verification_mode']; // 当前草稿所用策略。
  onChange: (mode: IssueDraft['verification_mode']) => void; // 仅用户操作才改变策略。
  disabled?: boolean; // 固定快照或请求期间锁定。
}) {
  return <Segmented aria-label="验证方式" value={mode} onChange={onChange} disabled={disabled}
    options={[{ label: '普通修复', value: 'standard' }, { label: '严格验收', value: 'strict' }]} />;
}

/** 快速建单和手动编辑共用的范围选择器。只改草稿，测试文件默认可随补丁提交。 */
export function DeliveryEditor({ value, onChange, limit = 2, onLimitChange, disabled }: {
  limit?: number; // 本工单允许的自动返修总次数，缺省 2，设为 0 时禁止。
  onLimitChange: (count: number) => void; // 只更新上限，不改变自动验收或命令授权。
  value?: IssueDelivery; // 未设置时采用项目常规交付方式。
  onChange: (value: IssueDelivery) => void; // 替换两项限制，保留正在编辑的空行。
  disabled?: boolean; // 在提取或投递期间锁定。
}) {
  const scope = value ?? { paths: [], tests: true };
  const count = scope.paths.filter(/* 只统计非空路径。 */ (p) => p.trim()).length;
  return <details className="issue-delivery">
    <summary>交付范围{count ? ' · ' + count + ' 处' : ' · 全仓库'}{!scope.tests && ' · 测试仅自测'}{limit < 2 && (limit ? ' · 最多返修 1 次' : ' · 不自动返修')}</summary>
    <Input.TextArea aria-label="允许交付的路径" autoSize={{ minRows: 2, maxRows: 6 }} disabled={disabled}
      placeholder={'每行一个文件或目录，留空不限。例如\nsrc/orders/\nlib/stock.py'}
      value={scope.paths.join('\n')}
      onChange={/* 保留编辑中的换行。 */ (e) => onChange({ ...scope, paths: e.target.value.split('\n') })} />
    <Checkbox checked={scope.tests} disabled={disabled}
      onChange={/* 禁止提交时仍可执行副本自测。 */ (e) => onChange({ ...scope, tests: e.target.checked })}>
      允许在上述范围内提交测试文件
    </Checkbox>
    <div className="issue-actions issue-budget">
      <span>自动返修上限</span>
      <Segmented aria-label="自动返修上限" value={limit} onChange={onLimitChange} disabled={disabled}
        options={[{ value: 0, label: '关闭' }, { value: 1, label: '1 次' }, { value: 2, label: '2 次' }]} />
    </div>
  </details>;
}

/** 创建和修订共用的受控工单字段，检查只接受本项目登记的名称。 */
interface IssueFieldsProps {
  value: IssueDraft; // 包含未填完字段的可编辑草稿。
  onChange: (issue: IssueDraft) => void; // 替换草稿，不创建任务。
  projectId: string; // 需要补充检查时跳转到所属项目。
  commands: Record<string, string>; // 名称到待选择命令行的映射。
  disabled?: boolean; // 提交中或核对网络状态时锁定字段。
}

/** 展示实际与预期、步骤及可独立绑定的验收条件，返回新建和修订共用的编辑区。 */
export function IssueFields({ value, onChange, projectId, commands, disabled }: IssueFieldsProps) {
  const node = useWorkerNode(); // 节点的验收命令只能由维护者登记。
  const strict = value.verification_mode === 'strict'; // 仅严格验收需要绑定检查。
  const choices = Object.keys(commands).map(
    /* 提交时只发送名称。 */ (name) => ({ label: name, value: name }),
  );

  /** 按稳定编号局部编辑或删除条件，next 为空时移除，保留其他条件的绑定。 */
  function update(id: string, next: IssueCriterion | null): void {
    const criteria = next
      ? value.criteria.map(/* 只更新匹配的条目。 */ (item) => (item.id === id ? next : item))
      : value.criteria.filter(/* 删除不会改变剩余编号。 */ (item) => item.id !== id);
    onChange({ ...value, criteria });
  }

  return (
    <div className="issue-fields">
      <div className="issue-pair">
        {(
          [
            ['actual', '实际表现'],
            ['expected', '预期表现'],
          ] as const
        ).map(
          /* 两个必填字段使用相同的输入限制。 */ ([key, label]) => (
            <label key={key}>
              {label}
              <Input.TextArea
                aria-label={label}
                value={value[key]}
                disabled={disabled}
                autoSize={{ minRows: 2, maxRows: 6 }}
                maxLength={4000}
                onChange={
                  /* 原始任务描述另外保存。 */ (event) =>
                    onChange({ ...value, [key]: event.target.value })
                }
              />
            </label>
          ),
        )}
      </div>
      <label>
        复现步骤
        <Input.TextArea
          aria-label="复现步骤"
          placeholder="可补充触发条件或操作顺序"
          autoSize={{ minRows: 1, maxRows: 5 }}
          maxLength={4000}
          value={value.steps}
          disabled={disabled}
          onChange={
            /* 保留多行操作顺序。 */ (event) => onChange({ ...value, steps: event.target.value })
          }
        />
      </label>
      <div className="issue-pair">
        <label>
          受影响版本
          <Input
            aria-label="受影响版本"
            placeholder="选填"
            maxLength={200}
            value={value.affected_version ?? ''}
            disabled={disabled}
            onChange={
              /* 仅更新报告，不能将文本用作分支或提交引用。 */ (event) =>
                onChange({ ...value, affected_version: event.target.value })
            }
          />
          <span className="muted">仅用于描述问题，不改变提交基线。</span>
        </label>
        <label>
          已知约束
          <Input.TextArea
            aria-label="已知约束"
            placeholder="选填"
            autoSize={{ minRows: 1, maxRows: 5 }}
            maxLength={2000}
            value={value.constraints ?? ''}
            disabled={disabled}
            onChange={
              /* 保留多行约束，修订时可以清空。 */ (event) =>
                onChange({ ...value, constraints: event.target.value })
            }
          />
        </label>
      </div>
      <DeliveryEditor value={value.delivery} disabled={disabled} limit={value.repair_limit}
        onLimitChange={/* 原有返修记录不会因修订清零。 */ repair_limit => onChange({ ...value, repair_limit })}
        onChange={/* 保留已有条件和报告。 */ (delivery) => onChange({ ...value, delivery })} />
      <div className="issue-heading">
        <h3>验收条件</h3>
        <Button
          type="link"
          size="small"
          disabled={disabled || value.criteria.length >= 12}
          onClick={
            /* 每个新条件有独立编号。 */ () =>
              onChange({ ...value, criteria: [...value.criteria, newCriterion()] })
          }
        >
          添加条件
        </Button>
      </div>
      {value.criteria.map(
        /* 每项可以独立选择多个项目检查，必须全部通过。 */ (item, index) => (
          <div className={strict ? 'issue-criterion' : 'issue-criterion issue-standard'} key={item.id}>
            <Input.TextArea
              aria-label={`验收条件 ${index + 1}`}
              placeholder="可观察的结果"
              autoSize={{ minRows: 1, maxRows: 5 }}
              maxLength={1000}
              value={item.text}
              disabled={disabled}
              onChange={
                /* 修改文案保留同一项的检查。 */ (event) =>
                  update(item.id, { ...item, text: event.target.value })
              }
            />
            {strict && <Select
              aria-label={`绑定检查 ${index + 1}`}
              mode="multiple"
              allowClear
              virtual={false}
              placeholder="待补检查"
              value={item.checks}
              options={choices}
              disabled={disabled || (!choices.length && !item.checks.length)}
              onChange={
                /* 清空后明确保留为未验证。 */ (checks) => update(item.id, { ...item, checks })
              }
            />}
            <Button
              type="text"
              aria-label={`移除条件 ${index + 1}`}
              disabled={disabled || value.criteria.length === 1}
              onClick={/* 移除当前草稿中的一条条件。 */ () => update(item.id, null)}
            >
              移除
            </Button>
          </div>
        ),
      )}
      {!strict && !!choices.length && <p className="muted">条件与登记检查同名，或以「检查名：」开头时，自动匹配唯一的检查。</p>}
      {strict && !disabled && !choices.length && (node
        ? <p className="muted">请联系节点维护者为此仓库登记行为检查。</p>
        :
        <p className="muted">
          暂未配置逐项检查，可在{' '}
          <Link to={`/projects/${encodeURIComponent(projectId)}?settings=1`}>项目设置</Link>{' '}
          中登记命令。
        </p>
      )}
    </div>
  );
}

/** 在独立对话框中修订工单，确认后仅附到父组件的下一轮草稿，取消时丢弃本次编辑。 */
export function ReviseIssue({ value, projectId, commands, onChange, disabled }: IssueFieldsProps) {
  const [editing, setEditing] = useState<IssueDraft | null>(null); // 关闭时清空，重开时从当前轮或已附加草稿取值。
  const problem = editing ? issueProblem(editing, commands) : '';
  return (
    <>
      <button
        type="button"
        disabled={disabled}
        onClick={
          /* 拷贝可编辑字段，运行编号和证据由后端绑定。 */ () => setEditing(editableIssue(value))
        }
      >
        修订工单
      </button>
      <Modal
        title="修订工单"
        open={Boolean(editing)}
        okText="附到下一条消息"
        cancelText="取消"
        okButtonProps={{ disabled: Boolean(problem || disabled) }}
        onCancel={/* 关闭不触发请求。 */ () => setEditing(null)}
        onOk={
          /* 同一条消息一次提交正文、条件和已选文件。 */ () => {
            if (editing && !problem && !disabled) onChange(editableIssue(editing));
            setEditing(null);
          }
        }
      >
        {editing && value.verification_mode !== 'strict' && (
          <VerificationMode mode={editing.verification_mode}
            onChange={/* 允许在本轮提升验收要求。 */ (next) => setEditing(changeIssueMode(editing, next))} />
        )}
        {editing && (
          <IssueFields
            value={editing}
            projectId={projectId}
            commands={commands}
            onChange={setEditing}
          />
        )}
        {problem && <Alert type="warning" title={problem} />}
      </Modal>
    </>
  );
}
