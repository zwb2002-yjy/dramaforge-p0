import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, defaultParseSearch, useRouter, useRouterState } from "@tanstack/react-router";
import {
  ArrowLeft,
  BookOpen,
  CheckCheck,
  ChevronRight,
  Clapperboard,
  FileText,
  Film,
  Folder,
  Image,
  Layers,
  Library,
  Menu,
  Play,
  Send,
  Settings,
  Sparkles,
  UserRound,
  Wrench,
} from "lucide-react";
import {
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
  type Ref,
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
import { zhProjectStage } from "../../lib/zh";
import { ContextNavigation } from "./ContextNavigation";
import { ProjectChatLayout } from "./projectChatLayout";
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
import { PROJECT_VIEW_LABELS, GLOBAL_NAV_LABELS } from "./projectNavigation";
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
  if (!media) {
    return (
      <span className="studio-project-thumb" aria-hidden="true">
        <Folder size={24} />
      </span>
    );
  }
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
  to,
  icon: Icon,
  onActivate,
  search,
  linkRef,
}: {
  active: boolean;
  expanded?: boolean;
  label: string;
  to: string;
  icon: typeof Folder;
  onActivate?: () => void;
  search?: Record<string, unknown>;
  linkRef?: Ref<HTMLAnchorElement>;
}) {
  return (
    <Link
      to={to}
      ref={linkRef}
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
      <Icon size={18} aria-hidden="true" />
      <span>{label}</span>
    </Link>
  );
}

function ContextLink({
  active,
  label,
  to,
  icon: Icon,
  visibleLabel,
  search,
}: {
  active: boolean;
  label: string;
  to: string;
  icon: typeof FileText;
  visibleLabel?: string;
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
      <Icon size={17} aria-hidden="true" />
      <span>{visibleLabel ?? label}</span>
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
  const isProject = primary === "project";
  const shellRef = useRef<HTMLDivElement>(null);
  const brandbarRef = useRef<HTMLElement>(null);
  useLayoutEffect(() => {
    const shell = shellRef.current;
    const brandbar = brandbarRef.current;
    if (!shell || !brandbar) return;

    const sync = () => {
      const height = brandbar.getBoundingClientRect().height;
      if (height > 0) shell.style.setProperty("--df-institution-brandbar-height", `${height}px`);
    };
    sync();
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(sync);
    observer?.observe(brandbar);
    return () => observer?.disconnect();
  }, []);
  const hasContext = isProject || primary === "settings";
  const drawerWidth = isProject ? 800 : 1100;
  const [narrow, setNarrow] = useState(() => window.innerWidth < drawerWidth);
  const [secondaryOpen, setSecondaryOpen] = useState(
    () => hasContext && window.innerWidth >= drawerWidth,
  );
  const projectTrigger = useRef<HTMLButtonElement>(null);
  const chatTrigger = useRef<HTMLButtonElement>(null);
  const settingsTrigger = useRef<HTMLAnchorElement>(null);
  const [chatProjectId, setChatProjectId] = useState<string | null>(null);
  const chatExpanded = isProject && chatProjectId !== null && chatProjectId === projectId;
  const showChat = useCallback(() => setChatProjectId(projectId ?? null), [projectId]);
  const closeChat = useCallback(() => setChatProjectId(null), []);
  const restoreChatFocus = useCallback(() => chatTrigger.current?.focus(), []);
  const chatLayout = useMemo(
    () => ({
      narrow,
      open: chatExpanded,
      show: showChat,
      close: closeChat,
      restoreFocus: restoreChatFocus,
    }),
    [narrow, chatExpanded, showChat, closeChat, restoreChatFocus],
  );
  const projectOverview = isProject && pathname.replace(/\/$/, "") === `/projects/${projectId}`;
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
  const closeNavigation = useCallback(() => {
    if (isProject && openRef.current) restoreFocusPending.current = true;
    setSecondaryOpen(false);
    // Restore focus after the library has closed its modal navigation.
    requestAnimationFrame(() => {
      if (isProject) restoreProjectFocus();
      else settingsTrigger.current?.focus();
    });
  }, [isProject, restoreProjectFocus]);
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
      if (event.key !== "Escape" || event.defaultPrevented || event.cancelBubble) return;
      // Modal layers have their own Escape handlers, even when the desktop rail is open.
      const modalOpen = Array.from(
        document.querySelectorAll('[role="dialog"][aria-modal="true"]'),
      ).some((dialog) => dialog.getClientRects().length > 0);
      if (!modalOpen) closeNavigation();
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
  const project = projectContext.data?.project;
  const projectName = project?.name ?? "当前项目";
  const projectStage = project && zhProjectStage(project.stage);
  const settingsOrigin = primary === "settings" ? returnTo : location.href;
  const settingsSearch = settingsOrigin ? { returnTo: settingsOrigin } : {};
  const returnUrl = new URL(returnTo ?? "/", window.location.origin);
  const returnSearch = defaultParseSearch(returnUrl.search);
  const creationView = creationViewFromPath(pathname);
  const storyActive = creationView === "script";
  const publicAssetsActive = creationView === "assets" && location.search.scope === "public";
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
      className={isProject ? "studio-parent-return" : "df-workspace-return"}
      aria-label="页面返回"
      data-testid="workspace-return"
    >
      <Link
        to={backTarget.to}
        search={backTarget.search}
        hash={backTarget.hash}
        activeProps={{}}
        aria-label={backTarget.label}
        title={backTarget.label}
      >
        <ArrowLeft size={18} aria-hidden="true" />
        <span>{backTarget.label}</span>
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
      ref={shellRef}
      className={`df-global-shell${hasContext && secondaryOpen ? " secondary-open" : ""}`}
      data-testid="workstation-shell"
      data-primary-section={primary}
      data-chat-expanded={chatExpanded}
    >
      <header className="institution-brandbar" ref={brandbarRef}>
        <Link
          to="/"
          search={{}}
          className="studio-brand"
          aria-label="DramaForge 机构版 · 智能创意平台"
          title="返回我的项目"
          activeProps={{}}
        >
          <span className="studio-brand-icon" aria-hidden="true">
            <Play size={14} fill="currentColor" />
          </span>
          <strong>DramaForge 机构版</strong>
          <span className="studio-brand-tagline">· 智能创意平台</span>
        </Link>
        {isProject && (
          <div className="studio-project-actions">
            {pageReturn}
            <Button
              ref={projectTrigger}
              tone="ghost"
              aria-label="项目导航"
              title={secondaryOpen ? "收起项目导航" : "展开项目导航"}
              aria-controls="project-navigation"
              aria-expanded={secondaryOpen}
              data-testid="project-navigation-toggle"
              onClick={() => {
                restoreFocusPending.current = false;
                setSecondaryOpen((open) => !open);
              }}
            >
              <Menu size={18} aria-hidden="true" />
            </Button>
            <Button
              ref={chatTrigger}
              className="studio-chat-toggle"
              id="studio-chat-toggle"
              tone="ghost"
              aria-label="创意助手"
              title="创意助手"
              aria-expanded={chatExpanded}
              aria-controls="project-chat-rail"
              onClick={() => setChatProjectId(chatExpanded ? null : projectId)}
            >
              <Sparkles size={18} aria-hidden="true" />
            </Button>
          </div>
        )}
        <nav aria-label="一级导航">
          {!isProject && (
            <PrimaryLink
              active={primary === "projects"}
              label={GLOBAL_NAV_LABELS.projects}
              to="/"
              icon={Folder}
            />
          )}
          <PrimaryLink
            active={primary === "knowledge"}
            label={GLOBAL_NAV_LABELS.knowledge}
            to="/knowledge"
            icon={Library}
          />
          <PrimaryLink
            to="/settings/models"
            search={settingsSearch}
            active={primary === "settings"}
            expanded={secondaryOpen}
            label={isProject ? "平台设置" : GLOBAL_NAV_LABELS.settings}
            icon={Settings}
            linkRef={settingsTrigger}
            onActivate={
              primary === "settings" ? () => setSecondaryOpen((open) => !open) : undefined
            }
          />
          {primary !== "settings" && (
            <PrimaryLink
              to="/settings/account"
              search={settingsSearch}
              active={false}
              label="账号"
              icon={UserRound}
            />
          )}
        </nav>
      </header>

      {hasContext && (
        <ContextNavigation modal={narrow} open={secondaryOpen} onClose={closeNavigation}>
          <aside
            id={isProject ? "project-navigation" : "context-navigation"}
            className="df-context-sidebar"
            aria-label="二级导航"
            ref={navigationRef}
            tabIndex={-1}
          >
            {isProject && projectId && (
              <>
                <header className="studio-project-card">
                  <Link
                    to="/"
                    search={{}}
                    className="df-project-switcher"
                    aria-label="切换项目"
                    aria-describedby="studio-project-name"
                    title="切换项目"
                  >
                    <StudioProjectThumbnail />
                    <span className="studio-project-card-copy">
                      <strong id="studio-project-name" title={projectName}>
                        {projectName}
                      </strong>
                      {projectStage && <small>{projectStage}</small>}
                    </span>
                    <ChevronRight size={16} aria-hidden="true" />
                  </Link>
                </header>
                <nav aria-label="创作导航">
                  <ContextLink
                    active={projectOverview}
                    label="项目概览"
                    visibleLabel="项目"
                    to={`/projects/${projectId}`}
                    icon={Folder}
                  />
                  <ContextLink
                    active={creationView === "files"}
                    label="资料"
                    to={`/projects/${projectId}/files`}
                    icon={FileText}
                  />
                  <ContextLink
                    active={creationView === "research"}
                    label="研究"
                    to={`/projects/${projectId}/research`}
                    icon={BookOpen}
                  />
                  <ContextLink
                    active={storyActive}
                    label="内容"
                    to={`/projects/${projectId}/script`}
                    icon={Layers}
                  />
                  <ContextLink
                    active={
                      creationView === "assets" &&
                      typeof location.search.kind !== "string" &&
                      !publicAssetsActive
                    }
                    label="素材"
                    to={`/projects/${projectId}/assets`}
                    icon={Image}
                  />
                  <ContextLink
                    active={creationView === "edit"}
                    label="交付"
                    to={`/projects/${projectId}/edit`}
                    icon={Send}
                  />
                  <div className="studio-nav-group">项目素材</div>
                  <ContextLink
                    active={storyActive}
                    label="故事内容"
                    to={`/projects/${projectId}/script`}
                    icon={Folder}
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
                        creationView === "assets" &&
                        !publicAssetsActive &&
                        location.search.kind === kind
                      }
                      label={label}
                      to={`/projects/${projectId}/assets`}
                      search={{ kind }}
                      icon={Folder}
                    />
                  ))}
                  <ContextLink
                    active={publicAssetsActive}
                    label="公共资产"
                    to={`/projects/${projectId}/assets`}
                    search={{ scope: "public" }}
                    icon={Library}
                  />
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
        {!isProject && pageReturn}
        <ProjectChatLayout.Provider value={chatLayout}>
          <StudioSubjectProvider pathname={pathname}>{projectContent}</StudioSubjectProvider>
        </ProjectChatLayout.Provider>
      </div>
    </div>
  );
  return (
    <StudioSelectionProvider pathname={pathname} projectId={projectId}>
      {shell}
    </StudioSelectionProvider>
  );
}
