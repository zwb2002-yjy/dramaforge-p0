import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, createRoute, useNavigate, redirect } from "@tanstack/react-router";
import { Plus, Search, Settings2 } from "lucide-react";
import { Suspense, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";

import { ApiError, fetchHealth } from "../lib/api";
import {
  getSelectedWorkspaceId,
  setSelectedWorkspaceId as persistSelectedWorkspaceId,
} from "../lib/navigationPreferences";
import {
  fetchBootstrapStatus,
  fetchCurrentUser,
  listWorkspaceProjects,
  listWorkspaces,
  loginUser,
  registerUser,
} from "../features/access/api";
import { queryKeys } from "../lib/queryKeys";
import { getRememberedProjectId } from "../lib/navigationPreferences";
import {
  Button,
  Field,
  Input,
  Select,
  PageHeader,
  RecordList,
  ActionLink,
  Card,
  Alert,
} from "../components/ui";
import { CreateProjectForm } from "../features/project/CreateProjectForm";
import { ProjectCard } from "../features/project/ProjectCard";
import { ProjectLobbyStudio } from "../features/project/ProjectLobbyStudio";
import { projectCopy as copy } from "../features/project/projectCopy";
import "../features/project/project-library.css";
import { LazyWorkspaceSettingsPage } from "./pages";
import { rootRoute } from "./__root";
import "./project-entry.css";

export const indexRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/",
  beforeLoad: ({ location }) => {
    if (new URLSearchParams(location.searchStr).get("panel") === "select") {
      throw redirect({ to: "/", search: { ...location.search, panel: undefined }, replace: true });
    }
    const hash = location.hash.replace(/^#/, "");
    if (hash === "project-filters" || hash === "recent-projects") {
      throw redirect({
        to: "/",
        search: { create: undefined, panel: hash === "project-filters" ? "workspace" : "recent" },
        hash: "",
        replace: true,
      });
    }
    const createParam = new URLSearchParams(location.searchStr).get("create");
    if (createParam === "false" || createParam === "0") {
      throw redirect({
        to: "/",
        search: { ...location.search, create: undefined },
        hash: location.hash,
        replace: true,
      });
    }
  },
  validateSearch: (
    search: Record<string, unknown>,
  ): { create?: boolean; panel?: "workspace" | "recent" } => ({
    create:
      search.create === true || search.create === "1" || search.create === "true"
        ? true
        : undefined,
    panel: (search.panel === "workspace" || search.panel === "recent"
      ? search.panel
      : undefined) as "workspace" | "recent" | undefined,
  }),
  component: HomePage,
});

const PROJECT_PAGE_SIZE = 12;

function ProjectEntry({
  task,
  title,
  serviceStatus,
  hidden,
  children,
}: {
  task: "account" | "create" | "workspace";
  title: string;
  serviceStatus: ReactNode;
  hidden: boolean;
  children: ReactNode;
}) {
  return (
    <div className="df-project-entry" data-task={task} hidden={hidden}>
      <section className="df-entry-panel">
        {!hidden && <PageHeader title={title} actions={serviceStatus || undefined} />}
        {children}
      </section>
      {!hidden && (
        <figure className="df-entry-sample">
          <img src="/examples/lantern-scene.webp" alt="" />
          <figcaption>水乡灯影 · 作品示例</figcaption>
        </figure>
      )}
    </div>
  );
}

function HomePage() {
  const navigate = useNavigate();
  const search = indexRoute.useSearch();
  const queryClient = useQueryClient();
  const health = useQuery({
    queryKey: queryKeys.health(),
    queryFn: fetchHealth,
    refetchInterval: (query) => (query.state.status === "error" ? 60000 : false),
    staleTime: 30000,
    retry: 1,
  });
  const bootstrapStatus = useQuery({
    queryKey: queryKeys.auth.bootstrap(),
    queryFn: fetchBootstrapStatus,
    retry: 1,
  });
  const currentUser = useQuery({
    queryKey: queryKeys.auth.currentUser(),
    queryFn: fetchCurrentUser,
    retry: false,
  });
  const workspaces = useQuery({
    queryKey: queryKeys.workspace.list(),
    queryFn: listWorkspaces,
    enabled: Boolean(currentUser.data),
  });
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [displayName, setDisplayName] = useState("创作者");
  const [selectedWorkspaceId, setSelectedWorkspaceId] = useState<string | null>(
    getSelectedWorkspaceId,
  );
  const createOpen = Boolean(search.create);
  const setCreateOpen = (open: boolean) =>
    void navigate({ to: "/", search: { ...search, create: open || undefined } });
  const [projectFilter, setProjectFilter] = useState("");
  const projectSearch = useRef<HTMLInputElement>(null);
  const [visibleProjectLimit, setVisibleProjectLimit] = useState(PROJECT_PAGE_SIZE);
  const [error, setError] = useState<string | null>(null);

  const selectWorkspace = useCallback((workspaceId: string | null) => {
    persistSelectedWorkspaceId(workspaceId);
    setSelectedWorkspaceId(workspaceId);
  }, []);

  useEffect(() => {
    if (!selectedWorkspaceId && workspaces.data?.[0]) selectWorkspace(workspaces.data[0].id);
    if (
      selectedWorkspaceId &&
      workspaces.data &&
      !workspaces.data.some((workspace) => workspace.id === selectedWorkspaceId)
    ) {
      selectWorkspace(workspaces.data[0]?.id ?? null);
    }
  }, [selectWorkspace, selectedWorkspaceId, workspaces.data]);

  const projects = useQuery({
    queryKey: queryKeys.workspace.projects(selectedWorkspaceId),
    queryFn: () => listWorkspaceProjects(selectedWorkspaceId!),
    enabled: Boolean(
      currentUser.data &&
      selectedWorkspaceId &&
      workspaces.data?.some((workspace) => workspace.id === selectedWorkspaceId),
    ),
  });

  const authenticate = useMutation({
    onMutate: async () => {
      selectWorkspace(null);
      await Promise.all([
        queryClient.cancelQueries({ queryKey: queryKeys.auth.currentUser() }),
        queryClient.cancelQueries({ queryKey: queryKeys.workspace.list() }),
        queryClient.cancelQueries({ queryKey: queryKeys.workspace.projectsRoot() }),
      ]);
      queryClient.removeQueries({ queryKey: queryKeys.auth.currentUser() });
      queryClient.removeQueries({ queryKey: queryKeys.workspace.list() });
      queryClient.removeQueries({ queryKey: queryKeys.workspace.projectsRoot() });
    },
    mutationFn: async (mode: "login" | "register") => {
      setError(null);
      return mode === "register"
        ? registerUser(email, password, displayName)
        : loginUser(email, password);
    },
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: queryKeys.auth.currentUser() });
      await queryClient.invalidateQueries({ queryKey: queryKeys.workspace.list() });
      await queryClient.invalidateQueries({ queryKey: queryKeys.auth.bootstrap() });
    },
    onError: (cause: Error) => {
      if (cause instanceof ApiError && cause.status === 401) {
        setError("邮箱或密码不正确，请使用初始化此实例时创建的 Owner 账号。");
      } else if (cause instanceof ApiError && cause.code === "REGISTRATION_CLOSED") {
        setError("此单用户实例已有 Owner，请直接登录。");
      } else {
        setError(cause.message);
      }
    },
  });

  const dbUp = health.data?.db === "up" || (health.data?.status === "ok" && !health.data?.db);
  const apiLive = Boolean(health.data && !health.isError && health.data.status === "ok" && dbUp);
  const registrationAvailable = bootstrapStatus.data?.registration_available === true;
  const ownerInitialized = bootstrapStatus.data?.owner_initialized === true;
  const bootstrapReady = bootstrapStatus.data !== undefined;
  const authFormReady = email.trim().length > 0 && password.length > 0;
  const rememberedProjectId = getRememberedProjectId();
  const recentProject =
    (projects.data ?? []).find((project) => project.id === rememberedProjectId) ?? null;
  const visibleProjects = useMemo(() => {
    const scope =
      search.panel === "recent" ? (recentProject ? [recentProject] : []) : (projects.data ?? []);
    const value = projectFilter.trim().toLocaleLowerCase();
    if (!value) return scope;
    return scope.filter((project) => project.name.toLocaleLowerCase().includes(value));
  }, [projectFilter, projects.data, search.panel, recentProject]);
  const displayedProjects = visibleProjects.slice(0, visibleProjectLimit);
  const remainingProjectCount = visibleProjects.length - displayedProjects.length;

  useEffect(() => {
    setVisibleProjectLimit(PROJECT_PAGE_SIZE);
  }, [projectFilter, selectedWorkspaceId, search.panel]);
  const queryError =
    workspaces.error instanceof Error
      ? workspaces.error.message
      : projects.error instanceof Error
        ? projects.error.message
        : null;

  function openProject(projectId: string) {
    void navigate({ to: "/projects/$projectId", params: { projectId } });
  }

  function chooseProject() {
    if (search.panel === "recent") void navigate({ to: "/", search: {} });
    projectSearch.current?.focus();
  }

  const showLibrary = Boolean(currentUser.data && !createOpen && search.panel !== "workspace");
  const studioState =
    workspaces.isError || projects.isError
      ? "error"
      : workspaces.isPending
        ? "loading"
        : !workspaces.data?.length
          ? "no-workspace"
          : projects.isPending
            ? "loading"
            : projects.data?.length
              ? "has-projects"
              : "no-project";
  const serviceStatus = !apiLive && <span className="status-bad">服务未就绪</span>;
  const task = currentUser.data ? (createOpen ? "create" : "workspace") : "account";
  const taskTitle =
    task === "create"
      ? copy.newProject
      : task === "workspace"
        ? copy.workspace
        : !bootstrapReady
          ? "工作台"
          : ownerInitialized
            ? "登录工作台"
            : "创建管理员账号";
  const feedback = (error || queryError) && (
    <Alert role="alert" type="error" showIcon description={<>{error ?? queryError}</>} />
  );

  return (
    <main
      className="df-page df-project-lobby"
      data-testid="home-panel"
      data-view={showLibrary ? "library" : "task"}
    >
      <ProjectEntry
        task={task}
        title={taskTitle}
        serviceStatus={serviceStatus}
        hidden={showLibrary}
      >
        {!currentUser.data ? (
          !bootstrapReady ? (
            <p className="muted df-entry-loading" role="status">
              正在确认实例账号状态…
            </p>
          ) : (
            <form
              className="df-entry-auth-form"
              onSubmit={(event) => {
                event.preventDefault();
                authenticate.mutate(ownerInitialized ? "login" : "register");
              }}
            >
              <Field>
                邮箱
                <Input
                  id="email"
                  name="email"
                  type="email"
                  value={email}
                  onChange={(event) => setEmail(event.target.value)}
                  autoComplete="username"
                  placeholder="owner@example.com"
                  required
                />
              </Field>
              <Field>
                密码
                <Input
                  id={ownerInitialized ? "current-password" : "new-password"}
                  name="password"
                  type="password"
                  value={password}
                  onChange={(event) => setPassword(event.target.value)}
                  autoComplete={ownerInitialized ? "current-password" : "new-password"}
                  placeholder="输入密码"
                  required
                />
              </Field>
              {registrationAvailable && !ownerInitialized && (
                <Field>
                  显示名
                  <Input
                    id="display-name"
                    name="display-name"
                    value={displayName}
                    onChange={(event) => setDisplayName(event.target.value)}
                    autoComplete="name"
                  />
                </Field>
              )}
              <div className="df-entry-auth-actions">
                {ownerInitialized && (
                  <Button
                    tone="primary"
                    type="submit"
                    disabled={authenticate.isPending || !apiLive || !authFormReady}
                  >
                    登录
                  </Button>
                )}
                {registrationAvailable && !ownerInitialized && (
                  <Button
                    tone="primary"
                    type="submit"
                    disabled={
                      authenticate.isPending || !apiLive || !authFormReady || !displayName.trim()
                    }
                  >
                    初始化 Owner
                  </Button>
                )}
              </div>
            </form>
          )
        ) : (
          <>
            <CreateProjectForm
              open={createOpen}
              workspaceId={selectedWorkspaceId}
              workspaces={workspaces.data ?? []}
              onWorkspaceChange={selectWorkspace}
              onCancel={() => setCreateOpen(false)}
              onCreated={(projectId) =>
                void navigate({ to: "/projects/$projectId", params: { projectId } })
              }
            />
            {!createOpen && search.panel === "workspace" && (
              <section
                className="df-workspace-management"
                aria-label="管理工作空间"
                data-testid="workspace-management-disclosure"
              >
                <Suspense fallback={<p role="status">正在读取工作空间…</p>}>
                  <LazyWorkspaceSettingsPage onWorkspaceChange={selectWorkspace} />
                </Suspense>
              </section>
            )}
          </>
        )}
        {!showLibrary && feedback}
      </ProjectEntry>
      {showLibrary && (
        <ProjectLobbyStudio
          state={studioState}
          onCreate={() => setCreateOpen(true)}
          onChooseProject={chooseProject}
          sidebar={
            <PageHeader
              title={copy.title}
              actions={
                <>
                  {serviceStatus}
                  <Button tone="primary" onClick={() => setCreateOpen(true)}>
                    <Plus size={16} aria-hidden="true" />
                    {copy.newProject}
                  </Button>
                </>
              }
            >
              <div className="df-workspace-filter">
                <Field>
                  <span className="sr-only">{copy.workspace}</span>
                  <Select
                    aria-label={copy.workspaceFilter}
                    value={selectedWorkspaceId ?? ""}
                    onChange={(event) => selectWorkspace(event || null)}
                  >
                    {(workspaces.data ?? []).map((workspace) => (
                      <option key={workspace.id} value={workspace.id}>
                        {workspace.name}
                      </option>
                    ))}
                  </Select>
                </Field>
                <ActionLink
                  tone="ghost"
                  to="/"
                  search={{ panel: "workspace" }}
                  aria-label={copy.manageWorkspace}
                  title={copy.manageWorkspace}
                >
                  <Settings2 size={18} aria-hidden="true" />
                </ActionLink>
              </div>
            </PageHeader>
          }
        >
          <section className="df-lobby-section" aria-label="项目列表与筛选">
            <div className="df-project-filters" id="project-filters">
              <nav className="qc-local-tabs" aria-label="项目筛选">
                <Link
                  to="/"
                  search={{}}
                  activeProps={{}}
                  aria-current={search.panel !== "recent" ? "page" : undefined}
                >
                  {copy.all}
                </Link>
                <Link
                  to="/"
                  search={{ panel: "recent" }}
                  activeProps={{}}
                  aria-current={search.panel === "recent" ? "page" : undefined}
                >
                  {copy.recent}
                </Link>
                {projects.isSuccess && (
                  <span className="df-project-total" aria-live="polite">
                    {copy.count(visibleProjects.length)}
                  </span>
                )}
              </nav>
              <div className="df-project-search">
                <Input
                  ref={projectSearch}
                  prefix={<Search size={16} aria-hidden="true" />}
                  aria-label={copy.search}
                  value={projectFilter}
                  onChange={(event) => setProjectFilter(event.target.value)}
                  placeholder={copy.search}
                />
              </div>
            </div>

            {studioState === "error" ? (
              <Card role="status">
                <p>无法读取项目列表，请重新加载。</p>
                <Button
                  onClick={() => {
                    void workspaces.refetch();
                    if (selectedWorkspaceId) void projects.refetch();
                  }}
                >
                  重新加载列表
                </Button>
              </Card>
            ) : workspaces.isPending ? (
              <p role="status">正在读取工作空间…</p>
            ) : studioState === "no-workspace" ? (
              <Card>
                <p>还没有工作空间。</p>
                <Link to="/" search={{ panel: "workspace" }}>
                  管理工作空间
                </Link>
              </Card>
            ) : projects.isPending ? (
              <Card className="muted" role="status">
                正在读取项目…
              </Card>
            ) : visibleProjects.length ? (
              <RecordList className="df-project-grid" aria-label="项目列表">
                {displayedProjects.map((project) => (
                  <li key={project.id}>
                    <ProjectCard project={project} onOpen={openProject} />
                  </li>
                ))}
              </RecordList>
            ) : (
              <Card className="muted">
                <p>
                  {search.panel === "recent" && !recentProject
                    ? "当前空间还没有最近打开的项目。"
                    : projectFilter.trim()
                      ? "没有符合搜索条件的项目。"
                      : "当前空间暂无项目。"}
                </p>
                {!projectFilter.trim() && search.panel !== "recent" && (
                  <Button tone="primary" onClick={() => setCreateOpen(true)}>
                    创建第一个项目
                  </Button>
                )}
              </Card>
            )}

            {remainingProjectCount > 0 && (
              <div className="df-project-more">
                <Button
                  tone="ghost"
                  type="button"
                  onClick={() => setVisibleProjectLimit((limit) => limit + PROJECT_PAGE_SIZE)}
                >
                  显示更多项目（剩余 {remainingProjectCount} 个）
                </Button>
              </div>
            )}
          </section>
        </ProjectLobbyStudio>
      )}
      {showLibrary && feedback}
    </main>
  );
}
