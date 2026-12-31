import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Clapperboard, Film, LayoutTemplate, Upload } from "lucide-react";
import {
  Suspense,
  useCallback,
  useContext,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import {
  AttachToProjectDirector,
  StudioModalSurfaceContext,
  StudioSelection,
  StudioSubjectContext,
  type StudioAttachment,
  type StudioSubject,
} from "../../components/workstation/StudioSelection";
import { focusProjectDirector } from "../../components/workstation/projectNavigation";
import { Button, Drawer, PageHeader } from "../../components/ui";
import {
  getSelectedWorkspaceId,
  subscribeSelectedWorkspaceId,
} from "../../lib/navigationPreferences";
import { queryKeys } from "../../lib/queryKeys";
import { selectEditSession, type ProjectSearch } from "../../lib/workspaceRoutes";
import { fetchCurrentUser } from "../access/api";
import { fetchEditSession } from "../editing/api";
import { ProjectToolContent } from "../project/ProjectToolContent";
import { updateProject, type ProjectRead } from "../project/api";
import type { ProjectWorkType } from "../project/projectIntent";
import { uploadSource } from "../project-files/api";
import { fetchScenes } from "../scenes/api";
import { fetchProjectShots, fetchShotWorkbench } from "../shots/api";
import { ShotStrip } from "../shots/ShotStrip";
import { CreativeDirectionPanel } from "../script/CreativeDirectionPanel";
import { fetchScriptWorkspace } from "../script/api";
import {
  ProjectScreeningRoom,
  type ScreeningMode,
  type ScreeningSelection,
} from "./ProjectScreeningRoom";
import "../../components/workstation/project-shell.css";
import "../../components/workstation/project-shell-visual.css";
import "./project-workbench.css";

type ProjectTool = NonNullable<ProjectSearch["tool"]>;
type ScreeningView = ScreeningSelection & { mode?: ScreeningMode };

const emptyScreening: ScreeningView = {};
function readScreeningView(key: string | null): ScreeningView {
  if (!key) return emptyScreening;
  try {
    const view = JSON.parse(sessionStorage.getItem(key) ?? "null") as ScreeningView | null;
    if (!view) return emptyScreening;
    const { mode, candidate, film } = view;
    return {
      mode: mode === "film" || mode === "candidates" || mode === "storyboard" ? mode : undefined,
      candidate:
        typeof candidate?.shotId === "string" && typeof candidate.artifactId === "string"
          ? { shotId: candidate.shotId, artifactId: candidate.artifactId }
          : undefined,
      film:
        typeof film?.sessionId === "string" && typeof film.runId === "string"
          ? { sessionId: film.sessionId, runId: film.runId }
          : undefined,
    };
  } catch {
    return emptyScreening;
  }
}

const tools: Record<ProjectTool, string> = {
  script: "剧本精修",
  materials: "项目资料",
  assets: "素材",
  review: "审片",
  editing: "字幕与剪辑",
  production: "制作进度",
};

const templates = [
  {
    type: "animation_promo",
    label: "宣传片",
    icon: Clapperboard,
    text: "我们来做一部动画宣传片。请先和我确定宣传对象、目标观众、核心卖点和目标时长，再拟定开场、主体与收束。",
  },
  {
    type: "single_comic",
    label: "单集漫剧",
    icon: Film,
    text: "我们来做一集漫剧。请先和我确定主角、故事冲突和单集时长，再讨论开场钩子、转折和结尾。",
  },
  {
    type: "serial_comic",
    label: "连续漫剧",
    icon: LayoutTemplate,
    text: "我们来做多集连续漫剧。请先和我确定主角、系列主线、集数和单集时长，再讨论首集钩子与分集故事。",
  },
] as const;

export type ProjectWorkbenchProps = {
  onResume?: () => void;
  project: ProjectRead;
  search: ProjectSearch;
  onNavigate: (next: Partial<ProjectSearch>, options?: { replace?: boolean }) => void;
};

export function ProjectWorkbench(props: ProjectWorkbenchProps) {
  return <ProjectStudio key={props.project.id} {...props} />;
}

function ProjectStudio({ project, search, onNavigate, onResume }: ProjectWorkbenchProps) {
  const projectId = project.id;
  const client = useQueryClient();
  const showAttachment = useContext(StudioSelection)?.showAttachment;
  const fileInput = useRef<HTMLInputElement>(null);
  const templateSequence = useRef(0);
  const [templateDraft, setTemplateDraft] = useState<{ id: number; text: string } | null>(null);
  const [planReady, setPlanReady] = useState(false);
  const [dragging, setDragging] = useState(false);
  const workspaceId = useSyncExternalStore(subscribeSelectedWorkspaceId, getSelectedWorkspaceId);
  const { data: user } = useQuery({
    queryKey: queryKeys.auth.currentUser(),
    queryFn: fetchCurrentUser,
    retry: false,
  });
  // Store only view mode and opaque selection IDs, not media, URLs or text.
  // All restored IDs must still resolve in the currently authorized read models.
  const screeningKey =
    user && workspaceId === project.workspace_id
      ? JSON.stringify(["df.screening", user.id, workspaceId, projectId])
      : null;
  const savedScreening = useMemo(() => readScreeningView(screeningKey), [screeningKey]);
  const [screening, setScreening] = useState<{ key: string; value: ScreeningView }>();
  const screeningView = screening?.key === screeningKey ? screening.value : savedScreening;
  const updateScreening = useCallback(
    (patch: Partial<ScreeningView>) => {
      if (!screeningKey) return;
      setScreening((current) => ({
        key: screeningKey,
        value: { ...(current?.key === screeningKey ? current.value : savedScreening), ...patch },
      }));
    },
    [savedScreening, screeningKey],
  );
  useLayoutEffect(() => {
    if (!screening || screening.key !== screeningKey) return;
    try {
      sessionStorage.setItem(screening.key, JSON.stringify(screening.value));
    } catch {
      // Current-view selections still work when browser storage is disabled.
    }
  }, [screening, screeningKey]);
  const linkedMode =
    search.focus === "storyboard" || search.focus === "candidates" ? search.focus : undefined;
  const screeningMode = linkedMode ?? screeningView.mode ?? "storyboard";
  const filmOpen = screeningMode === "film";
  const returnToDirector = useRef(false);
  const shots = useQuery({
    queryKey: queryKeys.shot.list(projectId),
    queryFn: () => fetchProjectShots(projectId),
    staleTime: 10_000,
  });
  const scenes = useQuery({
    queryKey: queryKeys.scene.summaries(projectId),
    queryFn: () => fetchScenes(projectId),
  });
  const story = useQuery({
    queryKey: queryKeys.script.workspace(projectId),
    queryFn: () => fetchScriptWorkspace(projectId),
    enabled: (shots.data?.length === 0 && !planReady) || Boolean(search.sessionId),
  });
  // An open edit session binds the project conversation to that session's episode.
  const editSession = useQuery({
    // Share the editing workspace's cache entry so opening a session does not double-read it.
    queryKey: queryKeys.editing.session(projectId, search.sessionId),
    queryFn: () => fetchEditSession(projectId, search.sessionId!),
    enabled: Boolean(search.sessionId) && search.tool !== "editing",
    staleTime: 10_000,
    retry: false,
  });
  const activeEditSession =
    editSession.data?.id === search.sessionId ? editSession.data : undefined;
  const editEpisodeId = activeEditSession?.episode_id ?? undefined;
  const timeline = useMemo(() => {
    const order = new Map(scenes.data?.map((scene, index) => [scene.id, index]));
    return [...(shots.data ?? [])].sort(
      (left, right) =>
        (order.get(left.scene_id) ?? order.size) - (order.get(right.scene_id) ?? order.size),
    );
  }, [scenes.data, shots.data]);
  const selectedShot = timeline.find((shot) => shot.id === search.shotId);
  const sceneId = selectedShot?.scene_id ?? search.sceneId;
  const scene = scenes.data?.find((row) => row.id === sceneId);
  const previewShot = search.shotId
    ? selectedShot
    : (timeline.find((shot) => shot.scene_id === sceneId) ?? timeline[0]);
  const previewShotId = previewShot?.id;
  useLayoutEffect(() => {
    if (search.tool || !linkedMode) return;
    updateScreening({
      mode: linkedMode,
      ...(linkedMode === "candidates" && previewShotId && search.artifactId
        ? { candidate: { shotId: previewShotId, artifactId: search.artifactId } }
        : {}),
    });
  }, [linkedMode, previewShotId, search.artifactId, search.tool, updateScreening]);
  const preview = useQuery({
    queryKey: queryKeys.shot.workbench(projectId, previewShotId),
    queryFn: () => fetchShotWorkbench(projectId, previewShotId!),
    enabled: Boolean(previewShotId) && (!filmOpen || Boolean(search.shotId)),
  });
  const shotDetail =
    preview.data?.shot?.id === selectedShot?.id ? (preview.data?.shot ?? null) : null;

  const refreshShots = () =>
    Promise.all([
      client.invalidateQueries({ queryKey: queryKeys.shot.list(projectId) }),
      client.invalidateQueries({ queryKey: queryKeys.shot.review(projectId) }),
    ]);
  // The scene workspace publishes its own subject (including unsaved design state) to
  // the shell; the workbench owns the scope label, so it merges that dirty flag in.
  const publishedSubject = useContext(StudioSubjectContext);
  const useEditSession = Boolean(
    search.sessionId && (search.tool === "editing" || (!search.shotId && !search.sceneId)),
  );
  const subject = useMemo<StudioSubject>(() => {
    const scopedScene = useEditSession ? undefined : scene;
    const scopedShot = useEditSession ? undefined : selectedShot;
    const wantedShot = useEditSession ? undefined : search.shotId;
    const episode =
      useEditSession && editEpisodeId
        ? story.data?.episodes.find((row) => row.id === editEpisodeId)
        : undefined;
    const label = scopedShot
      ? `第${scopedShot.shot_number}镜${scopedScene?.location_name ? ` · ${scopedScene.location_name}` : ""}`
      : wantedShot
        ? "正在定位镜头"
        : episode
          ? `第 ${episode.episode_number} 集${episode.title ? ` · ${episode.title}` : ""}`
          : scopedScene?.location_name || "项目";
    const episodeId = useEditSession ? editEpisodeId : scopedScene?.episode_id;
    return {
      label,
      context: {
        ...(episodeId && { episode_id: episodeId }),
        selected_refs: [
          ...(scopedScene ? [{ kind: "scene" as const, id: scopedScene.id }] : []),
          ...(wantedShot ? [{ kind: "shot" as const, id: wantedShot }] : []),
        ],
      },
      expectedVersions: {
        ...(scopedScene && { [`scene:${scopedScene.id}`]: scopedScene.version }),
        ...(!useEditSession && shotDetail && { [`shot:${shotDetail.id}`]: shotDetail.version }),
      },
      pending: useEditSession
        ? !activeEditSession
        : Boolean(wantedShot && !shotDetail) || Boolean(sceneId && !wantedShot && !scene),
      unsavedShot:
        Boolean(publishedSubject?.unsavedShot) &&
        Boolean(wantedShot) &&
        Boolean(
          publishedSubject?.context.selected_refs?.some(
            (ref) => ref.kind === "shot" && ref.id === wantedShot,
          ),
        ),
    };
  }, [
    editEpisodeId,
    publishedSubject,
    scene,
    sceneId,
    search.shotId,
    useEditSession,
    activeEditSession,
    selectedShot,
    shotDetail,
    story.data,
  ]);
  const chooseTemplate = useMutation({
    mutationFn: async ({ type, text }: { type: ProjectWorkType; text: string }) => {
      if (type !== project.work_type) {
        const updated = await updateProject(
          projectId,
          { work_type: type, expected_version: project.version },
          project.workspace_id,
        );
        client.setQueryData<ProjectRead>(queryKeys.project.detail(projectId), (current) =>
          current && current.version > updated.version ? current : updated,
        );
        void client.invalidateQueries({
          queryKey: queryKeys.workspace.projects(project.workspace_id),
        });
        void client.invalidateQueries({ queryKey: queryKeys.project.workspaceContext(projectId) });
      }
      return text;
    },
    onSuccess: (text) => setTemplateDraft({ id: ++templateSequence.current, text }),
  });
  const referenceUpload = useMutation({
    mutationFn: (files: File[]) =>
      Promise.allSettled(
        files.map((file) =>
          uploadSource(projectId, {
            filename: file.name,
            data: file,
            requestKey: crypto.randomUUID(),
            allowAi: true,
            workspaceId: project.workspace_id,
          }),
        ),
      ),
    onSuccess: async () => {
      await Promise.all([
        client.invalidateQueries({ queryKey: queryKeys.source.root(projectId) }),
        client.invalidateQueries({
          queryKey: ["library", project.workspace_id, "project", projectId],
        }),
      ]);
    },
  });
  const uploadResults = referenceUpload.data ?? [];
  const uploaded = uploadResults.filter((result) => result.status === "fulfilled").length;
  const uploadFailures = uploadResults.filter((result) => result.status === "rejected");
  const expanded =
    planReady ||
    Boolean(
      shots.data?.length ||
      scenes.data?.length ||
      story.data?.document ||
      story.data?.episodes.length,
    );
  const tool = search.tool;
  const showTool = Boolean(tool) && !search.settings;
  const toolTrigger = useRef<HTMLElement | null>(null);
  const toolSettingsTrigger = useRef<HTMLButtonElement>(null);
  const restoreToolSettingsFocus = useRef(false);
  const toolBar = useRef<HTMLElement | null>(null);
  const workSurface = useRef<HTMLDivElement>(null);
  const priorTool = useRef(tool);
  if (!tool || search.settings) restoreToolSettingsFocus.current = Boolean(tool && search.settings);
  useLayoutEffect(() => {
    const previous = priorTool.current;
    priorTool.current = tool;
    if (tool || !previous) return;
    const trigger = toolTrigger.current;
    toolTrigger.current = null;
    if (returnToDirector.current) {
      returnToDirector.current = false;
      focusProjectDirector();
      return;
    }
    // The preview is remounted after the tool closes. Restore its logical opener
    // (not the detached DOM node); the left rail's opener stays mounted.
    const previewTrigger = trigger?.dataset.screeningOpener;
    const opener = trigger?.isConnected
      ? trigger
      : [
          ...(workSurface.current?.querySelectorAll<HTMLElement>("[data-screening-opener]") ?? []),
        ].find((button) => button.dataset.screeningOpener === previewTrigger);
    const fallback = toolBar.current?.querySelector<HTMLElement>(
      `[data-project-tool="${previous}"]`,
    );
    (opener ?? fallback)?.focus();
  }, [tool]);
  const openTool = (next: ProjectTool, patch?: Partial<ProjectSearch>, trigger?: HTMLElement) => {
    if (trigger) toolTrigger.current = trigger;
    onNavigate({
      tool: next,
      focus: undefined,
      artifactId: undefined,
      clipId: undefined,
      ...patch,
    });
  };
  const closeTool = () => onNavigate({ tool: undefined, focus: undefined });
  function attachToDirector(value: StudioAttachment) {
    showAttachment?.(value);
    returnToDirector.current = true;
    closeTool();
  }

  return (
    <section
      aria-label="项目工作台"
      data-testid="project-workspace"
      data-layout={expanded ? "expanded" : "initial"}
      className="project-studio"
    >
      {/* An open center tool supplies the primary heading of the current work surface. */}
      {!showTool && (expanded || tool) && (
        <PageHeader title="项目工作台" className="df-visually-hidden" />
      )}
      <div className="project-studio-grid">
        <nav aria-label="项目工具" className="project-studio-tools" ref={toolBar}>
          {(Object.entries(tools) as [ProjectTool, string][]).map(([value, label]) => (
            <Button
              key={value}
              type="button"
              tone="ghost"
              aria-pressed={tool === value}
              data-project-tool={value}
              onClick={(event) => openTool(value, undefined, event.currentTarget)}
            >
              {label}
            </Button>
          ))}
          {onResume && (
            <Button type="button" tone="ghost" onClick={onResume}>
              继续上次工作
            </Button>
          )}
        </nav>
        <div className="project-studio-work" ref={workSurface}>
          {!expanded && !tool && (
            <div className="project-studio-start" aria-label="开始创作">
              <h1>{project.name}</h1>
              <div className="project-studio-templates" role="group" aria-label="创作模板">
                {templates.map(({ type, label, icon: Icon, text }) => (
                  <Button
                    key={type}
                    type="button"
                    aria-pressed={project.work_type === type}
                    disabled={chooseTemplate.isPending}
                    onClick={() => chooseTemplate.mutate({ type, text })}
                  >
                    <Icon size={20} aria-hidden="true" />
                    {label}
                  </Button>
                ))}
              </div>
              {chooseTemplate.error && <p role="alert">{chooseTemplate.error.message}</p>}
            </div>
          )}
          {/* Only one live media work surface; the observation above survives its unmount. */}
          {expanded && !tool && (
            <div className="project-studio-preview">
              <ProjectScreeningRoom
                projectId={projectId}
                shot={previewShot}
                workbench={preview.data}
                loading={preview.isFetching}
                failed={preview.isError}
                sessionId={search.sessionId}
                selection={screeningView}
                onSelect={(selection) => updateScreening(selection)}
                mode={screeningMode}
                onModeChange={(mode) => {
                  updateScreening({ mode });
                  if (mode === "candidates" || linkedMode) {
                    onNavigate({
                      focus: mode === "candidates" ? "candidates" : undefined,
                      artifactId: undefined,
                    });
                  }
                }}
                onEdit={(trigger, sessionId) =>
                  openTool("editing", sessionId ? { sessionId } : undefined, trigger)
                }
                onOpenScene={(trigger) =>
                  openTool(
                    "production",
                    {
                      focus: "structure",
                      sceneId: previewShot?.scene_id ?? sceneId,
                    },
                    trigger,
                  )
                }
                onOpenShot={(focus, trigger) =>
                  openTool(
                    "production",
                    {
                      focus,
                      sceneId: previewShot?.scene_id,
                      shotId: previewShot?.id,
                      // Keep the clip the creator came from so 返回剪辑 returns to it.
                      clipId: search.clipId,
                    },
                    trigger,
                  )
                }
                onFormalChange={refreshShots}
                onSelectSession={(sessionId) => onNavigate(selectEditSession(sessionId))}
              />
              {shots.isError && <p role="alert">镜头列表加载失败。</p>}
              {timeline.length > 0 && (
                <ShotStrip
                  projectId={projectId}
                  shots={timeline}
                  selectedShotId={search.shotId ?? null}
                  label="镜头时间轴"
                  showProgress
                  onSelectShot={(shotId) => {
                    const next = shots.data?.find((item) => item.id === shotId);
                    if (!next) return;
                    if (screeningMode === "film") updateScreening({ mode: "storyboard" });
                    onNavigate({
                      sceneId: next.scene_id,
                      shotId: next.id,
                      artifactId: undefined,
                      episodeId: scenes.data?.find((item) => item.id === next.scene_id)?.episode_id,
                      focus: screeningMode === "candidates" ? "candidates" : "director",
                    });
                  }}
                />
              )}
            </div>
          )}
          {!tool && (
            <div
              className="project-studio-drop"
              data-dragging={dragging}
              onDragOver={(event) => {
                if (!event.dataTransfer.types.includes("Files")) return;
                event.preventDefault();
                event.dataTransfer.dropEffect = "copy";
                setDragging(true);
              }}
              onDragLeave={(event) => {
                if (!event.currentTarget.contains(event.relatedTarget as Node | null))
                  setDragging(false);
              }}
              onDrop={(event) => {
                if (!event.dataTransfer.types.includes("Files")) return;
                event.preventDefault();
                setDragging(false);
                if (!referenceUpload.isPending && event.dataTransfer.files.length) {
                  referenceUpload.mutate(Array.from(event.dataTransfer.files));
                }
              }}
            >
              <input
                ref={fileInput}
                hidden
                type="file"
                multiple
                onChange={(event) => {
                  const files = Array.from(event.currentTarget.files ?? []);
                  if (files.length) referenceUpload.mutate(files);
                  event.currentTarget.value = "";
                }}
              />
              <Button
                type="button"
                tone="ghost"
                disabled={referenceUpload.isPending}
                onClick={() => fileInput.current?.click()}
              >
                <Upload size={17} aria-hidden="true" />
                上传参考资料
              </Button>
              <small>也可拖放文件到此处</small>
              {referenceUpload.isPending && <span role="status">正在上传…</span>}
              {uploaded > 0 && <span role="status">已上传 {uploaded} 个文件</span>}
              {uploadFailures.map((result, index) => (
                <span role="alert" key={index}>
                  {result.reason instanceof Error ? result.reason.message : "文件上传失败。"}
                </span>
              ))}
            </div>
          )}
          <Drawer
            open={showTool}
            title={tool ? tools[tool] : "项目工具"}
            className="project-studio-tool-drawer"
            testId="project-tool-drawer"
            inPlace
            onClose={closeTool}
            onOpenComplete={() => {
              if (restoreToolSettingsFocus.current) {
                restoreToolSettingsFocus.current = false;
                toolSettingsTrigger.current?.focus();
                return;
              }
              workSurface.current?.querySelector<HTMLButtonElement>(".ant-drawer-close")?.focus();
            }}
          >
            {tool && (
              <AttachToProjectDirector.Provider value={showAttachment ? attachToDirector : null}>
                <Button
                  ref={toolSettingsTrigger}
                  type="button"
                  tone="ghost"
                  onClick={() => onNavigate({ settings: "account", settingsProject: undefined })}
                >
                  打开全局设置
                </Button>
                <Suspense fallback={<p role="status">正在打开项目工具…</p>}>
                  <StudioModalSurfaceContext.Provider value>
                    <ProjectToolContent project={project} search={search} onNavigate={onNavigate} />
                  </StudioModalSurfaceContext.Provider>
                </Suspense>
              </AttachToProjectDirector.Provider>
            )}
          </Drawer>
        </div>
        <div className="project-studio-conversation">
          {search.shotId || search.sceneId ? (
            <div className="project-studio-back">
              <Button
                type="button"
                tone="ghost"
                onClick={() =>
                  onNavigate({
                    sceneId: undefined,
                    shotId: undefined,
                    episodeId: undefined,
                    focus: "director",
                  })
                }
              >
                返回项目讨论
              </Button>
              {((search.shotId && shots.isSuccess && !selectedShot) || preview.isError) && (
                <span role="status">无法读取所选镜头。</span>
              )}
            </div>
          ) : null}
          <StudioSubjectContext.Provider value={subject}>
            <CreativeDirectionPanel
              projectId={projectId}
              projectWorkspaceId={project.workspace_id}
              shotScope={
                !useEditSession && shotDetail
                  ? {
                      shot: shotDetail,
                      // Unsaved design edits must block send and apply, so the scope
                      // reports the state the scene workspace published.
                      dirty: Boolean(subject.unsavedShot),
                      onApplied: () => {
                        void refreshShots();
                        void preview.refetch();
                        // The scene workspace holds the shot the editor is bound to; it
                        // must re-read so a later conflict is detected, not silently kept.
                        if (sceneId)
                          void client.invalidateQueries({
                            queryKey: queryKeys.scene.workspace(projectId, sceneId),
                          });
                      },
                    }
                  : null
              }
              onOpenModelSettings={() => onNavigate({ settings: "models", settingsProject: true })}
              focusOnAttachment={!tool && search.focus === "director"}
              onPlanReadyChange={setPlanReady}
              templateDraft={templateDraft}
            />
          </StudioSubjectContext.Provider>
        </div>
      </div>
    </section>
  );
}
