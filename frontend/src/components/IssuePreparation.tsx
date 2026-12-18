import { useEffect, useRef, useState } from 'react';
import { Alert, Button } from 'antd';
import { errorMessage, understandIssue } from '../api';
import type { IssueDraft, IssueIntake } from '../types';
import { changeIssueMode, emptyIssue } from '../issues';
import { DeliveryEditor, IssueFields, VerificationMode } from './IssueEditor';

/** 按项目隔离一次只读提取，返回主动发起、清空和展示状态。关闭页面或切换项目使迟到的结果失效。 */
export function useIssueIntake(project: string) {
  const active = useRef<AbortController | null>(null); // 同一时刻只有一次有效请求。
  const [delivery, setDelivery] = useState<IssueDraft['delivery']>(); // 未提取时也可约束可交付文件。
  const [repairLimit, setRepairLimit] = useState<number>(); // 区分沿用默认额度与用户明确关闭自动返修。
  const [busy, setBusy] = useState(false); // 提取期间冻结目标、原文和提交键。
  const [questions, setQuestions] = useState<string[]>([]); // 仅保留阻塞修复的问题。
  const [error, setError] = useState(''); // 提取失败仍允许用户手填。

  /** 清除上次请求及提示，无返回值，不触碰用户原文。 */
  function reset() {
    active.current?.abort();
    active.current = null;
    setBusy(false);
    setQuestions([]);
    setError('');
  }

  useEffect(
    /* 项目切换与卸载都不能让旧请求在新页面启动作业。 */ () => {
      reset();
      setDelivery(undefined);
      setRepairLimit(undefined);
      return /* 丢弃尚未返回的提取结果。 */ () => {
        active.current?.abort();
        active.current = null;
      };
    },
    [project],
  );

  /** 用 body 中的模型理解报告，沿用 draft 或快捷表单的人工范围与上限。取消、失败或有追问时返回 null。 */
  async function extract(body: IssueIntake, draft?: IssueDraft | null): Promise<IssueDraft | null> {
    if (active.current || !body.description.trim()) return null;
    const controller = new AbortController();
    active.current = controller;
    setBusy(true);
    setError('');
    setQuestions([]);
    try {
      const result = await understandIssue(body, controller.signal);
      if (controller.signal.aborted) return null;
      setQuestions(result.questions);
      if (result.questions.length || !result.draft) return null;
      const scope = draft?.delivery ?? delivery;
      const limit = draft?.repair_limit ?? repairLimit;
      return { ...result.draft, ...(scope ? { delivery: scope } : {}),
        ...(limit === undefined ? {} : { repair_limit: limit }) };
    } catch (reason) {
      if (!controller.signal.aborted) setError(errorMessage(reason));
      return null;
    } finally {
      if (active.current === controller) {
        active.current = null;
        setBusy(false);
      }
    }
  }
  // 重新理解后即使还展示着之前的字段，追问或错误也必须先通过重新提取或手动修正解决。
  const needsExtraction = questions.length > 0 || !!error;
  return { extract, reset, busy, questions, error, needsExtraction, delivery, setDelivery, repairLimit, setRepairLimit };
}

/** 支持一句话提交与按需手工核对。由父组件决定保存或开始修复，逐项检查仅在严格模式开放。 */
export function IssuePreparation({
  draft,
  mode,
  change,
  intake,
  description,
  projectId,
  commands,
  extract,
  disabled,
  problem,
  canExtract = true,
}: {
  draft: IssueDraft | null; // 未展开结构化字段时为空。
  mode: IssueDraft['verification_mode']; // 默认普通，严格须先展示条件。
  change: (mode: IssueDraft['verification_mode'], value: IssueDraft | null) => void; // 同步策略与草稿。
  intake: ReturnType<typeof useIssueIntake>; // 本表单的提取状态。
  description: string; // 原文仅作手填现象的初始值。
  projectId: string; // 选中项目，供跳转设置。
  commands: Record<string, string>; // 当前仓库登记的可选检查。
  extract: () => Promise<IssueDraft | null>; // 只读提取，可包含明确选择的评论。
  disabled: boolean; // 请求提交中禁止修改。
  problem: string; // 当前已展开草稿的首个校验提示。
  canExtract?: boolean; // 无模型时只能手填。
}) {
  return (
    <>
      <div className="issue-heading">
        <VerificationMode
          mode={mode}
          disabled={disabled}
          onChange={
            /* 切换模式时立即清理过期的命令。 */ (next) => {
              intake.reset();
              change(next, draft && changeIssueMode(draft, next));
            }
          }
        />
        <div className="issue-actions">
          <Button
            size="small"
            type="link"
            disabled={!canExtract || !description.trim() || disabled}
            onClick={
              /* 主动核对时只更新草稿，绝不直接启动。 */ async () => {
                const value = await extract();
                if (value) change(mode, value);
              }
            }
          >
            {draft ? '重新提取' : '智能提取'}
          </Button>
          {!draft && (
            <Button
              size="small"
              type="text"
              disabled={disabled}
              onClick={
                /* 允许模型不可用时手动建单。 */ () => {
                  intake.reset();
                  change(mode, { ...emptyIssue(description, mode), delivery: intake.delivery, repair_limit: intake.repairLimit });
                }
              }
            >
              手动编辑
            </Button>
          )}
        </div>
      </div>
      {!draft && <DeliveryEditor value={intake.delivery} onChange={intake.setDelivery} disabled={disabled}
        limit={intake.repairLimit} onLimitChange={intake.setRepairLimit} />}
      {intake.busy && <span role="status">正在理解工单…</span>}
      {intake.error && <Alert type="error" title={intake.error} />}
      {!!intake.questions.length && (
        <Alert
          type="info"
          title="请补充后再次提交"
          description={intake.questions.map(
            /* 逐个展示影响修复方向的问题。 */ (q) => (
              <p key={q}>{q}</p>
            ),
          )}
        />
      )}
      {mode === 'strict' && (
        <p className="muted">批准前，每项条件都需要通过固定检查的修复前后对照。</p>
      )}
      {draft && (
        <IssueFields
          value={draft}
          projectId={projectId}
          commands={commands}
          disabled={disabled}
          onChange={
            /* 手动修改时保留用户选择的验证方式。 */ (value) => {
              intake.reset();
              change(mode, value);
            }
          }
        />
      )}
      {problem && (
        <p role="status" className="muted">
          {problem}
        </p>
      )}
    </>
  );
}
