import { useEffect, useRef, useState } from 'react';
import { useQuery, useMutation } from '@tanstack/react-query';
import { Button, Checkbox, Input, InputNumber, Select } from 'antd';
import { request } from '../api';
import { send } from './issueBook';
import { Failure } from './IssuesPage';

const path = '/api/issue-study'; // 与真实工单和模型账单独立。
interface Sample {
  id: string; // 服务端题号，回答前不返回标准标注。
  arm: string; // A 原始视图，B 附固定提示。
  prompt: string; // 维护要求。
  baseline: string; // 原始表现。
  blocks: { file: string; diff: string; intent?: string }[]; // 两组使用同一补丁。
  tests: string; // 相同测试输出。
  hint?: string; // B 组固定审阅提示。
}
interface Answer {
  id: string; // 练习记录。
  title: string; // 提交后揭示标准标签。
  correct: boolean; // 行为判断是否正确。
  reason: string; // 参考理由。
  response: { cause: string; active_ms: number }; // 人工说明和有效时长。
  annotation?: object; // 已完成复核时存在。
}
const metrics: Record<string, string> = {
  count: '样本数',
  active_ms: '有效时间（毫秒）',
  file_hit: '文件命中率',
  recall_at_3: '前三文件召回率',
  symbol_precision: '符号准确率',
  cause_accuracy: '根因正确率',
  evidence_precision: '有效证据比例',
  defect_recall: '缺陷类型识别率',
  false_positive: '误报率',
  wrong_approvals: '错误批准次数',
  wrong_approval_rate: '错误批准率',
  useful_rate: '有效意见比例',
  opened: '查看文件次数',
  questions: '补问次数',
  repairs: '返修轮数',
  interventions: '人工介入',
  model_calls: '模型调用次数',
  cost: '模型费用',
}; // 缺测值保留为空。

/** 展示开发练习与实测记录，开始前不获取题面或启动计时。 */
export function Study() {
  const [sample, setSample] = useState<Sample>();
  const results = useQuery({
    queryKey: ['issue-study'],
    queryFn: /* 仅已提交记录。 */ () =>
      request<{ groups: Record<string, Record<string, number | null>>; rows: Answer[] }>(path),
  });
  const start = useMutation({
    mutationFn: /* 服务端控制顺序。 */ () => send<Sample>(path, {}),
    onSuccess: setSample,
  });
  return (
    <>
      <div className="ib-row">
        <h1>审阅对照</h1>
        {!sample && (
          <Button
            type="primary"
            loading={start.isPending}
            onClick={/* 用户主动开始。 */ () => start.mutate()}
          >
            开始练习
          </Button>
        )}
      </div>
      <p className="muted">开发样本，B 组附固定审阅提示。练习成绩不用于推算正式收益。</p>
      <Failure error={start.error || results.error} />
      {sample ? (
        <Trial
          key={sample.id}
          item={sample}
          done={
            /* 提交后揭示标签。 */ () => {
              setSample(undefined);
              void results.refetch();
            }
          }
        />
      ) : (
        results.data && (
          <div className="ib-layout">
            <section>
              <div className="ib-row">
                <h2>本机对照记录</h2>
                <a
                  download="issue-study.json"
                  href={
                    'data:application/json;charset=utf-8,' +
                    encodeURIComponent(JSON.stringify(results.data, null, 2))
                  }
                >
                  导出 JSON
                </a>
              </div>
              <table>
                <thead>
                  <tr>
                    <th>指标</th>
                    <th>A 原始差异</th>
                    <th>B 结构化审阅</th>
                  </tr>
                </thead>
                <tbody>
                  {Object.entries(metrics).map(
                    /* 分母为零时不报告百分比。 */ ([key, label]) => (
                      <tr key={key}>
                        <td>{label}</td>
                        {['A', 'B'].map(
                          /* 两组独立统计。 */ (arm) => (
                            <td key={arm}>{results.data.groups[arm][key] ?? '—'}</td>
                          ),
                        )}
                      </tr>
                    ),
                  )}
                </tbody>
              </table>
            </section>
            <aside>
              <h2>人工复核</h2>
              {!results.data.rows.length && <p className="muted">暂无已提交的练习</p>}
              {results.data.rows
                .slice()
                .reverse()
                .map(
                  /* 复核只对已提交样本开放。 */ (row) => (
                    <Annotation
                      key={row.id}
                      row={row}
                      refresh={/* 同步指标。 */ () => void results.refetch()}
                    />
                  ),
                )}
            </aside>
          </div>
        )
      )}
    </>
  );
}

/** 按前台实际活动累积毫秒，等待网络、离开窗口、手动暂停都不计入。 */
function Trial({ item, done }: { item: Sample; done: () => void }) {
  const [paused, setPaused] = useState(false);
  const [fields, setFields] = useState({ files: '', symbols: '', cause: '', decision: '' });
  const [counts, setCounts] = useState({ questions: 0, repairs: 0, interventions: 0 });
  const opened = useRef(0);
  const total = useRef(0);
  const since = useRef(0);
  /** 对齐页面可见性和聚焦状态，多次离开不能重复结算。 */
  function account(active: boolean) {
    const stamp = performance.now();
    if (since.current) total.current += stamp - since.current;
    since.current = active ? stamp : 0;
  }
  const save = useMutation({
    mutationFn: /* 点击后立即停止，排除传输等待。 */ () => {
      account(false);
      return send(path + '/' + item.id, {
        ...fields,
        ...counts,
        files: fields.files.split(/[,，\s]+/).filter(Boolean),
        symbols: fields.symbols.split(/[,，\s]+/).filter(Boolean),
        active_ms: Math.max(1, Math.round(total.current)),
        opened: opened.current,
      });
    },
    onSuccess: done,
  });
  useEffect(
    /* 同步窗口前后台。 */ () => {
      /** 仅当窗口可见、聚焦且未暂停时计时。 */
      function sync() {
        account(!paused && !save.isPending && !document.hidden && document.hasFocus());
      }
      sync();
      document.addEventListener('visibilitychange', sync);
      window.addEventListener('focus', sync);
      window.addEventListener('blur', sync);
      return /* 卸载时停止计时。 */ () => {
        account(false);
        document.removeEventListener('visibilitychange', sync);
        window.removeEventListener('focus', sync);
        window.removeEventListener('blur', sync);
      };
    },
    [paused, save.isPending],
  );
  return (
    <section className="ib-stack">
      <div className="ib-row">
        <h2>{item.arm} 组</h2>
        <Button onClick={/* 暂停时隐藏题面。 */ () => setPaused(!paused)}>
          {paused ? '继续计时' : '暂停计时'}
        </Button>
      </div>
      {!paused && (
        <>
          <p>{item.prompt}</p>
          <p>{item.baseline}</p>
          {item.blocks.map(
            /* 展开才统计查看次数。 */ (block) => (
              <details
                key={block.file}
                onToggle={
                  /* 收起不计数。 */ (e) => {
                    if (e.currentTarget.open) opened.current++;
                  }
                }
              >
                <summary>
                  {block.intent}　{block.file}
                </summary>
                <pre>{block.diff}</pre>
              </details>
            ),
          )}
          <pre>{item.tests}</pre>
          {item.hint && <p>审阅提示　{item.hint}</p>}
          <Input
            placeholder="相关文件，按相关性用逗号分隔"
            value={fields.files}
            onChange={/* 保留预测顺序。 */ (e) => setFields({ ...fields, files: e.target.value })}
          />
          <Input
            placeholder="相关函数，用逗号分隔"
            value={fields.symbols}
            onChange={/* 函数级定位。 */ (e) => setFields({ ...fields, symbols: e.target.value })}
          />
          <Select
            aria-label="主要判断"
            placeholder="选择主要判断"
            value={fields.decision || undefined}
            onChange={/* 只允许一个主要判断。 */ (decision) => setFields({ ...fields, decision })}
            options={Object.entries({
              approve: '批准',
              partial: '只修复部分路径',
              edge: '遗漏边界',
              contract: '违反约束',
              unrelated: '存在无关修改',
            }).map(/* 不给出标准答案。 */ ([value, label]) => ({ value, label }))}
          />
          <Input.TextArea
            value={fields.cause}
            placeholder="根因与判断依据"
            onChange={/* 提交后供复核。 */ (e) => setFields({ ...fields, cause: e.target.value })}
          />
          <div className="ib-row">
            {(['questions', 'repairs', 'interventions'] as const).map(
              /* 由用户明确登记外部动作。 */ (key) => (
                <label key={key}>
                  {metrics[key]}{' '}
                  <InputNumber
                    min={0}
                    value={counts[key]}
                    precision={0}
                    onChange={/* 未发生时填零。 */ (n) => setCounts({ ...counts, [key]: n ?? 0 })}
                  />
                </label>
              ),
            )}
          </div>
          <Button
            type="primary"
            disabled={!fields.decision || !fields.cause.trim()}
            loading={save.isPending}
            onClick={/* 一次提交。 */ () => save.mutate()}
          >
            提交判断
          </Button>
          <Failure error={save.error} />
        </>
      )}
    </section>
  );
}

/** 独立标注根因和引用有效性，未标注记录不参与这些指标。 */
function Annotation({ row, refresh }: { row: Answer; refresh: () => void }) {
  const [valid, setValid] = useState(0);
  const [total, setTotal] = useState(0);
  const [correct, setCorrect] = useState(false);
  const [useful, setUseful] = useState<string>('none');
  const save = useMutation({
    mutationFn: /* 不覆盖首次判断。 */ () =>
      send(
        path + '/' + row.id + '/annotation',
        {
          cause_correct: correct,
          evidence_total: total,
          evidence_valid: valid,
          useful: useful === 'none' ? null : useful === 'yes',
        },
        'PUT',
      ),
    onSuccess: refresh,
  });
  return (
    <article className="ib-stack">
      <strong>
        {row.title} · {row.correct ? '判断正确' : '需复核'}
      </strong>
      <p>{row.reason}</p>
      <small>
        {row.response.cause} · {(row.response.active_ms / 1000).toFixed(1)} 秒
      </small>
      {row.annotation ? (
        <span>已标注</span>
      ) : (
        <>
          <Checkbox
            checked={correct}
            onChange={/* 与题型判断分开。 */ (e) => setCorrect(e.target.checked)}
          >
            根因解释正确
          </Checkbox>
          <label>
            引用数{' '}
            <InputNumber
              min={0}
              value={total}
              onChange={/* 实际复核数。 */ (n) => setTotal(n ?? 0)}
            />
          </label>
          <label>
            有效数{' '}
            <InputNumber
              min={0}
              max={total}
              value={valid}
              onChange={/* 有效子集。 */ (n) => setValid(n ?? 0)}
            />
          </label>
          <Select
            value={useful}
            onChange={setUseful}
            options={[
              { value: 'none', label: '无意见' },
              { value: 'yes', label: '意见有效' },
              { value: 'no', label: '意见无效' },
            ]}
          />
          <Button onClick={/* 保存人工标注。 */ () => save.mutate()} loading={save.isPending}>
            保存标注
          </Button>
          <Failure error={save.error} />
        </>
      )}
    </article>
  );
}
