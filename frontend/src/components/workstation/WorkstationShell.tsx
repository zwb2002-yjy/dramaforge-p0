import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, defaultParseSearch, useRouter, useRouterState } from "@tanstack/react-router";
import {
  Aperture,
  ArrowLeft,
  Clapperboard,
  FileText,
  Film,
  FolderKanban,
  FolderOpen,
  Library,
  Package,
  PanelLeftClose,
  CheckCheck,
  Scissors,
  Settings,
  UserRound,
  Wrench,
} from "lucide-react";
import {
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";

import { resolveProjectWorkspace } from "../../features/project/api";
import { reviewOriginSearch } from "../../features/review/reviewTarget";
import { ApiError } from "../../lib/api";
import {
  getSelectedWorkspaceId,
  setRememberedProjectId,
  setSelectedWorkspaceId,
  validateSettingsReturnTo,
} from "../../lib/navigationPreferences";
import { queryKeys } from "../../lib/queryKeys";
import { ContextNavigation } from "./ContextNavigation";
import {
  ProjectDirectorDraftContext,
  SetStudioMedia,
  SetStudioSubject,
  StudioSelection,
  StudioSubjectContext,
  type StudioAttachment,
  type StudioMedia,
  type StudioSubject,
  type ProjectDirectorDraftReader,
} from "./StudioSelection";
import { Disclosure, Button, Card, Alert } from "../ui";
import {
  ProjectNavigationContext,
  PROJECT_VIEW_LABELS,
  GLOBAL_NAV_LABELS,
} from "./projectNavigation";
import "./navigation-shell.css";

type WorkstationShellProps = {
  children: ReactNode;
};

function StudioSelectionProvider({
  pathname,
  projectId,
  children,
}: WorkstationShellProps & { pathname: string; projectId: string | null }) {
  const [selectedMedia, setSelectedMedia] = useState<{
    path: string;
    media: StudioMedia | null;
  } | null>(null);
  const show = useCallback(
    (media: StudioMedia | null) => setSelectedMedia({ path: pathname, media }),
    [pathname],
  );
  const media = selectedMedia?.path === pathname ? selectedMedia.media : null;
  const [selectedAttachment, setSelectedAttachment] = useState<{
    project: string | null;
    attachment: StudioAttachment | null;
  } | null>(null);
  const showAttachment = useCallback(
    (attachment: StudioAttachment | null) =>
      setSelectedAttachment({ project: projectId, attachment }),
    [projectId],
  );
  const attachment =
    selectedAttachment?.project === projectId ? selectedAttachment.attachment : null;
  const selection = useMemo(
    () => ({ media, show, attachment, showAttachment }),
    [media, show, attachment, showAttachment],
  );
  return (
    <SetStudioMedia.Provider value={show}>
      <StudioSelection.Provider value={selection}>{children}</StudioSelection.Provider>
    </SetStudioMedia.Provider>
  );
}

function StudioProjectThumbnail() {
  const media = useContext(StudioSelection)?.media;
  if (!media) return null;
  return (
    <div className="studio-project-thumb">
      {media.video ? (
        <video muted playsInline src={media.url + "#t=0.01"} preload="metadata" />
      ) : (
        <img alt="" src={media.url} />
      )}
    </div>
  );
}

function StudioSubjectProvider({
  pathname,
  children,
}: WorkstationShellProps & { pathname: string }) {
  const draftReader = useRef<ProjectDirectorDraftReader | null>(null);
  const [actionHost, setActionHost] = useState<HTMLDivElement | null>(null);
  const composer = useMemo(
    () => ({ reader: draftReader, actionHost, setActionHost }),
    [actionHost],
  );
  const [selection, setSelection] = useState<{
    path: string;
    subject: StudioSubject | null;
  } | null>(null);
  const showSubject = useCallback(
    (subject: StudioSubject | null) => setSelection({ path: pathname, subject }),
    [pathname],
  );
  const subject = selection?.path === pathname ? selection.subject : null;
  return (
    <SetStudioSubject.Provider value={showSubject}>
      <StudioSubjectContext.Provider value={subject}>
        <ProjectDirectorDraftContext.Provider value={composer}>
          {children}
        </ProjectDirectorDraftContext.Provider>
      </StudioSubjectContext.Provider>
    </SetStudioSubject.Provider>
  );
}

type PrimarySection = "projects" | "project" | "knowledge" | "settings";

function projectIdFromPath(pathname: string): string | null {
  return (
    pathname.match(/^\/projects\/([^/]+)/)?.[1] ??
    pathname.match(/^\/settings\/projects\/([^/]+)/)?.[1] ??
    null
  );
}

function primarySectionFromPath(pathname: string): PrimarySection {
  if (pathname.startsWith("/settings")) return "settings";
  if (pathname.startsWith("/knowledge")) return "knowledge";
  if (pathname.startsWith("/projects/")) return "project";
  return "projects";
}

function creationViewFromPath(pathname: string): string | null {
  const segment = pathname.match(/^\/projects\/[^/]+\/([^/]+)/)?.[1] ?? null;
  return segment;
}

function PrimaryLink({
  active,
  expanded,
  label,
  visibleLabel,
  to,
  icon: Icon,
  onActivate,
  search,
}: {
  active: boolean;
  expanded?: boolean;
  label: string;
  visibleLabel?: string;
  to: string;
  icon: typeof FolderKanban;
  onActivate?: () => void;
  search?: Record<string, unknown>;
}) {
  return (
    <Link
      to={to}
      search={search ?? {}}
      activeOptions={{ exact: true, includeSearch: true }}
      activeProps={{}}
      className={active ? "active" : undefined}
      aria-current={active ? "page" : undefined}
      aria-label={label}
      title={label}
      aria-expanded={onActivate ? active && expanded : undefined}
      aria-controls={onActivate ? "context-navigation" : undefined}
      onClick={(event) => {
        if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey)
          return;
        if (active && onActivate) {
          event.preventDefault();
          onActivate();
        }
      }}
    >
      <Icon size={20} aria-hidden="true" />
      <span>{visibleLabel ?? label}</span>
    </Link>
  );
}

function ContextLink({
  active,
  label,
  to,
  icon: Icon,
  description,
  step,
  search,
}: {
  active: boolean;
  label: string;
  to: string;
  icon?: typeof FileText;
  description?: string;
  step?: string;
  search?: Record<string, unknown>;
}) {
  return (
    <Link
      to={to}
      search={search ?? {}}
      activeOptions={{ exact: true, includeSearch: true }}
      activeProps={{}}
      className={active ? "active" : undefined}
      aria-current={active ? "page" : undefined}
      aria-label={label}
    >
      {step ? (
        <span className="df-context-step" aria-hidden="true">
          {step}
        </span>
      ) : (
        Icon && <Icon size={17} aria-hidden="true" />
      )}
      <span className="df-context-link-copy">
        <span>{label}</span>
        {description && <small>{description}</small>}
      </span>
    </Link>
  );
}

export function WorkstationShell({ children }: WorkstationShellProps) {
  const router = useRouter();
  const routeStatus = useRouterState({ select: (state) => state.status });
  const routeLoading = useRouterState({ select: (state) => state.isLoading });
  const queryClient = useQueryClient();
  const location = useRouterState({ select: (state) => state.location });
  const pathname = location.pathname;
  const primary = primarySectionFromPath(pathname);
  const projectId = projectIdFromPath(pathname);
  const hasContext = primary !== "projects";
  const drawerWidth = primary === "project" ? 800 : 1100;
  const [narrow, setNarrow] = useState(() => window.innerWidth < drawerWidth);
  const [secondaryOpen, setSecondaryOpen] = useState(
    () => hasContext && window.innerWidth >= drawerWidth,
  );
  const projectTrigger = useRef<HTMLButtonElement | null>(null);
  const focusOverviewCollapse = useRef(false);
  const registerOverviewCollapse = useCallback((button: HTMLButtonElement | null) => {
    if (!button || !focusOverviewCollapse.current) return;
    focusOverviewCollapse.current = false;
    // Let the reopened sidebar's visibility transition start before restoring keyboard focus.
    requestAnimationFrame(() => requestAnimationFrame(() => button.isConnected && button.focus()));
  }, []);
  const projectOverview =
    primary === "project" && pathname.replace(/\/$/, "") === `/projects/${projectId}`;
  const restoreFocusPending = useRef(false);
  const openRef = useRef(secondaryOpen);
  openRef.current = secondaryOpen;
  const restoreProjectFocus = useCallback(() => {
    const trigger = projectTrigger.current;
    if (
      restoreFocusPending.current &&
      trigger?.isConnected &&
      router.state.status === "idle" &&
      !router.state.isLoading &&
      !(openRef.current && window.innerWidth < drawerWidth)
    ) {
      trigger.focus();
      if (document.activeElement === trigger) restoreFocusPending.current = false;
    }
  }, [router, drawerWidth]);
  const registerProjectTrigger = useCallback(
    (trigger: HTMLButtonElement | null) => {
      projectTrigger.current = trigger;
      if (trigger) requestAnimationFrame(restoreProjectFocus);
    },
    [restoreProjectFocus],
  );
  const projectNavigation = useMemo(
    () =>
      primary === "project"
        ? {
            open: secondaryOpen,
            toggle: () => {
              restoreFocusPending.current = false;
              focusOverviewCollapse.current = !secondaryOpen && !narrow && projectOverview;
              setSecondaryOpen((open) => !open);
            },
            triggerRef: registerProjectTrigger,
          }
        : null,
    [primary, secondaryOpen, narrow, projectOverview, registerProjectTrigger],
  );
  const closeNavigation = useCallback(() => {
    if (primary === "project" && openRef.current) restoreFocusPending.current = true;
    setSecondaryOpen(false);
    // Restore focus after the library has closed its modal navigation.
    requestAnimationFrame(() => {
      if (primary === "project") restoreProjectFocus();
      else
        document
          .querySelector<HTMLElement>('.df-primary-sidebar [aria-controls="context-navigation"]')
          ?.focus();
    });
  }, [primary, restoreProjectFocus]);
  const previousLocation = useRef(location.href);
  const previousPrimary = useRef(primary);
  useEffect(() => {
    if (!hasContext) {
      setSecondaryOpen(false);
    } else if (previousPrimary.current !== primary) {
      setSecondaryOpen(!narrow);
    } else if (previousLocation.current !== location.href && window.innerWidth < drawerWidth) {
      closeNavigation();
    }
    previousPrimary.current = primary;
    previousLocation.current = location.href;
  }, [location.href, primary, hasContext, narrow, closeNavigation, drawerWidth]);

  useEffect(() => {
    if (!secondaryOpen || narrow) return;
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") closeNavigation();
    };
    window.addEventListener("keydown", closeOnEscape);
    return () => window.removeEventListener("keydown", closeOnEscape);
  }, [secondaryOpen, narrow, closeNavigation]);

  const drawerOpen = hasContext && secondaryOpen && narrow;
  useEffect(() => {
    if (drawerOpen) return;
    const frame = requestAnimationFrame(restoreProjectFocus);
    return () => cancelAnimationFrame(frame);
  }, [drawerOpen, location.href, routeStatus, routeLoading, restoreProjectFocus]);
  const navigationRef = useRef<HTMLElement>(null);
  useEffect(() => {
    const wide = window.matchMedia(`(min-width: ${drawerWidth}px)`);
    const syncNavigation = () => {
      setNarrow(!wide.matches);
      if (!wide.matches && navigationRef.current?.contains(document.activeElement)) {
        closeNavigation();
      } else {
        setSecondaryOpen(hasContext && wide.matches);
      }
    };
    syncNavigation();
    wide.addEventListener("change", syncNavigation);
    return () => wide.removeEventListener("change", syncNavigation);
  }, [hasContext, navigationRef, closeNavigation, drawerWidth]);
  useEffect(() => {
    if (!drawerOpen) return;
    // Ant Design owns trapping/Escape. Opening an animated sidebar
    // needs one rendered frame before its initially hidden links can take focus.
    let focusFrame = 0;
    const frame = requestAnimationFrame(() => {
      focusFrame = requestAnimationFrame(() =>
        navigationRef.current?.querySelector<HTMLElement>("a[href]")?.focus(),
      );
    });
    return () => {
      cancelAnimationFrame(frame);
      cancelAnimationFrame(focusFrame);
    };
  }, [drawerOpen, navigationRef]);

  const [activatedProjectId, setActivatedProjectId] = useState<string | null>(null);
  const projectContext = useQuery({
    queryKey: queryKeys.project.workspaceContext(projectId ?? "none"),
    queryFn: async () => {
      const resolved = await resolveProjectWorkspace(projectId!, getSelectedWorkspaceId());
      queryClient.setQueryData(queryKeys.project.detail(projectId!), resolved.project);
      return resolved;
    },
    enabled: Boolean(projectId),
    retry: false,
    staleTime: 60_000,
  });
  // A refetch with an expired cookie must not unmount a previously opened
  // editor. SessionRecovery protects the mounted draft while its Owner signs in.
  const renewingSession =
    projectContext.error instanceof ApiError &&
    projectContext.error.code === "UNAUTHORIZED" &&
    projectContext.data?.project.id === projectId &&
    activatedProjectId === projectId;
  useEffect(() => {
    if (renewingSession) return;
    if (!projectId || !projectContext.isSuccess) {
      setActivatedProjectId(null);
      return;
    }
    // A cached context must establish the same header source as a fresh read.
    // Mount children only after activation, so their first request is scoped.
    setSelectedWorkspaceId(projectContext.data.workspaceId);
    setRememberedProjectId(projectId);
    setActivatedProjectId(projectId);
  }, [projectId, projectContext.isSuccess, projectContext.data, renewingSession]);

  const returnTo = validateSettingsReturnTo(location.search.returnTo);
  const navigationProjectId =
    projectId ?? (returnTo ? projectIdFromPath(returnTo.split(/[?#]/)[0]) : null);
  const projectName =
    projectContext.data?.project.name ?? (navigationProjectId ? "当前项目" : null);
  const settingsOrigin = primary === "settings" ? returnTo : location.href;
  const settingsSearch = settingsOrigin ? { returnTo: settingsOrigin } : {};
  const returnUrl = new URL(returnTo ?? "/", window.location.origin);
  const returnSearch = defaultParseSearch(returnUrl.search);
  const creationView = creationViewFromPath(pathname);
  // Return links use a stable parent (or the validated settings origin), not
  // browser history, so they also work after a refresh or a direct visit.
  let backTarget: {
    to: string;
    search: Record<string, unknown>;
    hash?: string;
    label: string;
  } | null = null;
  if (pathname.startsWith("/settings/projects/")) {
    backTarget = { to: "/settings/models", search: settingsSearch, label: "返回模型设置" };
  } else if (primary === "settings") {
    backTarget = {
      to: returnUrl.pathname,
      search: returnSearch,
      hash: returnUrl.hash.slice(1),
      label: navigationProjectId ? "返回工作台" : "返回我的项目",
    };
  } else if (projectId && !projectOverview) {
    const projectPath = `/projects/${projectId}`;
    const origin = creationView === "review" ? reviewOriginSearch(location.search) : {};
    const shotSearch =
      typeof location.search.shotId === "string" ? { shotId: location.search.shotId } : {};
    if (/^\/projects\/[^/]+\/scenes\/[^/]+$/.test(pathname) || origin.from === "scenes") {
      backTarget = { to: `${projectPath}/scenes`, search: {}, label: "返回场景" };
    } else if (origin.from === "scene") {
      backTarget = {
        to: `${projectPath}/scenes/${origin.sceneId}`,
        search: shotSearch,
        label: "返回分镜",
      };
    } else if (origin.from === "production") {
      backTarget = { to: `${projectPath}/production`, search: {}, label: "返回制作进度" };
    } else if (origin.from === "review") {
      backTarget = { to: `${projectPath}/review`, search: shotSearch, label: "返回审片" };
    } else {
      backTarget = {
        to: projectPath,
        search:
          origin.from === "overview"
            ? {
                previewShot: location.search.shotId,
                previewArtifact: location.search.artifactId,
              }
            : {},
        label: "返回项目概览",
      };
    }
  } else if (location.search.panel || location.search.create) {
    backTarget = { to: "/", search: {}, label: "返回我的项目" };
  }
  const pageReturn = backTarget && (
    <nav
      className={primary === "project" ? "studio-parent-return" : "df-workspace-return"}
      aria-label="页面返回"
      data-testid="workspace-return"
    >
      <Link to={backTarget.to} search={backTarget.search} hash={backTarget.hash} activeProps={{}}>
        <ArrowLeft size={16} aria-hidden="true" />
        {backTarget.label}
      </Link>
    </nav>
  );
  const needsProjectContext = Boolean(projectId);
  const projectContent = needsProjectContext ? (
    projectContext.isPending || (!projectContext.isError && activatedProjectId !== projectId) ? (
      <main className="df-page">
        <p className="muted">正在恢复项目工作区…</p>
      </main>
    ) : projectContext.isError && !renewingSession ? (
      <main className="df-page">
        <Card>
          <h1>无法恢复项目工作区</h1>
          <Alert
            role="note"
            type="error"
            showIcon
            description={
              <>
                {projectContext.error instanceof Error
                  ? projectContext.error.message
                  : "项目可能已被删除，或当前账号已无权访问。"}
              </>
            }
          />
          <Link to="/" search={{ create: undefined }}>
            返回我的项目
          </Link>
          <Button onClick={() => void projectContext.refetch()}>重试</Button>
        </Card>
      </main>
    ) : (
      children
    )
  ) : (
    children
  );

  const shell = (
    <div
      className={`df-global-shell${hasContext && secondaryOpen ? " secondary-open" : ""}`}
      data-testid="workstation-shell"
      data-primary-section={primary}
    >
      {primary === "project" && (
        <header className="institution-brandbar">
          <Link to="/" search={{}}>
            <span className="studio-brand-icon">
              <Aperture size={17} />
            </span>
            <strong>DramaForge 机构版</strong>
            <span> · 智能创意平台</span>
          </Link>
          {backTarget?.to !== "/" && pageReturn}
          <Link to="/settings/models" search={settingsSearch} aria-label="平台设置">
            <Settings size={18} />
          </Link>
        </header>
      )}
      <aside className="df-primary-sidebar">
        <Link
          to="/"
          search={{ create: undefined }}
          className="df-primary-brand"
          activeProps={{}}
          activeOptions={{ exact: true, includeSearch: true }}
          aria-label="DramaForge 我的项目"
        >
          <Aperture size={23} aria-hidden="true" />
        </Link>
        <nav aria-label="一级导航">
          <PrimaryLink
            active={primary === "projects" || primary === "project"}
            label={GLOBAL_NAV_LABELS.projects}
            visibleLabel={GLOBAL_NAV_LABELS.projectsCompact}
            to="/"
            icon={FolderKanban}
          />
          <PrimaryLink
            active={primary === "knowledge"}
            label={GLOBAL_NAV_LABELS.knowledge}
            visibleLabel={GLOBAL_NAV_LABELS.knowledgeCompact}
            to="/knowledge"
            icon={Library}
          />
          <div className="df-primary-bottom">
            <PrimaryLink
              to="/settings/models"
              search={settingsSearch}
              active={primary === "settings"}
              expanded={secondaryOpen}
              label={GLOBAL_NAV_LABELS.settings}
              icon={Settings}
              onActivate={() => setSecondaryOpen((open) => !open)}
            />
          </div>
        </nav>
      </aside>

      {hasContext && (
        <ContextNavigation modal={narrow} open={secondaryOpen} onClose={closeNavigation}>
          <aside
            id={primary === "project" ? "project-navigation" : "context-navigation"}
            className="df-context-sidebar"
            aria-label="二级导航"
            ref={navigationRef}
            tabIndex={-1}
          >
            {primary === "project" && projectId && (
              <>
                <header>
                  <StudioProjectThumbnail />
                  <strong title={projectName ?? undefined}>{projectName}</strong>
                  <Link to="/" search={{ create: undefined }} className="df-project-switcher">
                    切换项目
                  </Link>
                  {projectOverview && !narrow && secondaryOpen && (
                    <Button
                      ref={registerOverviewCollapse}
                      tone="ghost"
                      className="studio-collapse-navigation"
                      title="收起项目导航"
                      aria-label="收起项目导航"
                      aria-controls="project-navigation"
                      aria-expanded
                      onClick={closeNavigation}
                    >
                      <PanelLeftClose size={18} aria-hidden="true" />
                    </Button>
                  )}
                </header>
                <nav aria-label="创作导航">
                  <ContextLink
                    active={pathname.replace(/\/$/, "") === `/projects/${projectId}`}
                    label="项目概览"
                    to={`/projects/${projectId}`}
                    icon={Clapperboard}
                  />
                  <ContextLink
                    active={creationView === "files"}
                    label="资料"
                    to={`/projects/${projectId}/files`}
                    icon={FolderOpen}
                  />
                  <ContextLink
                    active={creationView === "research"}
                    label="研究"
                    to={`/projects/${projectId}/research`}
                    icon={Library}
                  />
                  <ContextLink
                    active={creationView === "script"}
                    label="内容"
                    to={`/projects/${projectId}/script`}
                    icon={FileText}
                  />
                  <ContextLink
                    active={
                      creationView === "assets" &&
                      !location.searchStr.includes("kind=") &&
                      !location.searchStr.includes("scope=public")
                    }
                    label="素材"
                    to={`/projects/${projectId}/assets`}
                    icon={Package}
                  />
                  <ContextLink
                    active={creationView === "edit"}
                    label="交付"
                    to={`/projects/${projectId}/edit`}
                    icon={Scissors}
                  />
                  <div className="studio-nav-group">项目素材</div>
                  <ContextLink
                    active={false}
                    label="故事内容"
                    to={`/projects/${projectId}/script`}
                    icon={FolderOpen}
                  />
                  {[
                    ["character", "人物形象"],
                    ["scene", "场景环境"],
                    ["image", "图片素材"],
                    ["video", "视频素材"],
                  ].map(([kind, label]) => (
                    <ContextLink
                      key={kind}
                      active={
                        creationView === "assets" && location.searchStr.includes("kind=" + kind)
                      }
                      label={label}
                      to={`/projects/${projectId}/assets`}
                      search={{ kind }}
                      icon={Package}
                    />
                  ))}
                  <ContextLink
                    active={
                      creationView === "assets" && location.searchStr.includes("scope=public")
                    }
                    label="公共资产"
                    to={`/projects/${projectId}/assets`}
                    search={{ scope: "public" }}
                    icon={Library}
                  />
                  <ContextLink active={false} label="文化知识库" to="/knowledge" icon={Library} />
                  <Disclosure compact title="制作工具">
                    <ContextLink
                      active={creationView === "scenes"}
                      label={PROJECT_VIEW_LABELS.scenes}
                      to={`/projects/${projectId}/scenes`}
                      icon={Film}
                    />
                    <ContextLink
                      active={creationView === "review"}
                      label={PROJECT_VIEW_LABELS.review}
                      to={`/projects/${projectId}/review`}
                      icon={CheckCheck}
                    />
                    <ContextLink
                      active={creationView === "production"}
                      label={PROJECT_VIEW_LABELS.production}
                      to={`/projects/${projectId}/production`}
                      icon={Clapperboard}
                    />
                  </Disclosure>
                </nav>
              </>
            )}

            {primary === "settings" && (
              <>
                <header>
                  <strong>设置</strong>
                </header>
                <nav aria-label="设置导航">
                  <ContextLink
                    active={
                      pathname === "/settings/models" || pathname.startsWith("/settings/projects/")
                    }
                    label="模型设置"
                    to="/settings/models"
                    search={settingsSearch}
                    icon={Wrench}
                  />
                  <ContextLink
                    active={pathname === "/settings/account"}
                    label="账号"
                    to="/settings/account"
                    search={settingsSearch}
                    icon={UserRound}
                  />
                </nav>
              </>
            )}
          </aside>
        </ContextNavigation>
      )}

      <div className="df-shell-content">
        {primary !== "project" && pageReturn}
        <StudioSubjectProvider pathname={pathname}>
          <ProjectNavigationContext.Provider value={projectNavigation}>
            {projectContent}
          </ProjectNavigationContext.Provider>
        </StudioSubjectProvider>
      </div>
    </div>
  );
  return (
    <StudioSelectionProvider pathname={pathname} projectId={projectId}>
      {shell}
    </StudioSelectionProvider>
  );
}
