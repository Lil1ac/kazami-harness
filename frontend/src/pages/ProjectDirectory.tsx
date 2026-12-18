import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Alert, Button, Empty, Input, Skeleton } from 'antd';
import { FolderOpenOutlined, SearchOutlined } from '@ant-design/icons';
import { Link, useNavigate } from 'react-router';
import { errorMessage, getOptions } from '../api';
import { ProjectSelector } from '../components/ProjectSelector';
import { useForge } from './forge';
import './Assistant.css';

/** 按项目集中进入仓库设置、会话和工单，登记和打开操作沿用宿主核对过的原生选择器。 */
export function ProjectDirectory() {
  const options = useQuery({ queryKey: ['options'], queryFn: /* 不触发目录选择。 */ ({ signal }) => getOptions(signal) });
  const forge = useForge();
  const [busy, setBusy] = useState(false); // 原生目录选择或切换尚未响应。
  const [filter, setFilter] = useState(''); // 只过滤页面，不把目录发给外部服务。
  const navigate = useNavigate();
  const all = options.data?.recent_projects ?? [];
  const visible = all.filter(/* 项目名、项目号和本地路径都可定位。 */ entry =>
    (entry.label + ' ' + entry.id + ' ' + entry.path).toLocaleLowerCase().includes(filter.trim().toLocaleLowerCase()));
  return <section className="ib desk">
    <header className="desk-heading">
      <h1><FolderOpenOutlined className="page-emblem" aria-hidden />项目管理</h1>
      {options.data?.node?.role !== 'viewer' && <Link to="/automations">接单规则</Link>}
      <Link to="/jobs">运行队列</Link>
    </header>
    <div className="desk-main">
      {options.error && <Alert type="error" title={errorMessage(options.error)} />}
      {options.isPending && <Skeleton active />}
      {options.data && <>
        {!options.data.node && <ProjectSelector projects={all} pickerAvailable={options.data.folder_picker_available}
          onBusyChange={setBusy} onChange={/* 宿主核验目录后打开项目。 */ entry =>
            navigate('/projects/' + encodeURIComponent(entry.id))} />}
        {all.length > 0 && <Input aria-label="筛选项目" placeholder="搜索项目名或目录" prefix={<SearchOutlined />}
          allowClear value={filter} onChange={/* 即时筛选。 */ e => setFilter(e.target.value)} />}
        <div className="desk-list">
          {visible.map(/* 设置链接始终绑定本行的项目编号。 */ project => {
            const id = encodeURIComponent(project.id);
            const git = project.kind === 'project';
            const repo = forge.data?.bindings.find(/* 仅展示启用中的连接。 */ b => b.project === project.id && b.enabled);
            const space = forge.data?.tapd.find(/* TAPD 授权独立。 */ b => b.project === project.id);
            return <article key={project.id} className="desk-item">
              <FolderOpenOutlined aria-hidden />
              <div><Link to={'/projects/' + id}>{project.label}</Link>
                <small>{git ? 'Git' : '普通目录'}{repo && ' · ' + repo.repo}{space && ' · TAPD ' + space.name} · {project.path}</small>
              </div>
              <div className="desk-next">
                {git && <Link to={'/issues?project=' + id}>工单</Link>}
                {options.data?.node?.role !== 'viewer' && <Button type="link" disabled={busy} onClick={/* 在现有项目页打开设置。 */ () =>
                  navigate('/projects/' + id + '?settings=1')}>{options.data?.node ? '来源绑定' : '设置'}</Button>}
              </div>
            </article>;
          })}
          {!visible.length && <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={all.length ? '没有匹配的项目' : '暂无已登记项目'} />}
        </div>
      </>}
    </div>
  </section>;
}
