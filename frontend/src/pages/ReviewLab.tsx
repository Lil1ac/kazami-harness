import { useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Link, useNavigate } from 'react-router';
import { errorMessage, request } from '../api';
import { base, page, type Entry } from './labData';
import { send } from './issueBook';
import { policyLabel, reviewHome, type ReviewStamp } from './reviewPolicy';

/** 同一文件两侧的行号上界，零表示该侧文件不存在或为空。 */
interface Lines {
  path: string; // 原始仓库相对路径。
  before: number; // 修改前行数。
  after: number; // 候选行数。
}

/** 标准缺陷和审阅者意见的通用坐标。 */
interface Position {
  path: string; // 保留大小写的文件名。
  side: 'before' | 'after'; // 分别定位原版和候选。
  start: number; // 从 1 开始的首行。
  end: number; // 包含末行，跨度不超过 80 行。
  text: string; // 人工根因或独立意见。
  result?: string; // 评分后才存在。
  valid_position?: boolean; // 仅审阅意见带此标记，文件或行数不匹配时计为误报。
}

/** 脱敏的单文件差异。 */
interface Change {
  file: string; // 修改的文件。
  diff: string; // 统一格式的差异文本。
}

/** 维护者用于核对的两份差异，审阅模型只接触候选。 */
interface Material {
  revision: string; // 题目指纹。
  prompt: string; // 公开要求。
  files: Lines[]; // 允许标注的范围。
  diff: Change[]; // 原版到候选。
  reference: Change[]; // 候选到参考修复。
}

/** 已冻结标签，可多次使用同一版比较不同审阅。 */
interface Sample {
  id: string; // 固定标注版本。
  case_id: string; // 行为题编号。
  count: number; // 人工缺陷数，可为零。
  updated: string; // 标注确认时间。
}

/** 每个数字都是本次样本的计数，未决单列。 */
const metricLabels = {
  defects: '标注缺陷',
  findings: '审阅意见',
  location_hits: '位置命中',
  root_hits: '根因命中',
  false_positives: '误报',
  false_negatives: '漏报',
  pending_findings: '待判意见',
  pending_defects: '待判缺陷',
};

/** 评分结果中的独立判断依据。 */
interface Verdict {
  finding: number; // 意见序号，从零起。
  defect: number; // 标注序号，从零起。
  verdict: string; // 相同、不同、证据不足。
  reason: string; // 模型给出的解释。
}

/** 可回读的评测报告摘要。 */
interface Summary {
  id: string; // 请求对应的唯一报告。
  title: string; // 冻结时的标题。
  updated: string; // 完成时间。
  metrics: Record<keyof typeof metricLabels, number>; // 两阶段的实际计数。
}

/** 详细结果与模型调用身份。 */
interface Report extends Summary {
  sample_id: string; // 被比较的标注样本。
  split: 'dev' | 'test'; // 只能从开发报告发起进化。
  strategy?: ReviewStamp; // 导入意见时没有模型策略。
  signals: { reason: string }[]; // 单条意见可能对应多种错误。
  candidate_hash: string; // 生成差异的候选源码指纹。
  reference: string; // 可选的参考修复提交。
  findings: Position[]; // 带结论的审阅意见。
  defects: Position[]; // 带结论的人工标注。
  judge_error?: string; // 语义判定失败时的保留原因。
  reviewer?: { model: string }; // 空代表导入意见。
  judge?: { model: string }; // 空代表未调用或调用无回执。
  decisions: Verdict[]; // 模型返回的配对解释。
}

/** 标注与意见共用范围输入，files 提供有效路径，change 只更新本次草稿。 */
function Locations({
  gold,
  rows,
  files,
  change,
}: {
  gold: boolean; // 标注模式与意见模式分开保存。
  rows: Position[]; // 当前草稿。
  files: Lines[]; // 候选版本的可用坐标。
  change: (next: Position[]) => void; // 用完整数组更新父组件。
}) {
  const item = gold ? '缺陷' : '意见';
  /** 仅替换序号 i 的字段 patch，保持其余意见原样。 */
  function update(i: number, patch: Partial<Position>) {
    change(rows.map(/* 逐项不可变更新。 */ (row, j) => (i === j ? { ...row, ...patch } : row)));
  }
  return (
    <>
      {rows.map(
        /* 文件、侧和行号共同定义一处问题。 */ (row, i) => {
          const file = files.find(/* 读取所选路径。 */ (f) => f.path === row.path)!;
          const max = file[row.side];
          return (
            <fieldset key={i}>
              <legend>
                {item} {i + 1}
              </legend>
              <div className="lab-row">
                <select
                  aria-label={'文件 ' + (i + 1)}
                  value={row.path}
                  onChange={
                    /* 换文件时清空旧行号。 */ (e) => {
                      const next = files.find(
                        /* 切到存在的一侧。 */ (v) => v.path === e.target.value,
                      )!;
                      update(i, {
                        path: next.path,
                        side: next.after ? 'after' : 'before',
                        start: 1,
                        end: 1,
                      });
                    }
                  }
                >
                  {files.map(
                    /* 只列真实差异文件。 */ (f) => (
                      <option key={f.path}>{f.path}</option>
                    ),
                  )}
                </select>
                <select
                  aria-label={'版本 ' + (i + 1)}
                  value={row.side}
                  onChange={
                    /* 改动前后的行数可能不同。 */ (e) =>
                      update(i, { side: e.target.value as Position['side'], start: 1, end: 1 })
                  }
                >
                  <option value="before" disabled={!file.before}>
                    原版
                  </option>
                  <option value="after" disabled={!file.after}>
                    候选
                  </option>
                </select>
                <label>
                  起始行
                  <input
                    type="number"
                    min="1"
                    max={max}
                    required
                    value={row.start || ''}
                    onChange={
                      /* 常见单行意见只需输入一次。 */ (e) => {
                        const start = Number(e.target.value);
                        update(i, {
                          start,
                          end: row.start === row.end || start > row.end ? start : row.end,
                        });
                      }
                    }
                  />
                </label>
                <label>
                  结束行
                  <input
                    type="number"
                    min={row.start}
                    max={Math.min(max, row.start + 79)}
                    required
                    value={row.end || ''}
                    onChange={
                      /* 保留闭区间末行。 */ (e) => update(i, { end: Number(e.target.value) })
                    }
                  />
                </label>
                <button
                  type="button"
                  className="lab-push"
                  onClick={
                    /* 移除未冻结行。 */ () =>
                      change(rows.filter(/* 删除指定序号。 */ (_, j) => i !== j))
                  }
                >
                  移除
                </button>
              </div>
              <textarea
                aria-label={(gold ? '根因 ' : '审阅意见 ') + (i + 1)}
                placeholder={gold ? '触发条件、根因和影响' : '审阅者实际提出的问题'}
                required
                maxLength={1600}
                value={row.text}
                onChange={/* 保存具体判断。 */ (e) => update(i, { text: e.target.value })}
              />
            </fieldset>
          );
        },
      )}
      <button
        type="button"
        disabled={!files.length || rows.length >= (gold ? 24 : 30)}
        onClick={
          /* 默认定位第一个变更文件。 */ () =>
            change([
              ...rows,
              {
                path: files[0].path,
                side: files[0].after ? 'after' : 'before',
                start: 1,
                end: 1,
                text: '',
              },
            ])
        }
      >
        添加{item}
      </button>
    </>
  );
}

/** 选择题目 caseId 后展示候选和参考解；samples 只属于当前题目，可复用既有标注。 */
function ReviewForm({ caseId, samples }: { caseId: string; samples: Sample[] }) {
  const cache = useQueryClient();
  const navigate = useNavigate();
  const [labels, label] = useState<Position[]>([]);
  const [findings, enter] = useState<Position[]>([]);
  const [reviewed, setReviewed] = useState(false);
  const [sample, pick] = useState('');
  const [model, setModel] = useState(false);
  const [policy, selectPolicy] = useState('active'); // 仅在独立模型模式下生效。
  const [judge, setJudge] = useState(false);
  const [confirmed, confirm] = useState(false);
  const key = useRef({ signature: '', id: '' }); // 仅在相同确认内容重试时共用。
  const material = useQuery({
    queryKey: ['lab', 'review-case', caseId],
    queryFn: /* 仅读取冻结差异。 */ () => request<Material>(base + '/review-cases/' + caseId),
  });
  const freeze = useMutation({
    mutationFn: /* 人工确认后的空数组表示无缺陷。 */ () =>
      send<Sample>(base + '/review-samples', {
        case_id: caseId,
        revision: material.data?.revision,
        defects: labels,
        reviewed,
      }),
    onSuccess: /* 固定同一版本，不把标注填入审阅意见。 */ (saved) => {
      pick(saved.id);
      void cache.invalidateQueries({ queryKey: ['lab', 'review-samples'] });
    },
  });
  const body = { findings: model ? null : findings, judge, confirmed, policy: model ? policy : undefined };
  const signature = JSON.stringify([sample, body]); // 改变样本、意见或授权时不能假装是原请求重试。
  const rate = useMutation({
    mutationFn: /* 相同的网络重试只查询原回执。 */ (submitted: string) => {
      if (submitted !== signature) throw new Error('评分内容已变化，请重新确认。');
      if (key.current.signature !== signature) key.current = { signature, id: crypto.randomUUID() };
      return send<Report>(base + '/review-samples/' + sample + '/score', {
        ...body,
        request_id: key.current.id,
      });
    },
    onSuccess: /* 保留可分享的报告位置并刷新历史列表。 */ (saved) => {
      cache.setQueryData(['lab', 'review-report', saved.id], saved);
      void cache.invalidateQueries({ queryKey: ['lab', 'review-samples'] });
      void navigate(page + 'review&id=' + saved.id);
    },
  });
  const error = material.error || freeze.error || rate.error;
  const data = material.data;
  if (!data) return error ? <p role="alert">{errorMessage(error)}</p> : <p>正在核对题目版本…</p>;
  const online = model || judge;
  const retry = rate.isError && rate.variables === signature; // 不确定是否送达时优先查原编号。
  return (
    <>
      <p>{data.prompt}</p>
      <div className="lab-columns">
        {(
          [
            ['候选变更', data.diff],
            ['候选与参考修复的差异', data.reference],
          ] as [string, Change[]][]
        ).map(
          /* 人工参照；审阅者仅接收左侧。 */ ([title, changes]) => (
            <details key={title} open={title === '候选变更'}>
              <summary>
                {title} · {changes.length} 个文件
              </summary>
              {changes.map(
                /* 按文件核对原始行号。 */ (change) => (
                  <pre key={change.file}>{change.diff}</pre>
                ),
              )}
            </details>
          ),
        )}
      </div>
      {samples.length > 0 && (
        <div className="lab-row">
          <label>
            标注版本{' '}
            <select
              aria-label="标注版本"
              value={sample}
              disabled={rate.isPending || freeze.isPending}
              onChange={
                /* 切换版本必须重新确认。 */ (e) => {
                  pick(e.target.value);
                  confirm(false);
                }
              }
            >
              <option value="">新建标注</option>
              {samples.map(
                /* 同一题可多次独立标注。 */ (s) => (
                  <option key={s.id} value={s.id}>
                    {new Date(s.updated).toLocaleString()} · {s.count} 个缺陷
                  </option>
                ),
              )}
            </select>
          </label>
        </div>
      )}
      {error && <p role="alert">{errorMessage(error)}</p>}
      {!sample ? (
        <form
          onSubmit={
            /* 仅保存标注。 */ (event) => {
              event.preventDefault();
              if (reviewed) freeze.mutate();
            }
          }
        >
          <h2>核对标准缺陷</h2>
          <Locations
            gold
            rows={labels}
            files={data.files}
            change={
              /* 修改后重新确认。 */ (next) => {
                label(next);
                setReviewed(false);
              }
            }
          />
          <div className="lab-row">
            <label>
              <input
                type="checkbox"
                checked={reviewed}
                onChange={/* 用户确认标注完整。 */ (e) => setReviewed(e.target.checked)}
              />
              已核对全部缺陷
            </label>
            {!labels.length && <span>当前标为无缺陷样本</span>}
            <button className="lab-main" disabled={!reviewed || freeze.isPending}>
              冻结标注
            </button>
          </div>
        </form>
      ) : (
        <form
          onSubmit={
            /* 让用户先看到模型调用范围。 */ (event) => {
              event.preventDefault();
              if (!online || confirmed) rate.mutate(signature);
            }
          }
        >
          <h2>提交审阅结果</h2>
          <fieldset disabled={rate.isPending}>
            <label>
              <input
                type="checkbox"
                checked={model}
                onChange={
                  /* 独立请求不共享人工金标。 */ (e) => {
                    setModel(e.target.checked);
                    confirm(false);
                  }
                }
              />
              让模型独立审阅候选
            </label>
            {model && <label>审阅策略
              <select value={policy} onChange={/* 切换后需重新授权此次模型请求。 */ e => {
                selectPolicy(e.target.value);
                confirm(false);
              }}>
                <option value="active">项目当前策略</option>
                <option value="baseline">基础策略</option>
              </select>
            </label>}
            {!model && (
              <Locations
                gold={false}
                rows={findings}
                files={data.files}
                change={
                  /* 编辑后重新确认外发范围。 */ (next) => {
                    enter(next);
                    confirm(false);
                  }
                }
              />
            )}
            {!model && !findings.length && <p>当前审阅结果为零条意见</p>}
            <label>
              <input
                type="checkbox"
                checked={judge}
                onChange={
                  /* 先定位，只有重叠项需要模型判断。 */ (e) => {
                    setJudge(e.target.checked);
                    confirm(false);
                  }
                }
              />
              独立模型复核根因
            </label>
            {online ? (
              <label>
                <input
                  type="checkbox"
                  checked={confirmed}
                  onChange={/* 仅授权本次。 */ (e) => confirm(e.target.checked)}
                />
                确认向配置的模型发送{model ? '公开题面和候选差异' : ''}
                {model && judge ? '、' : ''}
                {judge ? '重叠意见、标注和局部代码' : ''}，可能产生费用
              </label>
            ) : (
              <p>仅在本地核对位置，根因留待复核。</p>
            )}
            <button className="lab-main" disabled={online && !confirmed}>
              {rate.isPending ? '评分中…' : retry ? '重试原请求' : '开始评分'}
            </button>
            {retry && (
              <button
                type="button"
                onClick={
                  /* 换号前撤销上次授权，避免同一动作多次计费。 */ () => {
                    key.current = { signature: '', id: '' };
                    confirm(false);
                    rate.reset();
                  }
                }
              >
                新建评分请求
              </button>
            )}
          </fieldset>
        </form>
      )}
    </>
  );
}

/** 显示 id 对应的持久化审阅结果；刷新页面不会发起评分。 */
function ReviewReport({ id }: { id: string }) {
  const report = useQuery({
    queryKey: ['lab', 'review-report', id],
    queryFn: /* 只回读历史结果。 */ () => request<Report>(base + '/review-reports/' + id),
  });
  const data = report.data;
  if (!data)
    return report.error ? <p role="alert">{errorMessage(report.error)}</p> : <p>读取报告中…</p>;
  const names: Record<string, string> = {
    hit: '根因命中',
    pending: '待复核',
    false_positive: '误报',
    false_negative: '漏报',
    same: '同一根因',
    different: '不同根因',
    unknown: '证据不足',
  };
  return (
    <>
      <div className="lab-row">
        <h2>{data.title}</h2>
        <Link to={page + 'review'}>返回样本</Link>
        <a href={base + '/review-reports/' + id} download={'review-' + id + '.json'}>
          下载 JSON
        </a>
      </div>
      <p>
        候选 {data.candidate_hash.slice(0, 12)} · 审阅 {data.reviewer?.model || '导入意见'} ·{' '}
        {data.judge?.model ? '根因复核 ' + data.judge.model : '无模型复核回执'}
      </p>
      {data.strategy && <p>{policyLabel(data.strategy)}{' '}
        {data.strategy.evolution && <Link to={reviewHome + '&id=' + data.strategy.evolution}>策略详情</Link>}
      </p>}
      {!!data.signals?.length && <div className="lab-row">
        <strong>{[...new Set(data.signals.map(/* 合并相同归因。 */ s => s.reason))].join(' · ')}</strong>
        {data.split === 'dev' && !data.judge_error && !data.metrics.pending_findings && !data.metrics.pending_defects &&
          <Link className="lab-main" to={reviewHome + '&report=' + data.id}>基于本次结果进化</Link>}
      </div>}
      {data.judge_error && <p role="alert">{data.judge_error}</p>}
      <dl className="lab-counts">
        {Object.entries(metricLabels).map(
          /* 待判不并入误报漏报。 */ ([key, label]) => (
            <div key={key}>
              <dt>{label}</dt>
              <dd>{data.metrics[key as keyof typeof metricLabels]}</dd>
            </div>
          ),
        )}
      </dl>
      <div className="lab-columns">
        {[data.findings, data.defects].map(
          /* 分开看误报和漏报。 */ (items, group) => (
            <section key={group}>
              <h3>{group ? '标准缺陷' : '审阅意见'}</h3>
              {!items.length && <p>无</p>}
              {items.map(
                /* 保留原始行坐标和意见编号。 */ (row, i) => (
                  <div key={i} className="lab-entry">
                    <p>
                      <strong>
                        #{i + 1} · {names[row.result!]}
                      </strong>
                      {' · '}
                      <code>{row.path}</code> · {row.side === 'before' ? '原版' : '候选'}{' '}
                      {row.start}–{row.end}
                      {row.valid_position === false && ' · 文件或行号无效'}
                    </p>
                    <p>{row.text}</p>
                  </div>
                ),
              )}
            </section>
          ),
        )}
      </div>
      {data.decisions.length > 0 && <h2>复核依据</h2>}
      {data.decisions.map(
        /* 对应左右列表实际编号。 */ (v, i) => (
          <p key={i}>
            意见 #{v.finding + 1} → 缺陷 #{v.defect + 1} · {names[v.verdict]}　{v.reason}
          </p>
        ),
      )}
    </>
  );
}

/** 维护者从 entries 选择行为题打标；传入报告 id 时只回读单份结果。 */
export function ReviewLab({ entries, id }: { entries: Entry[]; id: string }) {
  const [caseId, select] = useState('');
  const index = useQuery({
    queryKey: ['lab', 'review-samples'],
    queryFn: /* 目录不含私有标注。 */ () =>
      request<{ samples: Sample[]; reports: Summary[] }>(base + '/review-samples'),
    enabled: !id,
  });
  if (id) return <ReviewReport id={id} />;
  const cases = entries.filter(
    /* 归档题仅回看报告。 */ (row) => !row.archived && row.mode === 'validation',
  );
  return (
    <>
      <div className="lab-row">
        <h2>PR 审阅评测</h2>
        <Link to={reviewHome}>审阅策略进化</Link>
        <select
          aria-label="评测题目"
          value={caseId}
          onChange={/* 更换题目卸载旧标注。 */ (e) => select(e.target.value)}
        >
          <option value="">选择含候选变更的行为题</option>
          {cases.map(
            /* 展示同名题的项目和版本。 */ (item) => (
              <option key={item.id} value={item.id}>
                {item.project} · {item.title} · v{item.version} · {item.split === 'test' ? '留出' : '开发'}
              </option>
            ),
          )}
        </select>
        <Link to={page + 'cases'}>打开题库</Link>
      </div>
      {index.error && <p role="alert">{errorMessage(index.error)}</p>}
      {caseId && (
        <ReviewForm
          key={caseId}
          caseId={caseId}
          samples={
            index.data?.samples.filter(/* 仅复用当前候选标签。 */ (s) => s.case_id === caseId) || []
          }
        />
      )}
      <h2>历史评分</h2>
      {!index.data?.reports.length && <p>暂无评分记录</p>}
      {index.data?.reports.map(
        /* 日期和各项计数允许回到失败批次。 */ (r) => (
          <Link className="lab-list" key={r.id} to={page + 'review&id=' + r.id}>
            <strong>{r.title}</strong>
            <span>
              根因命中 {r.metrics.root_hits} / {r.metrics.defects}
            </span>
            <span>
              误报 {r.metrics.false_positives} · 漏报 {r.metrics.false_negatives} · 待判缺陷{' '}
              {r.metrics.pending_defects}
            </span>
            <time className="lab-push">{new Date(r.updated).toLocaleString()}</time>
          </Link>
        ),
      )}
    </>
  );
}
