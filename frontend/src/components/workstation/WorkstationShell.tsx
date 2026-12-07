import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useRouter, useRouterState } from "@tanstack/react-router";
import { FolderOpen, Library, Play, Settings } from "lucide-react";
import {
  lazy,
  Suspense,
  useEffect,
  useLayoutEffect,
  useCallback,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type ReactNode,
} from "react";

import { fetchProject, resolveProjectWorkspace } from "../../features/project/api";
import { ApiError } from "../../lib/api";
import {
  getSelectedWorkspaceId,
  setRememberedProjectId,
  setSelectedWorkspaceId,
  subscribeSelectedWorkspaceId,
} from "../../lib/navigationPreferences";
import { queryKeys } from "../../lib/queryKeys";
import {
  readProjectSearch,
  readSettingsSearch,
  type SettingsSearch,
  type SettingsSection,
} from "../../lib/workspaceRoutes";
import { Button, Card, Drawer } from "../ui";
import {
  AttachToProjectDirector,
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
import "./navigation-shell.css";

const SettingsContent = lazy(() => import("../../features/settings/SettingsDrawerContent"));

type Props = { children: ReactNode };

type ScopedAttachment = {
  projectId: string;
  workspaceId: string;
  value: StudioAttachment;
};

function StudioContexts({
  children,
  attachment,
  showAttachment,
}: Props & {
  attachment: StudioAttachment | null;
  showAttachment: (value: StudioAttachment | null) => void;
}) {
  const [media, show] = useState<StudioMedia | null>(null);
  const [subject, showSubject] = useState<StudioSubject | null>(null);
  const draftReader = useRef<ProjectDirectorDraftReader | null>(null);
  const [actionHost, setActionHost] = useState<HTMLDivElement | null>(null);
  const composer = useMemo(
    () => ({ reader: draftReader, actionHost, setActionHost }),
    [actionHost],
  );
  const selection = useMemo(
    () => ({ media, show, attachment, showAttachment }),
    [media, attachment, showAttachment],
  );
  return (
    <SetStudioMedia.Provider value={show}>
      <StudioSelection.Provider value={selection}>
        <SetStudioSubject.Provider value={showSubject}>
          <StudioSubjectContext.Provider value={subject}>
            <ProjectDirectorDraftContext.Provider value={composer}>
              {children}
            </ProjectDirectorDraftContext.Provider>
          </StudioSubjectContext.Provider>
        </SetStudioSubject.Provider>
      </StudioSelection.Provider>
    </SetStudioMedia.Provider>
  );
}

export function WorkstationShell({ children }: Props) {
  const router = useRouter();
  const location = useRouterState({ select: (state) => state.location });
  const projectId =
    location.pathname.split("/").filter(Boolean)[0] === "projects"
      ? (location.pathname.match(/^\/projects\/([^/]+)\/?$/)?.[1] ?? null)
      : null;
  const inKnowledge = location.pathname === "/knowledge";
  const libraryProject =
    inKnowledge && typeof location.search.project === "string"
      ? location.search.project
      : undefined;
  const workspaceId = useSyncExternalStore(subscribeSelectedWorkspaceId, getSelectedWorkspaceId);
  const [sourceAttachment, setSourceAttachment] = useState<ScopedAttachment | null>(null);
  const routeSettings = readSettingsSearch(location.search);
  const drawerOpen = Boolean(routeSettings.settings);
  const settingsTrigger = useRef<HTMLButtonElement>(null);
  const header = useRef<HTMLElement>(null);
  const launchTrigger = useRef<HTMLElement | null>(null);
  const previousFocus = useRef<HTMLElement | null>(null);
  const wasOpen = useRef(false);
  const activeDrawer = useRef(drawerOpen);
  activeDrawer.current = drawerOpen;

  useLayoutEffect(() => {
    const bar = header.current;
    const shell = bar?.parentElement;
    if (!bar || !shell) return;
    const sync = () =>
      shell.style.setProperty("--df-institution-brandbar-height", `${bar.offsetHeight}px`);
    sync();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(sync);
    observer.observe(bar);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    if (drawerOpen && !wasOpen.current && !launchTrigger.current) {
      launchTrigger.current = previousFocus.current;
    }
    wasOpen.current = drawerOpen;
  }, [drawerOpen]);

  const setSettings = (settings?: SettingsSection, projectSettings = false) => {
    const patch: SettingsSearch = {
      settings,
      settingsProject: projectSettings ? true : undefined,
      settingsFocus: undefined,
    };
    if (projectId) {
      void router.navigate({
        to: "/projects/$projectId",
        params: { projectId },
        search: (previous) => ({ ...previous, ...patch }),
        replace: true,
      });
    } else if (inKnowledge) {
      void router.navigate({
        to: "/knowledge",
        search: (previous) => ({ ...previous, ...patch }),
        replace: true,
      });
    } else {
      void router.navigate({
        to: "/",
        search: (previous) => ({ ...previous, ...patch }),
        replace: true,
      });
    }
  };

  const queryClient = useQueryClient();
  const [activeProject, setActiveProject] = useState<string | null>(null);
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
  const renewingSession =
    projectContext.error instanceof ApiError &&
    projectContext.error.code === "UNAUTHORIZED" &&
    projectContext.data?.project.id === projectId &&
    activeProject === projectId;
  useEffect(() => {
    if (renewingSession) return;
    if (!projectId || !projectContext.isSuccess) {
      setActiveProject(null);
      return;
    }
    setSelectedWorkspaceId(projectContext.data.workspaceId);
    setRememberedProjectId(projectId);
    setActiveProject(projectId);
  }, [projectId, projectContext.isSuccess, projectContext.data, renewingSession]);
  const canReadProject = projectId === null || activeProject === projectId || renewingSession;
  const libraryScope = useQuery({
    queryKey: ["knowledge-project-access", workspaceId, libraryProject],
    queryFn: () => fetchProject(libraryProject!, workspaceId!),
    enabled: Boolean(libraryProject && workspaceId),
    retry: false,
  });
  const libraryCanAttach = Boolean(
    libraryScope.isSuccess &&
    libraryScope.data?.id === libraryProject &&
    libraryScope.data?.workspace_id === workspaceId,
  );
  const setStudioAttachment = useCallback(
    (value: StudioAttachment | null) => {
      if (
        !projectId ||
        !workspaceId ||
        activeProject !== projectId ||
        projectContext.data?.workspaceId !== workspaceId ||
        getSelectedWorkspaceId() !== workspaceId
      )
        return;
      setSourceAttachment(value ? { projectId, workspaceId, value } : null);
    },
    [projectId, workspaceId, activeProject, projectContext.data?.workspaceId],
  );
  const attachment =
    sourceAttachment?.projectId === projectId &&
    sourceAttachment?.workspaceId === workspaceId &&
    activeProject === projectId
      ? sourceAttachment.value
      : null;
  const attachFromLibrary =
    libraryCanAttach && libraryProject && workspaceId
      ? (value: StudioAttachment) => {
          if (getSelectedWorkspaceId() !== workspaceId) return;
          setSourceAttachment({ projectId: libraryProject, workspaceId, value });
          void router.navigate({
            to: "/projects/$projectId",
            params: { projectId: libraryProject },
            search: { focus: "director" },
          });
        }
      : null;

  return (
    <div
      className="df-global-shell studio-global-shell"
      data-testid="workstation-shell"
      data-primary-section={projectId ? "project" : inKnowledge ? "knowledge" : "projects"}
      onFocusCapture={({ target }) => {
        if (
          !activeDrawer.current &&
          target instanceof HTMLElement &&
          !target.closest(".studio-settings-drawer")
        ) {
          previousFocus.current = target;
        }
      }}
    >
      <header className="institution-brandbar studio-global-header" ref={header}>
        <Link to="/" search={{}} className="studio-brand" aria-label="DramaForge 机构版">
          <span className="studio-brand-icon" aria-hidden="true">
            <Play size={14} fill="currentColor" />
          </span>
          <strong>DramaForge 机构版</strong>
        </Link>
        <nav className="studio-global-nav" aria-label="全局导航">
          <Link to="/" search={{}} aria-current={!projectId && !inKnowledge ? "page" : undefined}>
            <FolderOpen size={17} aria-hidden="true" /> 项目大厅
          </Link>
          <Link
            to="/knowledge"
            search={projectId ? { project: projectId } : {}}
            aria-current={inKnowledge ? "page" : undefined}
          >
            <Library size={17} aria-hidden="true" /> 文化知识库
          </Link>
        </nav>
        <Button
          ref={settingsTrigger}
          type="button"
          tone="ghost"
          className="studio-settings-trigger"
          aria-haspopup="dialog"
          aria-expanded={drawerOpen}
          onClick={() => {
            launchTrigger.current = settingsTrigger.current;
            setSettings("account");
          }}
        >
          <Settings size={17} aria-hidden="true" /> 设置
        </Button>
      </header>

      <StudioContexts
        key={projectId ?? location.pathname}
        attachment={attachment}
        showAttachment={setStudioAttachment}
      >
        <AttachToProjectDirector.Provider value={attachFromLibrary}>
          {projectContext.isError && projectId && !renewingSession ? (
            <main className="df-page">
              <Card>
                <h1>无法恢复项目工作区</h1>
                <p role="alert">{projectContext.error.message}</p>
                <Link to="/" search={{}}>
                  返回项目大厅
                </Link>
                <Button onClick={() => void projectContext.refetch()}>重试</Button>
              </Card>
            </main>
          ) : canReadProject ? (
            children
          ) : (
            <p className="df-page" role="status">
              正在恢复项目工作区…
            </p>
          )}
        </AttachToProjectDirector.Provider>
      </StudioContexts>

      <Drawer
        open={drawerOpen}
        onClose={() => setSettings()}
        title="设置"
        size="wide"
        testId="global-settings-drawer"
        className="studio-settings-drawer"
        onRestoreFocus={() => {
          const trigger = launchTrigger.current;
          launchTrigger.current = null;
          requestAnimationFrame(() => {
            if (activeDrawer.current) return;
            if (
              trigger?.isConnected &&
              trigger.getClientRects().length > 0 &&
              !trigger.matches(":disabled")
            ) {
              trigger.focus({ preventScroll: true });
            } else if (!(projectId && canReadProject && readProjectSearch(location.search).tool)) {
              settingsTrigger.current?.focus({ preventScroll: true });
            }
          });
        }}
      >
        {routeSettings.settings && !canReadProject && <p role="status">正在核对项目范围…</p>}
        {routeSettings.settings && canReadProject && (
          <Suspense fallback={<p role="status">正在读取设置…</p>}>
            <SettingsContent
              section={routeSettings.settings}
              project={canReadProject ? projectContext.data?.project : undefined}
              projectSettings={routeSettings.settingsProject === true}
              focus={routeSettings.settingsFocus}
              onSelect={setSettings}
              onLogout={() => {
                setSourceAttachment(null);
                void router.navigate({ to: "/", search: {}, replace: true, ignoreBlocker: true });
              }}
            />
          </Suspense>
        )}
      </Drawer>
    </div>
  );
}
