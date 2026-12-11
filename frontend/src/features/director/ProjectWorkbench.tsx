import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Clapperboard, Film, LayoutTemplate, Upload } from "lucide-react";
import { Suspense, useContext, useEffect, useMemo, useRef, useState } from "react";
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
import { queryKeys } from "../../lib/queryKeys";
import { selectEditSession, type ProjectSearch } from "../../lib/workspaceRoutes";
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
import { ProjectScreeningRoom } from "./ProjectScreeningRoom";
import "../../components/workstation/project-shell.css";
import "../../components/workstation/project-shell-visual.css";
import "./project-workbench.css";

type ProjectTool = NonNullable<ProjectSearch["tool"]>;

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
  const [showFilm, setShowFilm] = useState(false);
  const openStoryboard = search.focus === "storyboard";
  const filmOpen = showFilm && !openStoryboard;
  useEffect(() => {
    if (openStoryboard) setShowFilm(false);
  }, [openStoryboard]);
  const [returnToDirector, setReturnToDirector] = useState(false);
  const shots = useQuery({
    queryKey: queryKeys.shot.list(projectId),
    queryFn: () => fetchProjectShots(projectId),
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
  const toolTrigger = useRef<HTMLElement | null>(null);
  const toolSettingsTrigger = useRef<HTMLButtonElement>(null);
  const restoreToolSettingsFocus = useRef(false);
  const toolBar = useRef<HTMLElement | null>(null);
  const activeTool = useRef<ProjectTool | undefined>(tool);
  const lastTool = useRef<ProjectTool | undefined>(tool);
  activeTool.current = tool;
  if (tool) lastTool.current = tool;
  if (!tool || search.settings) restoreToolSettingsFocus.current = Boolean(tool && search.settings);
  const openTool = (next: ProjectTool, patch?: Partial<ProjectSearch>, trigger?: HTMLElement) => {
    const focused = trigger ?? document.activeElement;
    if (!tool && focused instanceof HTMLElement && focused !== document.body) {
      toolTrigger.current = focused;
    }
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
    setReturnToDirector(true);
    closeTool();
  }

  return (
    <section
      aria-label="项目工作台"
      data-testid="project-workspace"
      data-layout={expanded ? "expanded" : "initial"}
      className="project-studio"
    >
      {/* The conversation surface owns the page's single h1; tool drawers use h2. */}
      {!tool && <PageHeader title="项目工作台" className="df-visually-hidden" />}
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
      <div className="project-studio-grid">
        <div className="project-studio-conversation">
          {!expanded && (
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
        </div>
        {/* The inline screening room and a tool drawer never mount together: the
            drawer owns the work surface, so mounting both would duplicate the
            canvas and the shot strip (two live media surfaces, duplicate ids). */}
        {expanded && !tool && (
          <div className="project-studio-right">
            <ProjectScreeningRoom
              projectId={projectId}
              shot={previewShot}
              workbench={preview.data}
              loading={preview.isFetching}
              failed={preview.isError}
              sessionId={search.sessionId}
              selectedArtifactId={search.artifactId}
              mode={filmOpen ? "film" : search.focus === "candidates" ? "candidates" : "storyboard"}
              onModeChange={(mode) => {
                setShowFilm(mode === "film");
                if (mode === "candidates" || search.focus === "candidates" || openStoryboard) {
                  onNavigate({ focus: mode === "candidates" ? "candidates" : undefined });
                }
              }}
              onEdit={() => openTool("editing")}
              onOpenScene={() =>
                openTool("production", {
                  focus: "structure",
                  sceneId: previewShot?.scene_id ?? sceneId,
                })
              }
              onOpenShot={(focus) =>
                openTool("production", {
                  focus,
                  sceneId: previewShot?.scene_id,
                  shotId: previewShot?.id,
                  // Keep the clip the creator came from so 进入剪辑 returns to it.
                  clipId: search.clipId,
                })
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
                  setShowFilm(false);
                  onNavigate({
                    sceneId: next.scene_id,
                    shotId: next.id,
                    episodeId: scenes.data?.find((item) => item.id === next.scene_id)?.episode_id,
                    focus: search.focus === "candidates" ? "candidates" : "director",
                  });
                }}
              />
            )}
          </div>
        )}
      </div>
      <Drawer
        open={Boolean(tool) && !search.settings}
        title={tool ? tools[tool] : "项目工具"}
        size="wide"
        // The conversation rail keeps working beside an open tool: creators edit a shot
        // and ask the director in the same pass, so the drawer never masks the page.
        modal={false}
        onClose={closeTool}
        onOpenComplete={() => {
          if (!restoreToolSettingsFocus.current) return;
          restoreToolSettingsFocus.current = false;
          toolSettingsTrigger.current?.focus({ preventScroll: true });
        }}
        onRestoreFocus={() => {
          if (activeTool.current) return;
          const trigger = toolTrigger.current;
          toolTrigger.current = null;
          requestAnimationFrame(() => {
            if (activeTool.current) return;
            if (returnToDirector) {
              setReturnToDirector(false);
              focusProjectDirector();
              return;
            }
            if (trigger?.isConnected && trigger.getClientRects().length) {
              trigger.focus({ preventScroll: true });
            } else if (lastTool.current) {
              toolBar.current
                ?.querySelector<HTMLElement>(`[data-project-tool="${lastTool.current}"]`)
                ?.focus({ preventScroll: true });
            } else if (
              document.activeElement === null ||
              document.activeElement === document.body
            ) {
              // A URL-opened tool has no remembered trigger; keep tab order sensible
              // by giving the tool bar the focus the closed surface released.
              toolBar.current?.focus({ preventScroll: true });
            }
          });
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
    </section>
  );
}
