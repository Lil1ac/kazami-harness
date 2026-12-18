import { useEffect, useRef, useState, type FormEvent } from 'react';
import { Link } from 'react-router';
import { useMutation, useQuery } from '@tanstack/react-query';
import { request, errorMessage } from '../api';
import { send } from './issueBook';
import { base, page, label, percent, useLabChange, words, type Study, type Block } from './labData';

/** 匿名阅读页只能取得当前任务的公开事实。 */
interface Reading {
  id: string; // 宿主分配的稳定编号。
  done?: boolean; // 当前分派完成情况。
  prompt: string; // 经确认可发送给模型的题面。
  criteria: string[]; // 公开验收条件。
  checks: Record<string, string>; // 按已登记的公开检查名记录。
  blocks: Block[]; // 逐文件差异。
}
/** 封卷后供人工复核的单份答卷。 */
interface Answer {
  id: string; // 宿主分配的稳定编号。
  person: string; // 研究内匿名编号。
  arm: string; // 交替分配的展示组别。
  defects: string[]; // 已复核标准缺陷编号。
  cause: string; // 用于核对判断的根因描述。
  disputed: boolean; // 复核者意见不一致。
  correct: boolean; // 批准判断与独立标签是否吻合。
  note?: { reason: string }; // 无分歧时的有效复核结论。
  answer: {
    // 参与者提交且不可改写的原始判断。
    cause: string; // 用于核对判断的根因描述。
    approve: boolean; // 是否接受候选。
    findings: string[]; // 需要逐项匹配缺陷的意见。
    active_ms: number; // 聚焦且可见的实际阅读毫秒数。
    files: string[]; // 按参与者给出的优先级排序。
    symbols: string[]; // 涉及的符号名。
  };
}
/** 只有已封卷研究提供逐份答卷与分组。 */
interface Closed extends Study {
  rows?: Answer[]; // 封卷后可逐份核对的答卷。
  groups?: Record<string, Record<string, number | null>>; // 按组别划分的策略或结果。
}

/** 单题 item 的有效计时只累计可见且聚焦的阅读区间。提交后 next 领取下一题。 */
function ReadingForm({ item, next }: { item: Reading; next: () => void }) {
  const elapsed = useRef(0),
    opened = useRef(0),
    since = useRef<number | null>(null);
  const change = useLabChange();
  /** 先结算上段时间再根据当前可见性开始新段。 */
  function measure() {
    const now = performance.now();
    if (since.current !== null) elapsed.current += now - since.current;
    since.current = document.visibilityState === 'visible' && document.hasFocus() ? now : null;
  }
  useEffect(
    /* 仅在当前题存在时监听失焦。 */ () => {
      measure();
      document.addEventListener('visibilitychange', measure);
      window.addEventListener('focus', measure);
      window.addEventListener('blur', measure);
      return /* 离开题目停止计时。 */ () => {
        document.removeEventListener('visibilitychange', measure);
        window.removeEventListener('focus', measure);
        window.removeEventListener('blur', measure);
        since.current = null;
      };
    },
    [],
  );
  /** 从明确选择的提交按钮读取本次判定，不设默认通过。 */
  function answer(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    measure();
    const data = new FormData(e.currentTarget);
    change.mutate(
      {
        path: '/responses/' + item.id,
        body: {
          approve: data.get('decision') === 'yes',
          cause: data.get('cause'),
          findings: String(data.get('findings') || '')
            .split('\n')
            .filter(/* 空行不算意见。 */ (x) => x.trim()),
          files: words(String(data.get('files'))),
          symbols: words(String(data.get('symbols'))),
          opened: opened.current,
          active_ms: Math.max(1, Math.round(elapsed.current)),
        },
      },
      { onSuccess: next },
    );
  }
  return (
    <form onSubmit={answer}>
      <h2>{item.prompt}</h2>
      <ul>
        {item.criteria.map(
          /* 展示公开条件。 */ (c, i) => (
            <li key={i}>{c}</li>
          ),
        )}
      </ul>
      <div className="lab-row">
        {Object.entries(item.checks).map(
          /* 只展示公开检查。 */ ([k, v]) => (
            <span key={k}>
              {label(k)} · {label(v)}
            </span>
          ),
        )}
      </div>
      {item.blocks.map(
        /* 两组差异仅在是否按意图组织。 */ (b) => (
          <details
            className="lab-panel"
            key={b.file}
            onToggle={
              /* 仅统计打开。 */ (e) => {
                if (e.currentTarget.open) opened.current++;
              }
            }
          >
            <summary>
              {b.intent && b.intent + ' · '}
              {b.file}
            </summary>
            <pre>{b.diff}</pre>
          </details>
        ),
      )}
      <div className="lab-grid">
        <label>
          相关文件
          <input name="files" />
        </label>
        <label>
          涉及符号
          <input name="symbols" />
        </label>
      </div>
      <label>
        根因和判断依据
        <textarea name="cause" required />
      </label>
      <label>
        审阅意见，每行一条
        <textarea name="findings" />
      </label>
      <div className="lab-row">
        <label>
          <input type="radio" required name="decision" value="yes" /> 接受
        </label>
        <label>
          <input type="radio" name="decision" value="no" /> 退回
        </label>
        <button className="lab-main" disabled={change.isPending || change.isSuccess}>
          提交并继续
        </button>
      </div>
      {change.error && <p role="alert">{errorMessage(change.error)}</p>}
    </form>
  );
}

/** 为研究 id 领取匿名题目，不拉取管理端的答案、组别信息或历史得分。 */
export function ReviewSession({ id }: { id: string }) {
  const [person, set] = useState('');
  const current = useMutation({
    mutationFn: /* 领取重试返回原分配。 */ () =>
      send<Reading>(base + '/studies/' + id + '/next', { participant: person.trim() }),
    retry: false,
  });
  if (current.data?.done) return <h2>答卷已保存，本次审阅结束。</h2>;
  return (
    <>
      <h1>候选审阅</h1>
      {current.error && <p role="alert">{errorMessage(current.error)}</p>}
      {current.data ? (
        <ReadingForm
          key={current.data.id}
          item={current.data}
          next={/* 跳转下一题。 */ () => current.mutate()}
        />
      ) : (
        <div className="lab-row">
          <input
            placeholder="匿名编号"
            aria-label="匿名编号"
            value={person}
            onChange={/* 不写入个人资料。 */ (e) => set(e.target.value)}
          />
          <button
            className="lab-main"
            disabled={current.isPending || !person.trim()}
            onClick={/* 用户开始时才发题。 */ () => current.mutate()}
          >
            开始审阅
          </button>
        </div>
      )}
    </>
  );
}
/** 为已封卷 response 的每条审阅意见分别记录命中缺陷和有效性。 */
function Annotation({ response: r }: { response: Answer }) {
  const change = useLabChange();
  /** 根据 e 中当前复核人的选择追加记录，保留分歧。 */
  function save(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const form = new FormData(e.currentTarget);
    /** 将人为选择的 v 映射到三态值。 */
    function decision(v: FormDataEntryValue | null) {
      return v ? v === 'yes' : null;
    }
    change.mutate({
      path: '/responses/' + r.id + '/annotation',
      body: {
        reviewer: form.get('reviewer'),
        reason: form.get('reason'),
        correct: decision(form.get('correct')),
        matches: form.getAll('match'),
        useful: form.getAll('useful').map(decision),
      },
    });
  }
  return (
    <details className="lab-panel">
      <summary>
        {r.arm} · {r.person} · {r.answer.approve ? '接受' : '退回'} ·{' '}
        {r.correct ? '判断正确' : '判断错误'} ·{' '}
        {r.disputed ? '存在分歧' : r.note ? '已复核' : '待复核'}
      </summary>
      <p>
        标准根因　{r.cause || '未标注'} · {r.defects.join('、') || '无缺陷'}
      </p>
      <p>
        参与者　{r.answer.cause} · {r.answer.files.join('、')} · {r.answer.symbols.join('、')}
      </p>
      {r.note && <p>复核记录　{r.note.reason}</p>}
      <form onSubmit={save}>
        <div className="lab-row">
          <input required placeholder="独立复核人编号" name="reviewer" />
          <select aria-label="根因判断" name="correct">
            <option value="">根因未判定</option>
            <option value="yes">根因正确</option>
            <option value="no">根因错误</option>
          </select>
        </div>
        {r.answer.findings.map(
          /* 每条意见独立核对。 */ (f, i) => (
            <div className="lab-row" key={i}>
              <span>{f}</span>
              <select name="match" aria-label="匹配缺陷">
                <option value="">未匹配</option>
                {r.defects.map(
                  /* 仅允许人工标注编号。 */ (d) => (
                    <option key={d}>{d}</option>
                  ),
                )}
              </select>
              <select name="useful" aria-label="意见价值">
                <option value="">未判定</option>
                <option value="yes">有帮助</option>
                <option value="no">无帮助</option>
              </select>
            </div>
          ),
        )}
        <label>
          复核依据
          <textarea required name="reason" />
        </label>
        <button disabled={change.isPending}>提交复核</button>
        {change.error && <p role="alert">{errorMessage(change.error)}</p>}
      </form>
    </details>
  );
}
/** 由 studies 展示真实进度，id 非空时读取已封卷研究并开放复核。 */
export function Studies({ studies, id }: { studies: Study[]; id: string }) {
  const change = useLabChange();
  const q = useQuery({
    queryKey: ['lab', 'study', id],
    queryFn: /* 只读取当前研究。 */ () => request<Closed>(base + '/studies/' + id),
    enabled: !!id,
  });
  const labels = {
    accuracy: '判断正确率',
    detection: '缺陷检出率',
    wrong_approval: '误放率',
    false_positive: '误拒率',
    precision: '意见精确率',
    recall: '缺陷召回率',
    cause: '根因正确率',
    useful: '有效意见',
    files: '前三文件召回率',
    symbols: '符号精确率',
    symbol_recall: '符号召回率',
  };
  if (id)
    return (
      <>
        <h2>{q.data?.name}</h2>
        {q.error && <p role="alert">{errorMessage(q.error)}</p>}
        <div className="lab-columns">
          {Object.entries(q.data?.groups || {}).map(
            /* 明确用答卷数而非人数作分母。 */ ([arm, g]) => (
              <article className="lab-panel" key={arm}>
                <h3>{arm === 'A' ? '原始差异' : '分组差异'}</h3>
                <p>
                  {g.count} 份 · 缺陷候选 {g.flawed} · 正常候选 {g.clean} · 已复核 {g.reviewed}
                </p>
                <p>
                  前台时间中位数{' '}
                  {g.active_ms == null ? '—' : (g.active_ms / 1000).toFixed(1) + ' 秒'} · 展开{' '}
                  {g.opened} 次
                </p>
                {Object.entries(labels).map(
                  /* 未复核的指标不补零。 */ ([k, n]) => (
                    <div className="lab-row" key={k}>
                      {n}
                      <b className="lab-push">{percent(g[k])}</b>
                    </div>
                  ),
                )}
              </article>
            ),
          )}
        </div>
        {q.data?.rows?.map(
          /* 每份答卷单独复核。 */ (r) => (
            <Annotation key={r.id} response={r} />
          ),
        )}
      </>
    );
  return (
    <>
      <div className="lab-row">
        <h2>审阅研究</h2>
        <Link to="/issues?study=1">开发练习</Link>
        <Link to={page + 'cases'}>选择真实候选</Link>
      </div>
      <p>
        从题库选取至少两个不同题族的已复核候选。按参与者交替安排原始差异和分组差异，每人每个题族只读一次。
      </p>
      {change.error && <p role="alert">{errorMessage(change.error)}</p>}
      {studies.map(
        /* 封卷后才开放标签和复核。 */ (s) => (
          <div className="lab-list" key={s.id}>
            <strong>{s.name}</strong>
            <span>
              {s.people} 人 · {s.submitted} 份 · {s.pending} 未交
            </span>
            {s.closed ? (
              <Link to={page + 'results&id=' + s.id}>查看与复核</Link>
            ) : (
              <>
                <Link to={page + 'read&id=' + s.id}>参与审阅</Link>
                <button
                  disabled={change.isPending}
                  onClick={
                    /* 确认未完成答卷停止提交。 */ () => {
                      if (window.confirm('封卷后不能继续答题，确认结束？'))
                        change.mutate({
                          path: '/studies/' + s.id + '/close',
                          to: 'results&id=' + s.id,
                        });
                    }
                  }
                >
                  封卷
                </button>
              </>
            )}
          </div>
        ),
      )}
    </>
  );
}
