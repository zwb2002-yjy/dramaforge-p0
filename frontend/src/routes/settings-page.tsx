import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useParams } from "@tanstack/react-router";
import { UserRound } from "lucide-react";
import { FormEvent, useState } from "react";

import { Button, Disclosure, Input, MetadataList, PageHeader, Alert } from "../components/ui";
import { ModelProfileSettings } from "../components/provider/ModelProfileSettings";
import { ProjectModelSourceSummary } from "../components/provider/ProjectModelSourceSummary";
import { ModelConnectionSettings } from "../components/provider/ModelConnectionSettings";
import { useSettingsWorkspace } from "../hooks/useSettingsWorkspace";
import { AdvancedRecoveryPanel } from "../features/maintenance/AdvancedRecoveryPanel";
import { ApiError, fetchHealth } from "../lib/api";
import { setSelectedWorkspaceId as persistSelectedWorkspaceId } from "../lib/navigationPreferences";
import {
  createWorkspace,
  deleteWorkspace,
  fetchCurrentUser,
  logoutUser,
  renameWorkspace,
  type WorkspaceRead,
} from "../features/access/api";
import { fetchProject } from "../features/project/api";
import { queryKeys } from "../lib/queryKeys";
import "./settings-page.css";

function SettingsHeader({ title }: { title: string }) {
  return <PageHeader title={title} />;
}

const ENVIRONMENT_LABELS: Record<string, string> = {
  development: "开发环境",
  test: "测试环境",
  staging: "预发布环境",
  production: "生产环境",
};

function environmentLabel(env: string | undefined): string {
  if (!env) return "—";
  return ENVIRONMENT_LABELS[env] ?? env;
}

export function AccountSettingsPage() {
  const queryClient = useQueryClient();
  const [logoutError, setLogoutError] = useState<string | null>(null);
  const currentUser = useQuery({
    queryKey: queryKeys.auth.currentUser(),
    queryFn: fetchCurrentUser,
    retry: false,
  });
  const logout = useMutation({
    mutationFn: logoutUser,
    onSuccess: async () => {
      setLogoutError(null);
      queryClient.setQueryData(queryKeys.auth.currentUser(), null);
      // Drop every cached fact that was scoped to the previous session, then
      // let the routes re-read bootstrap/current-user from the server.
      persistSelectedWorkspaceId(null);
      queryClient.removeQueries({ queryKey: queryKeys.workspace.list() });
      queryClient.removeQueries({ queryKey: queryKeys.workspace.projectsRoot() });
      await queryClient.invalidateQueries({ queryKey: queryKeys.auth.bootstrap() });
      await queryClient.invalidateQueries({ queryKey: queryKeys.auth.currentUser() });
    },
    onError: (cause: Error) => setLogoutError(cause.message),
  });
  const health = useQuery({ queryKey: queryKeys.health(), queryFn: fetchHealth, retry: 1 });
  const serviceReady = health.data?.status === "ok" && (!health.data.db || health.data.db === "up");

  return (
    <main className="df-page df-settings-page" data-testid="account-settings-page">
      <SettingsHeader title="账号" />
      <div className="df-account-settings">
        <section className="df-settings-card df-account-card" aria-label="当前账号">
          {currentUser.isLoading ? (
            <p className="muted">正在读取账号…</p>
          ) : currentUser.isError &&
            !(currentUser.error instanceof ApiError && currentUser.error.status === 401) ? (
            <div role="alert">
              <p>无法读取账号：{currentUser.error.message}</p>
              <Button
                type="button"
                onClick={() => void currentUser.refetch()}
                disabled={currentUser.isFetching}
              >
                重试
              </Button>
            </div>
          ) : !currentUser.isError && currentUser.data ? (
            <>
              <div className="df-account-identity">
                <span className="df-account-mark" aria-hidden="true">
                  <UserRound size={24} />
                </span>
                <div>
                  <h2>{currentUser.data.display_name}</h2>
                  <p>{currentUser.data.email}</p>
                </div>
              </div>
              <Button
                type="button"
                tone="danger"
                data-testid="logout-button"
                onClick={() => logout.mutate()}
                disabled={logout.isPending}
              >
                {logout.isPending ? "正在退出…" : "退出登录"}
              </Button>
              {logoutError && (
                <p className="status-bad" role="alert">
                  退出失败：{logoutError}
                </p>
              )}
            </>
          ) : (
            <p>
              未登录。
              <Link to="/" search={{}}>
                前往登录
              </Link>
            </p>
          )}
        </section>
        <Disclosure title="实例与维护" testId="account-maintenance-disclosure">
          <section className="df-settings-card">
            <h2>实例状态</h2>
            {health.isLoading ? (
              <p className="muted" role="status">
                正在读取实例状态…
              </p>
            ) : (
              <>
                <p className={serviceReady ? "status-ok" : "status-bad"}>
                  {serviceReady ? "服务就绪" : "服务未就绪"}
                </p>
                {health.data && (
                  <MetadataList
                    items={[
                      { label: "环境", value: environmentLabel(health.data.env) },
                      { label: "版本", value: health.data.version },
                    ]}
                  />
                )}
              </>
            )}
          </section>
          <AdvancedRecoveryPanel />
        </Disclosure>
      </div>
    </main>
  );
}

export function WorkspaceSettingsPage({
  onWorkspaceChange,
}: {
  onWorkspaceChange?: (workspaceId: string | null) => void;
}) {
  const queryClient = useQueryClient();
  const { workspaces, projects, selectedWorkspaceId, selectWorkspace } =
    useSettingsWorkspace(onWorkspaceChange);
  const [workspaceName, setWorkspaceName] = useState("");
  const [error, setError] = useState<string | null>(null);

  const invalidate = async () => {
    await queryClient.invalidateQueries({ queryKey: queryKeys.workspace.list() });
    await queryClient.invalidateQueries({ queryKey: queryKeys.workspace.projectsRoot() });
  };

  const createMutation = useMutation({
    mutationFn: () => createWorkspace(workspaceName.trim()),
    onSuccess: async (workspace) => {
      setWorkspaceName("");
      selectWorkspace(workspace.id);
      await invalidate();
    },
    onError: (cause: Error) => setError(cause.message),
  });
  const renameMutation = useMutation({
    mutationFn: async (workspace: WorkspaceRead) => {
      const name = window.prompt("空间名", workspace.name)?.trim();
      if (!name || name === workspace.name) return;
      await renameWorkspace(workspace.id, name);
    },
    onSuccess: invalidate,
    onError: (cause: Error) => setError(cause.message),
  });
  const deleteMutation = useMutation({
    mutationFn: async (workspace: WorkspaceRead) => {
      if (!window.confirm(`删除空间「${workspace.name}」？`)) return;
      await deleteWorkspace(workspace.id);
    },
    onSuccess: invalidate,
    onError: (cause: Error) => setError(cause.message),
  });

  function submit(event: FormEvent) {
    event.preventDefault();
    if (workspaceName.trim()) createMutation.mutate();
  }

  return (
    <section data-testid="workspace-settings-page" aria-label="工作空间管理">
      <section className="df-settings-card">
        <form className="inline-form" onSubmit={submit}>
          <Input
            aria-label="新空间名"
            autoFocus
            value={workspaceName}
            onChange={(event) => setWorkspaceName(event.target.value)}
            placeholder="新空间名"
          />
          <Button
            type="submit"
            disabled={!workspaceName.trim() || createMutation.isPending}
            title={workspaceName.trim() ? undefined : "请先填写新空间名"}
          >
            创建空间
          </Button>
        </form>
        <div className="workspace-list" role="list" aria-label="我的空间">
          {(workspaces.data ?? []).map((workspace) => {
            const hasProjects = Boolean(
              projects.data?.some((project) => project.workspace_id === workspace.id),
            );
            const isSelected = workspace.id === selectedWorkspaceId;
            // Only the active, empty workspace can be deleted; the disabled
            // action states the reason instead of failing silently.
            const deleteDisabledReason =
              projects.isPending || projects.isError
                ? "请先读取该空间的项目。"
                : hasProjects
                  ? "该空间仍有项目，请先移动或删除其中的项目。"
                  : isSelected
                    ? ""
                    : "请先切换到该空间，再删除它。";
            return (
              <div
                className={isSelected ? "workspace-row selected" : "workspace-row"}
                key={workspace.id}
                role="listitem"
              >
                <Button
                  className="workspace-select"
                  type="button"
                  onClick={() => selectWorkspace(workspace.id)}
                >
                  {workspace.name}
                </Button>
                <div className="workspace-actions">
                  <Button
                    tone="ghost"
                    type="button"
                    onClick={() => renameMutation.mutate(workspace)}
                  >
                    重命名
                  </Button>
                  <Button
                    tone="danger"
                    type="button"
                    onClick={() => deleteMutation.mutate(workspace)}
                    disabled={Boolean(deleteDisabledReason)}
                    title={deleteDisabledReason || undefined}
                  >
                    删除
                  </Button>
                </div>
              </div>
            );
          })}
          {!workspaces.isLoading && !workspaces.data?.length && (
            <p className="muted">还没有工作空间，请先创建一个。</p>
          )}
        </div>
      </section>
      {error && <Alert role="note" type="error" showIcon description={<>{error}</>} />}
    </section>
  );
}

export function ModelConnectionSettingsPage() {
  return (
    <main className="df-page df-settings-page" data-testid="model-settings-page">
      <SettingsHeader title="模型设置" />
      <ModelConnectionSettings />
    </main>
  );
}

export function ProjectSettingsPage() {
  const params = useParams({ strict: false }) as { projectId?: string };
  const projectId = params.projectId ?? "";
  const project = useQuery({
    queryKey: queryKeys.project.detail(projectId),
    queryFn: () => fetchProject(projectId),
    enabled: Boolean(projectId),
    retry: false,
  });

  return (
    <main className="df-page df-settings-page" data-testid="project-settings-page">
      <SettingsHeader title={project.data?.name ? `${project.data.name} · 项目模型` : "项目模型"} />
      {project.isLoading ? (
        <p className="muted" role="status">
          正在读取项目设置…
        </p>
      ) : project.isError || !project.data ? (
        <Alert
          role="note"
          type="error"
          showIcon
          description={<>无法读取当前项目，请返回我的项目重新选择。</>}
        />
      ) : (
        <>
          <section className="df-settings-section">
            <ModelProfileSettings projectId={projectId} />
          </section>
          <Disclosure title="模型来源详情" testId="project-model-source-disclosure">
            <ProjectModelSourceSummary projectId={projectId} projectName={project.data.name} />
          </Disclosure>
        </>
      )}
    </main>
  );
}
