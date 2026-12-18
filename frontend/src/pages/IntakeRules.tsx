import { useState } from 'react';
import { Alert, Button, Input, InputNumber, Select } from 'antd';
import { Link } from 'react-router';
import { errorMessage } from '../api';
import { DeliveryEditor } from '../components/IssueEditor';
import { type ForgeOptions, type IntakePolicy, type TapdRule, useForge, useForgeAction } from './forge';

/** 仅发现是默认值，首次加载不会授予任何模型调用或文件写入权限。 */
export const initialIntake: IntakePolicy = {
  mode: 'manual', batch: 3, turns: 20, tools: 40, seconds: 300, repairs: 2,
  delivery: { paths: [], tests: true }, checks: [],
};

/** 从 value 生成提交值，清除路径空行和停止首修后失效的自动验收选项。 */
export function cleanIntake(value: IntakePolicy): IntakePolicy {
  const paths = value.delivery.paths.map(/* 提交时保留结尾目录斜线。 */ p => p.trim()).filter(Boolean);
  return { ...value, delivery: { ...value.delivery, paths }, checks: value.mode === 'start' ? value.checks : [] };
}

/** 受控的自动处理授权，两个来源使用同一套上限和可核对的命令预览。 */
export function IntakeControls({ project, options, value, onChange }: {
  project: string; // 只允许选择此项目已经登记的检查。
  options: ForgeOptions; // 宿主当前权限与命令。
  value: IntakePolicy; // 尚未保存的本地授权。
  onChange: (value: IntakePolicy) => void; // 只修改草稿，不提交。
}) {
  const start = value.mode === 'start';
  const checks = options.available_checks?.[project] ?? {};
  const budgets = [
    ['batch', '每批工单', 1, 20], ['turns', '模型轮次', 1, 200], ['tools', '工具次数', 1, 500],
    ['seconds', '时限（秒）', 1, 7200],
  ] as const; // 仅分析时只需限制一次同步的工单量。
  return <div className="fg fg-scope">
    <label>新工单处理方式
      <Select aria-label="新工单处理方式" value={value.mode} options={[
        { value: 'manual', label: '仅收集，人工导入' },
        { value: 'analyze', label: '自动分析，明确后建单' },
        { value: 'start', label: '自动分析、建单并开始修复' },
      ]} onChange={/* 降级立即取消命令授权。 */ mode =>
        onChange({ ...value, mode, checks: mode === 'start' ? value.checks : [] })} />
    </label>
    {value.mode !== 'manual' && <>
      <Alert type="warning" showIcon title={start
        ? '匹配的标题和正文会发给模型。首修可在独立工作树改文件，项目回归遵循宿主权限。发布仍需确认。'
        : '匹配的标题和正文会发给模型。缺少关键信息时，工单留在待处理列表等你补充。'} />
      <div className="fg-row fg-budgets">
        {budgets.slice(0, start ? budgets.length : 1).map(/* 同一字段沿用宿主整数边界。 */ ([key, label, min, max]) =>
          <label key={key}>{label}<InputNumber aria-label={label} min={min} max={max} precision={0}
            value={value[key]} onChange={/* 清空时不把 null 发送给后端。 */ n =>
              n !== null && onChange({ ...value, [key]: n })} /></label>)}
      </div>
      <DeliveryEditor value={value.delivery} limit={value.repairs}
        onLimitChange={/* 分析后建单和立即首修共用同一个工单上限。 */ repairs => onChange({ ...value, repairs })}
        onChange={/* 允许编辑末尾空行。 */ delivery => onChange({ ...value, delivery })} />
      {start && <>
        <label>允许自动验收的检查
          <Select mode="multiple" aria-label="允许自动验收的检查" placeholder="留空时逐次确认"
            value={value.checks} options={Object.keys(checks).map(/* 仅展示登记名。 */ name => ({ value: name, label: name }))}
            onChange={/* 只传命令名，不接收自由输入。 */ values => onChange({ ...value, checks: values })} />
        </label>
        {value.checks.map(/* 登记命令改变后需重新保存并启用。 */ name =>
          <code key={name}>{name}　{checks[name]?.join(' ') ?? '已移除，请取消选择'}</code>)}
        {value.checks.length > 0 && <small>{options.automatic_checks ?
          '仅在本次匹配的检查全部被授权时执行基线和候选对照。预算取规则与宿主的较小值。' :
          '当前宿主需要人工确认或禁止执行检查，首修完成后将等待审阅。'}</small>}
      </>}
    </>}
  </div>;
}

/** 处理人和状态可独立于 GitHub 配置，同一项目仅激活一条 TAPD 规则。 */
export function TapdRules() {
  const [open, setOpen] = useState(false); // 折叠时停止拉取。
  const [project, setProject] = useState(''); // 可从同一空间选择不同项目。
  const { data, error } = useForge(open);
  const targets = data?.tapd ?? [];
  const selected = targets.find(/* 当前选择已解绑时退回首个有效绑定。 */ t => t.project === project) ?? targets[0];
  const saved = data?.tapd_rules?.find(/* 按项目而非空间查找。 */ r => r.project === selected?.project);
  return <details className="fg fg-section" onToggle={/* 展开才读取配置。 */ e => setOpen(e.currentTarget.open)}>
    <summary>TAPD 经办人同步</summary>
    {error && <Alert type="error" title={errorMessage(error)} />}
    {open && data && (selected ? <>
      <Select aria-label="TAPD 同步项目" value={selected.project} onChange={setProject}
        options={targets.map(/* 展示本地项目和空间。 */ b => ({ value: b.project, label: b.name + ' · ' + b.project }))} />
      <TapdEditor key={selected.version + (saved?.version ?? '')} project={selected.project} options={data} saved={saved} />
    </> : <p>先在<Link to="/projects">项目管理</Link>绑定 TAPD 空间。</p>)}
  </details>;
}

/** 每次换版重建草稿，保存与启用为独立操作，预览只读取匹配编号。 */
function TapdEditor({ project, options, saved }: {
  project: string; // 目标项目。
  options: ForgeOptions; // 宿主授予的可用能力。
  saved?: TapdRule; // 未保存时无法启用、预览或同步。
}) {
  const [owner, setOwner] = useState(saved?.owner ?? ''); // 单个经办人，宿主还会逐张精确核对。
  const [statuses, setStatuses] = useState(saved?.statuses.join(', ') ?? 'new'); // 空格或逗号分隔的平台状态。
  const [minutes, setMinutes] = useState(saved?.minutes ?? 0); // 零表示只接受用户手动同步。
  const [intake, update] = useState(saved?.intake ?? initialIntake); // 不在编辑时发送数据。
  const call = useForgeAction<{ matches?: string[]; status?: string }>();
  const path = 'projects/' + project + '/tapd-rules';
  const body = { owner: owner.trim(), statuses: statuses.split(/[\s,，]+/).filter(Boolean), minutes, intake: cleanIntake(intake) };
  const modified = !saved || body.owner !== saved.owner || minutes !== saved.minutes ||
    body.statuses.join(',') !== saved.statuses.join(',') || JSON.stringify(body.intake) !== JSON.stringify(saved.intake);
  /** 以保存版本提交 action，无版本时不提供该入口。 */
  function decide(action: string) {
    call.mutate({ path: path + '/' + action, body: { version: saved?.version } });
  }
  return <div className="fg">
    <div className="fg-row">
      <label>当前处理人<Input value={owner} aria-label="当前处理人" placeholder="完整姓名或账号" maxLength={100}
        onChange={/* 暂存原始输入。 */ e => setOwner(e.target.value)} /></label>
      <label>缺陷状态<Input value={statuses} aria-label="缺陷状态" placeholder="多个状态值用逗号分隔"
        onChange={/* 以空间中的状态值为准。 */ e => setStatuses(e.target.value)} /></label>
      <label>同步间隔（分钟，0 为手动）<InputNumber min={0} max={1440} precision={0} value={minutes}
        onChange={/* 空输入恢复为手动。 */ n => setMinutes(n ?? 0)} /></label>
    </div>
    <IntakeControls project={project} options={options} value={intake} onChange={update} />
    <div className="fg-row">
      <Button disabled={call.isPending || !body.owner || !body.statuses.length}
        onClick={/* 重存可重新核对变更的宿主设置。 */ () => call.mutate({ path, body })}>保存为暂停</Button>
      {saved && <>
        <Button disabled={modified || call.isPending} onClick={/* 只读筛选。 */ () => decide('preview')}>预览匹配</Button>
        <Button type="primary" disabled={call.isPending || (!saved.enabled && modified)}
          onClick={/* 暂停始终对生效版本操作。 */ () => decide(saved.enabled ? 'pause' : 'enable')}>
          {saved.enabled ? '暂停规则' : '启用规则'}</Button>
        {saved.enabled && <Button disabled={modified || call.isPending} onClick={/* 立即投递。 */ () => decide('sync')}>立即同步</Button>}
        <Button type="text" danger disabled={call.isPending} onClick={/* 停止规则并撤销待办。 */ () => decide('revoke')}>撤销授权</Button>
      </>}
    </div>
    {call.data?.matches && <p>匹配 {call.data.matches.length} 条　{call.data.matches.join('、')}</p>}
    {call.data?.status && <p>已提交同步，请在队列查看结果。</p>}
    {call.error && <Alert type="error" title={errorMessage(call.error)} />}
  </div>;
}
