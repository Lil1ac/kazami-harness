import { useEffect, useId, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Drawer } from 'antd';
import {
  PlusOutlined,
  MessageOutlined,
  SettingOutlined,
  FolderOutlined,
  FolderOpenOutlined,
  FolderViewOutlined,
  InboxOutlined,
  MenuFoldOutlined,
  MenuUnfoldOutlined,
  RightOutlined,
  MenuOutlined,
  ThunderboltOutlined,
  BarsOutlined,
  CloudServerOutlined,
  BarChartOutlined,
  AuditOutlined,
  RobotOutlined,
  FileDoneOutlined,
} from '@ant-design/icons';
import { useWorkerNode } from '../hooks/useWorkerNode';
import { ThemeToggle } from '../theme';
import './WorkspaceNavigation.css';
import { Link, NavLink, useLocation, useMatch } from 'react-router';
import {
  errorMessage,
  getConversation,
  getConversations,
  getJobs,
  getOptions,
  getRun,
} from '../api';
import { isPendingJob } from '../queue';
import type { LocalProjectOption } from '../types';
import { ConversationActions } from './ConversationActions';

/** 项目下按会话展示最新五条，展开才查询；更多会话由项目页完整分页。 */
function ProjectGroup({
  project,
  selected,
  activeSession,
  onNavigate,
}: {
  project: LocalProjectOption; // 当前真实登记目录。
  selected: boolean; // 当前项目路由或当前会话所属项目。
  activeSession?: string; // 当前打开会话的稳定编号。
  onNavigate: () => void; // 手机导航后关闭抽屉，不改变草稿。
}) {
  const [expanded, setExpanded] = useState(selected); // 当前会话所属组默认展开。
  const listId = useId(); // 桌面和抽屉可能同时挂载同一项目，分别绑定各自的会话列表。
  useEffect(
    /* 切换到该项目或重载该会话时自动展开所属组。 */ () => {
      if (selected) setExpanded(true);
    },
    [selected],
  );
  const viewer = useWorkerNode()?.role === 'viewer';
  const query = useQuery({
    queryKey: ['conversations', { projectId: project.id, limit: 5 }],
    queryFn: /* 项目身份筛选发生在后端。 */ ({ signal }) =>
      getConversations({ projectId: project.id, limit: 5 }, signal),
    enabled: expanded,
    refetchInterval: expanded ? 5000 : false,
  });
  return (
    <section className="sidebar-project-group">
      <div className={'sidebar-project-heading' + (selected ? ' is-selected' : '')}>
        <button
          type="button"
          className="project-expand"
          aria-label={(expanded ? '收起' : '展开') + project.label + '的会话'}
          aria-expanded={expanded}
          aria-controls={expanded ? listId : undefined}
          onClick={/* 展开只读取会话，不自动选择或发送。 */ () => setExpanded(!expanded)}
        >
          <RightOutlined aria-hidden />
        </button>
        <NavLink
          aria-label={'打开项目：' + project.label}
          to={'/projects/' + encodeURIComponent(project.id)}
          onClick={onNavigate}
          title={project.path}
        >
          {expanded ? <FolderOpenOutlined aria-hidden /> : <FolderOutlined aria-hidden />}
          <span>{project.label}</span>
        </NavLink>
        {!viewer && <Link
          to={'/runs?project=' + encodeURIComponent(project.id) + '&new=1'}
          className="project-new"
          aria-label={'在' + project.label + '中新建对话'}
          onClick={onNavigate}
        >
          <PlusOutlined />
        </Link>}
      </div>
      {expanded && (
        <div id={listId} className="sidebar-project-conversations">
          {query.error && (
            <p className="sidebar-query-error" role="status">
              {errorMessage(query.error)}
            </p>
          )}
          {query.isPending ? (
            <p>读取会话…</p>
          ) : !query.data?.items.length ? (
            <p>还没有会话</p>
          ) : (
            <ul>
              {query.data.items.map(
                /* 一个会话一行，追加轮次只更新其状态和入口。 */ (item) => (
                  <li key={item.session_id}>
                    <Link
                      to={'/runs/' + item.entry_run_id}
                      className={item.session_id === activeSession ? 'is-current' : ''}
                      aria-current={item.session_id === activeSession ? 'page' : undefined}
                      aria-label={'继续对话：' + item.title}
                      title={item.error || item.title}
                      onClick={onNavigate}
                    >
                      <span>{item.title}</span>
                      {item.latest?.active && <i className="sidebar-running" title="正在执行" />}
                    </Link>
                    <ConversationActions value={item.management} />
                  </li>
                ),
              )}
            </ul>
          )}
          {(query.data?.total || 0) > 5 && (
            <Link
              className="sidebar-project-more"
              to={'/projects/' + encodeURIComponent(project.id)}
              onClick={onNavigate}
            >
              查看全部 {query.data?.total} 个会话
            </Link>
          )}
        </div>
      )}
    </section>
  );
}

/** 桌面与手机共用相同的项目/会话树；只读查询复用详情页已有缓存。 */
function NavigationContent({ onNavigate, onBrowse }: {
  onNavigate: () => void; // 导航成功后只收起手机菜单。
  onBrowse?: () => void; // 桌面侧栏缩窄后可直接打开项目树，移动抽屉不重复渲染。
}) {
  const location = useLocation();
  const projectRoute = useMatch('/projects/:projectId');
  const runRoute = useMatch('/runs/:runId');
  const options = useQuery({
    queryKey: ['options'],
    queryFn: /* 共享目录快照。 */ ({ signal }) => getOptions(signal),
    staleTime: 15000,
  });
  const run = useQuery({
    queryKey: ['run', runRoute?.params.runId || ''],
    queryFn: /* 当前轮只用于定位所属稳定会话。 */ ({ signal }) =>
      getRun(runRoute!.params.runId!, signal),
    enabled: !!runRoute,
    retry: false,
  });
  const sessionId = run.data?.session_id || run.data?.run_id;
  const conversation = useQuery({
    queryKey: ['conversation', sessionId],
    queryFn: /* 从当前会话读取原项目身份，不按工作树路径猜测。 */ ({ signal }) =>
      getConversation(sessionId!, signal),
    enabled: !!runRoute && !!sessionId,
    retry: false,
  });
  const params = new URLSearchParams(location.search);
  const history = location.pathname === '/runs' && params.get('view') === 'history';
  const ungrouped = history && params.get('group') === 'ungrouped';
  const activeProject =
    projectRoute?.params.projectId ||
    (runRoute
      ? conversation.data?.management.assigned_project?.available
        ? conversation.data.management.assigned_project.id
        : undefined
      : undefined);
  return (
    <div className="workspace-nav-content">
      <nav className="workspace-nav-links" aria-label="主导航">
        <NavLink title="全局助手" to="/assistant" onClick={onNavigate}>
          <RobotOutlined aria-hidden /><span>全局助手</span>
        </NavLink>
        <Link title="我的工单" to="/issues" onClick={onNavigate}
          aria-current={location.pathname.startsWith('/issues') && new URLSearchParams(location.search).get('stage') !== '待我审阅' ? 'page' : undefined}>
          <AuditOutlined aria-hidden /><span>我的工单</span>
        </Link>
        <Link title="待我审阅" to="/issues?stage=待我审阅" onClick={onNavigate}
          aria-current={location.pathname.startsWith('/issues') && new URLSearchParams(location.search).get('stage') === '待我审阅' ? 'page' : undefined}>
          <FileDoneOutlined aria-hidden /><span>待我审阅</span>
        </Link>
        <NavLink title="项目管理" to="/projects" onClick={onNavigate}>
          <FolderOutlined aria-hidden /><span>项目管理</span>
        </NavLink>
        {options.data?.node?.role !== 'viewer' && <Link
          to="/runs?new=1"
          aria-label="新建对话"
          title="新建对话"
          onClick={onNavigate}
          className="nav-conversation"
          aria-current={location.pathname === '/runs' && !history ? 'page' : undefined}
        >
          <PlusOutlined />
          <span>新建对话</span>
        </Link>}
        <Link
          to="/runs?view=history"
          aria-label="全部会话" title="全部会话"
          onClick={onNavigate}
          aria-current={history && !ungrouped ? 'page' : undefined}
        >
          <MessageOutlined />
          <span>全部会话</span>
        </Link>
      </nav>
      {onBrowse && (
        <button type="button" className="sidebar-browse" onClick={onBrowse}
          title="浏览项目" aria-label="浏览项目"><FolderViewOutlined aria-hidden /></button>
      )}
      <div className="sidebar-projects">
        <div className="sidebar-projects-title">项目</div>
        <Link
          className="sidebar-ungrouped"
          aria-current={ungrouped ? 'page' : undefined}
          to="/runs?view=history&group=ungrouped"
          onClick={onNavigate}
        >
          <InboxOutlined aria-hidden />未分组
        </Link>
        {options.error && <p className="sidebar-query-error">无法刷新项目列表</p>}
        {options.data ? (
          options.data.recent_projects.length ? (
            options.data.recent_projects.map(
              /* 项目包含自己的会话集合。 */ (project) => (
                <ProjectGroup
                  key={project.id}
                  project={project}
                  selected={activeProject === project.id}
                  activeSession={runRoute ? sessionId : undefined}
                  onNavigate={onNavigate}
                />
              ),
            )
          ) : (
            <p className="sidebar-empty">在项目管理中绑定文件夹。</p>
          )
        ) : (
          <p className="sidebar-empty">读取项目…</p>
        )}
      </div>
      <nav className="workspace-nav-links sidebar-settings" aria-label="运行与设置">
        <QueueLink onNavigate={onNavigate} />
        {options.data?.node && <NavLink title={'执行节点 ' + options.data.node.id} to="/settings#node" onClick={onNavigate}>
          <CloudServerOutlined aria-hidden />
          <span>{options.data.node.id} · {options.error ? '连接中断' : options.data.node.role === 'viewer' ? '只读' : '托管'}</span>
        </NavLink>}
        {!options.data?.node && <NavLink title="实验与评测" to="/evaluations" onClick={onNavigate}>
          <BarChartOutlined aria-hidden />
          <span>实验与评测</span>
        </NavLink>}
        {options.data?.node?.role !== 'viewer' && <NavLink title="自动化" to="/automations" onClick={onNavigate}>
          <ThunderboltOutlined aria-hidden />
          <span>自动化</span>
        </NavLink>}
        {!options.data?.node && <NavLink title="系统设置" to="/settings" onClick={onNavigate}>
          <SettingOutlined aria-hidden />
          <span>系统设置</span>
        </NavLink>}
        <ThemeToggle />
      </nav>
    </div>
  );
}

/** 返回侧栏队列入口；onNavigate 在手机导航时关闭菜单，数量只统计尚需跟进的作业。 */
function QueueLink({ onNavigate }: { onNavigate: () => void }) {
  const queue = useQuery({
    queryKey: ['jobs'],
    queryFn: getJobs,
    staleTime: 10000,
    refetchInterval: 30000, // 工作事件触发及时刷新，低频轮询兜底断线。
  });
  const count =
    queue.data?.items.filter(
      /* 已完成、失败或取消的作业不占用侧栏计数。 */ (job) => isPendingJob(job.status),
    ).length || 0;
  const paused = queue.data?.paused;
  const label = '运行队列' + (paused ? '，已暂停' : '') + (count ? `，${count} 项未结束` : ''); // 收起侧栏后悬停仍能获取暂停和数量。
  return (
    <NavLink
      to="/jobs"
      title={label}
      aria-label={label}
      onClick={onNavigate}
    >
      <BarsOutlined />
      <span>运行队列</span>
      {(paused || count > 0) && (
        <span
          className="sidebar-queue-indicator"
          data-paused={paused || undefined}
          aria-hidden="true"
        >
          {paused ? '暂停' : ''}
          {paused && count > 0 ? ' · ' : ''}
          {count || ''}
        </span>
      )}
    </NavLink>
  );
}

/** 返回本机上次的侧栏偏好。禁用存储或首次访问时默认展开，保留项目上下文。 */
function readCompactNavigation(): boolean {
  try {
    return localStorage.getItem('harness.compactNavigation') === '1';
  } catch {
    return false;
  }
}

/** 固定桌面侧栏与小屏抽屉；切换页面只关闭导航，不卸载运行或删除输入。 */
export function WorkspaceNavigation() {
  const viewer = useWorkerNode()?.role === 'viewer';
  const [open, setOpen] = useState(false); // 手机或收起侧栏时的导航抽屉。
  const [compact, setCompact] = useState(readCompactNavigation); // 仅桌面使用，保留会话及项目展开状态。

  /** 切换桌面侧栏宽度，保存本地偏好。存储不可用时本窗口仍可切换。 */
  function toggleNavigation(): void {
    setCompact(!compact);
    try {
      localStorage.setItem('harness.compactNavigation', compact ? '0' : '1');
    } catch {
      // 浏览器阻止持久化时只保留内存状态。
    }
  }
  const location = useLocation();
  useEffect(
    /* 成功导航后收起抽屉，保留路由组件自己的草稿。 */ () => setOpen(false),
    [location.pathname, location.search],
  );
  /** 关闭导航层，返回void；不取消任务或清除草稿。 */
  function close(): void {
    setOpen(false);
  }
  return (
    <>
      <aside className="app-sidebar" data-compact={compact} aria-label="项目与会话导航">
        <div className="brand-row">
          <Link to="/issues" className="brand" aria-label="Agent Harness 首页">
            <svg className="brand-symbol" aria-hidden="true" viewBox="0 0 36 36">
              <rect width="36" height="36" rx="11" fill="currentColor" />
              <path d="M8 8h5v8h10V8h5v20h-5v-8H13v8H8z" fill="var(--on-primary)" />
              <path d="M15 16h6l-2 4h-6z" fill="currentColor" opacity=".34" />
            </svg>
            <span>Agent <strong>Harness</strong></span>
          </Link>
          <button type="button" className="sidebar-toggle" aria-expanded={!compact}
            aria-label={compact ? '展开侧栏' : '收起侧栏'} title={compact ? '展开侧栏' : '收起侧栏'}
            aria-controls="desktop-navigation" onClick={toggleNavigation}>
            {compact ? <MenuUnfoldOutlined aria-hidden /> : <MenuFoldOutlined aria-hidden />}
          </button>
        </div>
        <div className="desktop-navigation" id="desktop-navigation">
          <NavigationContent onNavigate={close} onBrowse={/* 只查看项目，不离开当前页面。 */ () => setOpen(true)} />
        </div>
        <div className="sidebar-mobile-controls">
          {!viewer && <Link to="/runs?new=1" aria-label="新建对话">
            <PlusOutlined />
          </Link>}
          <button
            type="button"
            aria-label="打开项目与会话导航"
            onClick={/* 用户明确打开项目树。 */ () => setOpen(true)}
          >
            <MenuOutlined />
          </button>
        </div>
      </aside>
      <Drawer
        title="项目与会话"
        placement="left"
        size={300}
        open={open}
        onClose={close}
        className="navigation-drawer"
        destroyOnHidden
      >
        <NavigationContent onNavigate={close} />
      </Drawer>
    </>
  );
}
