import { useQuery } from '@tanstack/react-query';
import { Alert, Button, Drawer, Skeleton } from 'antd';
import {
  AuditOutlined, BranchesOutlined, DatabaseOutlined, FolderOutlined, PlusOutlined,
  QuestionCircleOutlined, ReadOutlined, SettingOutlined, ToolOutlined,
} from '@ant-design/icons';
import { Link, useParams, useSearchParams } from 'react-router';
import { errorMessage, getOptions } from '../api';
import { hasService } from '../composition';
import { ConversationHistory } from '../components/ConversationHistory';
import { ProjectSettingsPanel } from '../components/ProjectSettingsPanel';
import { MemoryPanel } from '../components/MemoryPanel';
import { RepositorySettings } from './ForgeSettings';
import './ConversationWorkspace.css';

/** 一个项目的会话入口；新建与继续使用不同路由，读取本页不会发起任务。 */
export function ProjectPage() {
  const { projectId = '' } = useParams();
  const [params, setParams] = useSearchParams(); // 项目设置可从任务输入区直接打开，关闭后保留列表筛选。
  /** 根据 open 显示或关闭设置抽屉；仅更新 URL，不改变项目或执行状态，返回 void。 */
  function showSettings(open: boolean): void {
    const next = new URLSearchParams(params);
    if (open) next.set('settings', '1');
    else next.delete('settings');
    setParams(next, { replace: true });
  }
  /** 显式打开项目记忆抽屉；open=false 只关闭，不保存或发起运行，返回 void。 */
  function showMemory(open: boolean): void {
    const next = new URLSearchParams(params);
    if (open) next.set('memory', '1');
    else {
      next.delete('memory');
      next.delete('consolidation');
    }
    setParams(next, { replace: true });
  }
  const options = useQuery({
    queryKey: ['options'],
    queryFn: /* 读取当前真实登记。 */ ({ signal }) => getOptions(signal),
    staleTime: 15000,
  });
  const node = options.data?.node; // 托管节点只允许操作者绑定已登记项目的来源。
  const viewer = node?.role === 'viewer';
  const memoryEnabled = !options.data?.node && hasService(options.data?.composition, 'memory.factory');
  const project = options.data
    ? options.data.recent_projects.find(
        /* 身份由宿主目录登记确定。 */ (item) => item.id === projectId,
      )
    : undefined;
  if (options.isPending) return <Skeleton active />;
  if (!project)
    return (
      <div className="project-workspace">
        <Link to="/runs?view=history">查看全部会话</Link>
        <Alert
          type="error"
          title="无法打开项目"
          description={
            options.error
              ? errorMessage(options.error)
              : '项目登记已移除；已有会话仍可从全部会话打开。'
          }
        />
      </div>
    );
  return (
    <div className="project-workspace">
      <header className="project-workspace-header">
        <div>
          <h1><FolderOutlined className="page-emblem" aria-hidden /><span>{project.label}</span></h1>
          <p className="project-workspace-path">
            <span>{project.path}</span>
            {project.branch && <span><BranchesOutlined aria-hidden /> {project.branch}</span>}
          </p>
        </div>
        <div className="workspace-actions">
          {memoryEnabled && <Button icon={<DatabaseOutlined aria-hidden />} onClick={/* 读取记忆不启动模型。 */ () => showMemory(true)}>项目记忆</Button>}
          {!viewer && <Button
            icon={<SettingOutlined />}
            onClick={/* 明确打开当前项目设置。 */ () => showSettings(true)}
          >
            {node ? '来源绑定' : '项目设置'}
          </Button>}
          {viewer ? null : project.available === false ? (
            <Button type="primary" icon={<PlusOutlined />} disabled>
              新建对话
            </Button>
          ) : (
            <Link
              to={'/runs?project=' + encodeURIComponent(project.id) + '&new=1'}
              className="new-conversation-link"
              aria-label="新建对话"
            >
              <PlusOutlined /> 新建对话
            </Link>
          )}
        </div>
      </header>
      {project.kind === 'project' && (
        <nav className="project-shortcuts" aria-label="项目工具">
          {!viewer && <Link to={'/issues?research=1&project=' + encodeURIComponent(project.id)}><QuestionCircleOutlined aria-hidden />代码问答</Link>}
          {!viewer && <Link to={'/issues?new=1&project=' + encodeURIComponent(project.id)}><ToolOutlined aria-hidden />修复任务</Link>}
          <Link to={'/issues?stage=待我审阅&project=' + encodeURIComponent(project.id)}><AuditOutlined aria-hidden />成果审阅</Link>
          {!options.data?.node && <Link to={'/evaluations?lab=cases&project=' + encodeURIComponent(project.id)}><ReadOutlined aria-hidden />评测题库</Link>}
        </nav>
      )}
      {project.available === false && (
        <Alert
          type="warning"
          title="当前项目无法新建任务"
          description={project.error || '目录不可访问；已有会话仍可查看。'}
        />
      )}
      <ConversationHistory key={projectId} projectId={projectId} />
      <Drawer className="project-workspace-drawer" title="项目记忆" open={memoryEnabled && params.get('memory') === '1'} onClose={/* 关闭不更改知识。 */ () => showMemory(false)} destroyOnHidden styles={{ wrapper: { width: 'min(100vw, 720px)' } }}>
        {memoryEnabled && params.get('memory') === '1' && <MemoryPanel projectId={projectId} consolidationId={params.get('consolidation') || undefined} />}
      </Drawer>
      <Drawer
        className="project-workspace-drawer"
        title={node ? '来源绑定' : '项目设置'}
        open={!viewer && params.get('settings') === '1'}
        onClose={/* 关闭设置不发起任务或保存草稿。 */ () => showSettings(false)}
        destroyOnHidden
        styles={{ wrapper: { width: 'min(100vw, 480px)' } }}
      >
        {node ? (
          !viewer && <RepositorySettings key={project.id} project={project.id} />
        ) : (
          <ProjectSettingsPanel key={project.id} project={project} hooksEnabled={hasService(options.data?.composition, 'hooks.factory')} />
        )}
      </Drawer>
    </div>
  );
}
