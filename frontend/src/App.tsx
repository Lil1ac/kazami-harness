import { useQuery } from '@tanstack/react-query';
import { Alert, Button, Skeleton } from 'antd';
import { getOptions, errorMessage } from './api';
import { Navigate, Route, Routes, useMatch } from 'react-router';
import { RunsPage } from './pages/RunsPage';
import { RunDetailPage } from './pages/RunDetailPage';
import { ProjectPage } from './pages/ProjectPage';
import { SettingsPage } from './pages/SettingsPage';
import { WorkspaceNavigation } from './components/WorkspaceNavigation';
import { DesktopIntegration } from './components/DesktopIntegration';
import { JobsPage } from './pages/JobsPage';
import { NodeHistory } from './pages/LabReport';
import { EvaluationsPage } from './pages/EvaluationsPage';
import { ProjectDirectory } from './pages/ProjectDirectory';
import { AssistantPage } from './pages/AssistantPage';
import { IssuesPage } from './pages/IssuesPage';
import { AutomationsPage } from './pages/AutomationsPage';
import { useWorkEvents } from './hooks/useWorkEvents';

/** 项目、会话和新建共享工作台；旧运行深链接保留，导航不会自动执行任务。 */
export function App() {
  useWorkEvents(); // 根工作台持续观察人工管理事件，多窗口同步标题和生命周期。
  const options = useQuery({
    queryKey: ['options'],
    queryFn: /* 首次打开先确认节点与角色，避免只读连接短暂看到本机的操作入口。 */ ({ signal }) => getOptions(signal),
    staleTime: 15000,
  });
  const node = options.data?.node; // 仅选项已返回后，缺省节点才表示本机工作台。
  const viewer = node?.role === 'viewer';
  const sessionRoute = useMatch('/runs/:runId'); // 会话消息区保持独立视口。
  return (
    <div className={'app-shell' + (sessionRoute ? ' app-session' : '')}>
      <DesktopIntegration />
      {options.data && <WorkspaceNavigation />}
      <main className="app-main">
        <div className="page-content">
          {options.data ? <Routes>
            <Route path="/evaluations/:evaluationId?" element={node ? <NodeHistory /> : <EvaluationsPage />} />
            <Route path="/assistant" element={<AssistantPage />} />
            <Route path="/projects" element={<ProjectDirectory />} />
            <Route path="/issues/:issueId?" element={<IssuesPage />} />
            <Route path="/issues/:issueId/review" element={<IssuesPage review />} />
            {!viewer && <Route path="/automations" element={<AutomationsPage />} />}
            <Route path="/jobs" element={<JobsPage />} />
            <Route path="/jobs/:jobId" element={<JobsPage />} />
            <Route path="/runs" element={<RunsPage />} />
            <Route path="/runs/:runId" element={<RunDetailPage />} />
            <Route path="/projects/:projectId" element={<ProjectPage />} />
            <Route path="/settings" element={<SettingsPage />} />
            <Route path="*" element={<Navigate to="/issues" replace />} />
          </Routes> : options.error ? (
            <Alert type="error" showIcon title="无法确认工作台连接" description={errorMessage(options.error)}
              action={<Button loading={options.isFetching}
                onClick={/* 仅重读选项，不重放之前的任务。 */ () => void options.refetch()}>重新连接</Button>} />
          ) : <div role="status" aria-label="正在连接工作台"><Skeleton active /></div>}
        </div>
      </main>
    </div>
  );
}
