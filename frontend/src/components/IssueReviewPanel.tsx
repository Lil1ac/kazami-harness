import { useRef, useState } from 'react';
import { Alert, Button, Checkbox, Input, Modal, Select, Tag } from 'antd';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { decideIssue, errorMessage, getRepairReport, runIssueChecks } from '../api';
import { useWorkerNode } from '../hooks/useWorkerNode';
import { RepairEvidence } from './RepairEvidence';
import type {
  IssueDecision,
  IssueReview,
  RunIssue,
  ValidationStatus,
  VerificationResult,
} from '../types';
import { readableCommand } from './ReviewSurface';
import { boundCriterion, criterionResult, issueCheckLabels } from '../issues';
import './Issue.css';

/** 给维护者的具体判定原因；额外原因保持后端原文可见。 */
const reasons: Record<string, string> = {
  temporary_failure: '出现临时网络错误，请核对服务状态',
  fixed: '原版本出现故障，候选已通过',
  still_failing: '候选仍有相同故障',
  regression: '原版本通过，候选出现回归',
  baseline_passed: '原版本已通过，无法确认修复效果',
  not_configured: '尚未绑定检查',
  baseline_empty_suite: '原版本检查未执行任何用例',
  candidate_empty_suite: '候选版本检查未执行任何用例',
  screenshot_missing: '缺少基线或候选截图，请核对命令输出与材料容量',
  baseline_environment_error: '原版本检查环境异常',
  candidate_environment_error: '候选检查环境异常',
  check_definition_changed: '候选修改了选定的检查脚本',
  source_changed: '检查期间源码变化或无法核实',
  container_command_invalid: '命令无法在只读容器中执行，请核对路径和输出要求',
};
/** 原始进程状态，独立于工单的综合判定。 */
const results: Record<ValidationStatus, string> = {
  unverified: '未验证',
  passed: '通过',
  failed: '未通过',
  error: '执行异常',
};
/** 审阅结果只决定该候选是否可以进入后续采纳。 */
const decisions: Record<IssueDecision['decision'], string> = {
  approve: '已批准候选',
  return: '已退回',
  defer: '已暂缓',
};

/** 一个固定参数序列只执行一组对照；不同登记名可引用相同的命令。 */
interface CommandPreview {
  names: string[]; // 依次列出指向该命令的所有检查名。
  argv: string[]; // 原始参数数组，保留空格和引号边界。
  count: number; // 使用这组证据的验收条件数量。
}

/** 按宿主冻结的完整参数序列合并预览，保留同名检查被多项条件复用的次数。 */
function previewCommands(issue: RunIssue): CommandPreview[] {
  const groups = new Map<string, CommandPreview>();
  for (const [name, argv] of Object.entries(issue.commands)) {
    const key = JSON.stringify(argv);
    const group: CommandPreview = groups.get(key) ?? { names: [], argv, count: 0 };
    group.names.push(name);
    groups.set(key, group);
  }
  for (const group of groups.values()) {
    group.count = issue.criteria.filter(
      /* 同一条件选择多个别名时只计一次。 */ (item) =>
        boundCriterion(issue, item).checks.some(/* 绑定任一别名即可复用本组证据。 */ (name) => group.names.includes(name)),
    ).length;
  }
  return Array.from(groups.values());
}

/** 展示一次原始检查；空结果只呈现未执行，输出以纯文本展示。 */
function CheckOutput({ label, result }: { label: string; result: VerificationResult | null }) {
  if (!result) return <span className="muted">{label} · 未执行</span>;
  return (
    <details>
      <summary>
        {label} · {results[result.status]} ·{' '}
        {result.exit_code === null ? '无退出码' : '退出码 ' + result.exit_code}
      </summary>
      <p className="muted">
        {result.reason} · {result.elapsed_ms} 毫秒{result.truncated ? ' · 输出已截断' : ''}
      </p>
      {result.stdout && <pre aria-label={label + '标准输出'}>{result.stdout}</pre>}
      {result.stderr && <pre aria-label={label + '错误输出'}>{result.stderr}</pre>}
    </details>
  );
}

/** 一次明确确认的验收请求；网络重试不能更换环境。 */
interface CheckBatch {
  version: number; // 发起验收时看到的记录版本。
  id: string; // 同一批网络重试的固定请求号。
  allowRetry: boolean; // 临时错误只允许额外尝试一次。
  image: string | null; // null 表示本机，否则必须为本地镜像完整 ID。
}

/** 单个固定候选的分项验收面板参数。 */
interface IssueReviewProps {
  runId: string; // 当前候选所属的运行标识。
  issue: RunIssue; // 固定验收项和可执行命令。
  review?: IssueReview; // 记录加载前无可批准版本。
  projectTest?: ValidationStatus; // 常规项目回归，未配置时省略。
  changed: boolean; // 是否有可采纳的文件改动。
  readOnly: boolean; // 旧轮、运行中、工作树失效或权限不足时只读。
  embedded?: boolean; // 审阅工作台内嵌时不再显示自链接。
  busy: boolean; // 同一运行在其他挂载实例中可能仍有检查在执行。
}

/** 展示工单及原版本、候选的逐项核验；仅在用户预览后运行检查并更新当前候选的记录。 */
export function IssueReviewPanel({
  runId,
  issue,
  review,
  projectTest,
  changed,
  readOnly: historical,
  busy,
  embedded = false,
}: IssueReviewProps) {
  const cache = useQueryClient();
  const node = useWorkerNode();
  const readOnly = historical || node?.role === 'viewer';
  const standard = issue.verification_mode === 'standard';
  const differential = !standard || Object.keys(issue.commands).length > 0; // 普通工单也可执行匹配的登记检查。
  const [showReport, setShowReport] = useState(false); // 严格模式已有独立证据，修复说明按需加载。
  const [accepted, setAccepted] = useState(''); // 确认只在当前运行和审阅版号有效。
  const identity = runId + '/' + review?.version;
  const scoped = !!issue.delivery && (!!issue.delivery.paths.length || !issue.delivery.tests); // 限制交付时严格模式也要核对改动范围。
  const evidence = useQuery({
    queryKey: ['issue-report', runId, review?.version],
    queryFn: /* 按当前运行加载，切换时取消等待。 */ ({ signal }) => getRepairReport(runId, signal),
    enabled: !!review && !review.checking && (standard || scoped || showReport),
    retry: false,
  });
  const report = evidence.data?.run_id === runId && evidence.data.version === review?.version
    && evidence.data.mode === issue.verification_mode && !evidence.error ? evidence.data : undefined;
  const [confirm, setConfirm] = useState(false); // 预览命令时不触发任何检查。
  const [category, setCategory] = useState<IssueDecision['category']>(); // 仅退回时附带分类，批准和暂缓不提交。
  const [note, setNote] = useState(''); // 仅本次人工决定的说明。
  const [allowRetry, setAllowRetry] = useState(false); // 对一批检查最多追加一次重试。
  const [docker, setDocker] = useState(!!review?.docker_image); // 重新验收时提示使用上一批的环境。
  const [image, setImage] = useState(review?.docker_image || '');
  const retry = useRef<CheckBatch | null>(null); // 网络结果未知时重试复用相同参数与编号。
  const locked = !!retry.current && retry.current.version === review?.version;
  const invalidImage = !node && docker && !/^sha256:[a-f0-9]{64}$/.test(image.trim());
  const mutation = useMutation({
    mutationKey: ['issue-action', runId],
    mutationFn: /* 版本与当时展示的证据绑定，服务端会再校验。 */ (
      action: IssueDecision | CheckBatch,
    ) =>
      'id' in action
        ? runIssueChecks(runId, action.version, action.id, action.allowRetry, action.image)
        : decideIssue(runId, action),
    onSuccess: /* 只发布服务端确认的执行或决定，离开页面后仍可回看。 */ (value, action) => {
      retry.current = null;
      setAllowRetry(false);
      setAccepted('');
      cache.setQueryData(['issue-review', runId], value);
      void cache.invalidateQueries({ queryKey: ['issue-book', issue.id] });
      if ('decision' in action) {
        setNote('');
        setCategory(undefined);
      }
    },
    onError: /* 审阅版本冲突时回查服务端，避免继续使用过期版本。 */ () => {
      setAccepted('');
      void cache.invalidateQueries({ queryKey: ['issue-report', runId] });
      void cache.invalidateQueries({ queryKey: ['issue-review', runId] });
      void cache.invalidateQueries({ queryKey: ['issue-book', issue.id] });
    },
  });
  const criteria = issue.criteria.map(
    /* 编辑顺序不改变稳定编号与证据的关联。 */ (item) => criterionResult(boundCriterion(issue, item), review),
  );
  const passed = criteria.filter(
    /* 总数只统计已完全修复的条件。 */ (result) => result.fixed,
  ).length;
  const canApprove = changed && (standard
    ? report?.can_approve && !evidence.isFetching && (!report.requires_ack || accepted === identity)
    : (!scoped || report?.can_approve && !evidence.isFetching) && passed === issue.criteria.length && (!projectTest || projectTest === 'passed'));
  const actions = !readOnly && review;
  const commands = previewCommands(issue);

  /** 明确确认后提交该批检查，失效记录、已在执行或历史轮均拒绝重复提交。 */
  function check(): void {
    if (!differential || !actions || busy || invalidImage) return;
    if (retry.current?.version !== actions.version)
      retry.current = { version: actions.version, id: crypto.randomUUID(), allowRetry: !node && allowRetry,
        image: node?.image ?? (docker ? image.trim() : null) };
    mutation.mutate(retry.current);
    setConfirm(false);
  }

  /** 决定仅针对当前补丁；批准后用户仍需在下方单独确认本地写回。 */
  function decide(decision: IssueDecision['decision']): void {
    if (actions && !busy && (decision !== 'approve' || canApprove))
      mutation.mutate({ version: actions.version, decision, note: note.trim(),
        ...(decision === 'return' && category ? { category } : {}),
        ...(standard && report?.requires_ack && decision === 'approve' ? { accept_unverified: true } : {}) });
  }

  return (
    <section aria-label={standard ? '修复报告' : '工单验收'} className="issue-review">
      <div className="issue-heading">
        <h2>{standard ? '修复报告' : '工单验收'} · 第 {issue.revision} 版</h2>
        {review?.docker_image && (
          <span className="muted" title={review.docker_image}>
            Docker 断网 · {review.docker_image.slice(7, 19)}
          </span>
        )}
        {!embedded && <a href={'/issues/' + issue.id + '/review?run=' + runId}>打开代码审阅</a>}
        {differential && <span className="issue-result-count">{passed}/{issue.criteria.length} 已修复</span>}
      </div>
      <details>
        <summary>问题描述与复现步骤</summary>
        <p>实际表现　{issue.actual}</p>
        <p>预期表现　{issue.expected}</p>
        {issue.steps && <p>复现步骤　{issue.steps}</p>}
        {issue.affected_version && <p>受影响版本　{issue.affected_version}（不改变提交基线）</p>}
        {issue.constraints && <p>已知约束　{issue.constraints}</p>}
        {issue.delivery && <p>交付范围　{issue.delivery.paths.join('、') || '全仓库'}{!issue.delivery.tests && ' · 禁止提交测试文件'}</p>}
        <span className="muted">工单原文</span>
        <pre aria-label="工单原文">{issue.description}</pre>
        <p className="muted">工单 {issue.id}</p>
        {review?.patch_sha256 && <p className="muted">补丁 SHA-256　{review.patch_sha256}</p>}
      </details>
      {!standard && scoped && !showReport && (report?.blocked || evidence.error) &&
        <Alert type="warning" title={report?.blocked || errorMessage(evidence.error)} />}
      {!standard && <Button type="link" onClick={/* 复用同一候选报告。 */ () => setShowReport(!showReport)}>
        {showReport ? '收起修复报告' : '查看修复报告'}
      </Button>}
      {(standard || showReport) && !!review && !review.checking && <>
        {report ? <RepairEvidence report={report} readOnly={readOnly || review.decision === 'approve'} />
          : evidence.isFetching ? <p role="status">读取验证记录…</p>
          : <Alert type="warning" title={evidence.error ? errorMessage(evidence.error) : '审阅版本已变化，请重新读取。'}
              action={<Button onClick={/* 重新读取报告与记录，不能沿用旧确认。 */ () => {
                setAccepted('');
                void cache.invalidateQueries({ queryKey: ['issue-review', runId] });
                void cache.invalidateQueries({ queryKey: ['issue-book', issue.id] });
                void evidence.refetch();
              }}>重新读取</Button>} />}
      </>}
      {standard && differential && !readOnly && !review?.checks.length && !review?.checking && <p className="muted">已匹配登记检查，请在批准前运行修复前后对照。</p>}
      {differential && criteria.map(
        /* 单个条件下并列展示检查，避免较晚的成功结果覆盖之前的失败。 */ ({
          item,
          rows,
          passed,
        }) => (
          <article key={item.id}>
            <div className="issue-heading">
              <strong>{item.text}</strong>
              {rows.length > 1 && (
                <span>
                  {passed}/{rows.length} 项检查通过
                </span>
              )}
            </div>
            {rows.map(
              /* 未绑定的条件保留一条占位，缺失的结果显示未验证。 */ ({ name, entry }) => {
                const status = entry?.status ?? 'unverified';
                return (
                  <div className="issue-check" data-status={status} key={name}>
                    <div className="issue-heading">
                      <span className="muted">
                        {name ?? '未绑定检查'}
                        {name && entry && ' · ' + (reasons[entry.reason] || entry.reason)}
                      </span>
                      <Tag
                        color={
                          status === 'passed'
                            ? 'success'
                            : status === 'failed'
                              ? 'error'
                              : 'default'
                        }
                      >
                        {issueCheckLabels[status]}
                      </Tag>
                    </div>
                    {name && entry && (
                      <>
                        {entry.argv.length > 0 && <code>{readableCommand(entry.argv)}</code>}
                        <CheckOutput label="原版本" result={entry.baseline} />
                        <CheckOutput label="候选补丁" result={entry.candidate} />
                      </>
                    )}
                  </div>
                );
              },
            )}
          </article>
        ),
      )}
      {differential && <div className="issue-heading">
        <span>项目回归 · {projectTest ? results[projectTest] : '未配置'}</span>
        {actions && commands.length > 0 && (
          <Button
            disabled={busy}
            loading={busy && (!mutation.variables || 'id' in mutation.variables)}
            onClick={/* 展开预览时读取已落盘的上一批环境，未知结果重试不改变参数。 */ () => {
              if (!locked) {
                setDocker(!!review?.docker_image);
                setImage(review?.docker_image || '');
                setAllowRetry(false);
              }
              setConfirm(true);
            }}
          >
            {review?.checks.length ? '重新验收' : '运行工单验收'}
          </Button>
        )}
      </div>}
      {review?.decision && (
        <div className="issue-receipt" data-decision={review.decision} role="status">
          <strong>{decisions[review.decision]}</strong>
          {review.note && <p>{review.category && <strong>{review.category} · </strong>}{review.note}</p>}
          {review.decision === 'return' && !readOnly && (
            <p className="muted">在会话中发送下一条消息时会带入退回意见。</p>
          )}
        </div>
      )}
      {review?.checking && <p role="status">正在检查原版本和候选补丁…</p>}
      {review?.check_request_id && (
        <details open={review.checking}>
          <summary>
            {review.phase || '验收记录'} · <a href={'/jobs/' + review.check_request_id}>查看作业</a>
          </summary>
          <p style={{ overflowWrap: 'anywhere' }}>{review.docker_image ? 'Docker · ' + review.docker_image : '本机验收'}</p>
          {review.steps?.map(
            /* 即使后续中断也展示已完成的回执。 */ (step, index) => (
              <div key={index}>
                {step.side === 'baseline' ? '原版' : '候选'} · {step.name} ·{' '}
                {step.result ? results[step.result.status] : '开始'}
                {step.result && (
                  <pre>
                    {step.result.stdout}
                    {step.result.stderr}
                  </pre>
                )}
              </div>
            ),
          )}
        </details>
      )}
      {review?.error && <Alert type="warning" title={review.error} />}
      {mutation.error && <Alert type="error" title={errorMessage(mutation.error)} />}
      {actions && (
        <>
          {standard && report?.requires_ack && report.can_approve && review.decision !== 'approve' && (
            <Checkbox disabled={busy || evidence.isFetching} checked={accepted === identity}
              onChange={/* 只确认当前候选，批准仍是下一次显式操作。 */ (event) => setAccepted(event.target.checked ? identity : '')}>
              我已核对未验证项并接受风险
            </Checkbox>
          )}
          <Input.TextArea
            aria-label="工单审阅意见"
            value={note}
            maxLength={2000}
            disabled={busy}
            placeholder="审阅意见，退回时必填"
            autoSize={{ minRows: 1, maxRows: 5 }}
            onChange={/* 真正确认决定后再清除草稿。 */ (event) => setNote(event.target.value)}
          />
          {note.trim() && <Select aria-label="退回类型" placeholder="退回类型（可选）" value={category}
            style={{ minWidth: 165 }} allowClear disabled={busy} onChange={setCategory}
            options={['验收遗漏', '交付越界', '回归问题', '实现质量', '需求变更'].map(
              /* 只发送明确选中的受控分类。 */ value => ({ value, label: value }))} />}
          <div className="issue-actions issue-decisions">
            <Button
              type="primary"
              disabled={busy || !canApprove || review.decision === 'approve'}
              onClick={/* 只更新工单决定。 */ () => decide('approve')}
            >
              批准候选
            </Button>
            <Button
              disabled={busy || !note.trim()}
              onClick={/* 退回必须填写原因。 */ () => decide('return')}
            >
              退回返修
            </Button>
            <Button disabled={busy} onClick={/* 暂缓保留现有证据。 */ () => decide('defer')}>
              暂缓
            </Button>
          </div>
        </>
      )}
      <Modal
        title="确认运行工单验收"
        open={confirm}
        onCancel={/* 取消预览不会执行。 */ () => setConfirm(false)}
        onOk={check}
        okButtonProps={{ disabled: busy || !actions || invalidImage }}
        okText="确认并运行"
        cancelText="取消"
      >
        <p>按下列命令分别检查原版本和候选补丁，每次限时 {issue.timeout_seconds} 秒。</p>
        {node ? <>
          <p title={node.image}>节点 {node.id} · Docker 断网验收 · {node.image.slice(7, 19)}</p>
          <p>下方为登记命令。执行时使用镜像内的 Python，工作目录为 /tmp/repo，不导出截图。</p>
        </> : <>
        <p>
          <Checkbox checked={docker} disabled={locked} onChange={/* 断网状态不重试网络错误。 */ (event) => {
            setDocker(event.target.checked);
            setAllowRetry(false);
          }}>Docker 断网验收</Checkbox>
        </p>
        {docker && <>
          <Input aria-label="本机镜像 ID" value={image} disabled={locked}
            placeholder="sha256: 后接 64 位小写十六进制数" status={image && invalidImage ? 'error' : undefined}
            onChange={/* 仅本批使用此镜像。 */ (event) => setImage(event.target.value)} />
          <p>使用本机默认 Docker 环境的 Linux 镜像，源码只读挂载到 /repo。登记的 Python 会换成镜像内解释器，不能导出截图。</p>
        </>}
        <Checkbox
          checked={allowRetry}
          disabled={locked || docker}
          onChange={/* 默认关闭，明确授权仅限此批。 */ (e) => setAllowRetry(e.target.checked)}
        >
          临时网络错误时，本批最多重试一次
        </Checkbox></>}
        {commands.map(
          /* 预览按实际命令分组，验收结果仍逐项展示。 */ ({ names, argv, count }) => (
            <div className="issue-command-preview" key={names[0]}>
              <strong>{names.join('、')}</strong>
              <pre>{readableCommand(argv)}</pre>
              {count > 1 && <p>{count} 条验收条件共享一次对照结果，原版本和候选补丁各执行一次。</p>}
            </div>
          ),
        )}
      </Modal>
    </section>
  );
}
