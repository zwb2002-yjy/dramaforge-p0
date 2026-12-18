import { ExecutionBindingSelect } from "../../components/provider/ExecutionBindingSelect";
import { EgressSummary } from "../../components/EgressSummary";
import {
  PageHeader,
  Disclosure,
  Button,
  Checkbox,
  Field,
  Input,
  Select,
  Textarea,
  MetadataList,
  SectionHeader,
  Card,
  Alert,
  Form,
} from "../../components/ui";
import { EditingPreviewWorkspace } from "./EditingPreviewWorkspace";
import { AudioArtifactPicker } from "./AudioArtifactPicker";
import { EditingDeliverables } from "./EditingDeliverables";
import { SeriesDeliveryPanel } from "./SeriesDeliveryPanel";
import "./editing-recovery.css";
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type RefObject,
} from "react";
import { SetStudioSubject } from "../../components/workstation/StudioSelection";

import { useEditingDirector } from "./useEditingDirector";
import { ProjectDirectorAction } from "../../components/workstation/ProjectDirectorAction";
import { focusProjectDirector } from "../../components/workstation/projectNavigation";
import { useFinalFilmExport } from "./useFinalFilmExport";
import {
  useTimelineDraft,
  type TimelineSaveInput,
  type EditableClip,
  type EditableMetadata,
} from "./useTimelineDraft";
import { fetchScriptWorkspace } from "../script/api";
import { EditingSessionPicker } from "./EditingSessionPicker";
import { EditingClipSource } from "./EditingClipSource";
import { PublicCutPicker } from "./PublicCutPicker";
import { ProjectAssetCutPicker } from "./ProjectAssetCutPicker";
import {
  assetCutMedia,
  formalClipSource,
  isAssetSource,
  publicCutUrl,
  publicSourceKey,
  publicVisualKind,
  type CutSourceSelection,
  type PublicVisualKinds,
} from "./cutSource";
import { EditingSourceInventory } from "./EditingSourceInventory";
import { editingClipLabel } from "./clipPresentation";
import { timelineCopy as copy } from "./timelineCopy";
import { queryKeys } from "../../lib/queryKeys";
import { ApiError } from "../../lib/api";
import { fetchOpenCutManifest, type OpenCutManifestRead } from "./api";
import type { components } from "../../shared/api/generated";
import {
  createEditSession,
  exportEditSession,
  fetchEditAssetSources,
  fetchEditSession,
  saveEditTimeline,
  type EditExportRead,
} from "./api";

const EDITING_OPERATION_LABELS: Record<string, string> = {
  reorder_clips: "调整片段顺序",
  set_clip_duration: "调整片段时长",
  set_clip_subtitle: "修改字幕",
};

type EditingWorkspaceProps = {
  projectId: string;
  workType?: string | null;
  projectScopeUnavailable?: boolean;
  /** Exact persisted EditSession identity from the route search. */
  sessionId?: string;
  clipId?: string;
  onSelectedClipChange?: (clipId: string) => void;
  onDirtyStateChange?: (dirty: boolean) => void;
  saveActionRef?: RefObject<HTMLButtonElement>;
  onOpenShot?: (sceneId: string, shotId: string, clipId: string) => void;
  /** The route owns URL identity and navigates after explicit creation. */
  onSessionCreated?: (sessionId: string) => void;
  onSessionSelected?: (sessionId: string) => void;
};

type JsonValue = components["schemas"]["JsonValue"];
function clipsByTrack(manifest: OpenCutManifestRead | undefined) {
  return (manifest?.tracks ?? []).flatMap((track) =>
    track.clips.map((clip) => ({ track: track.name, clip })),
  );
}

function videoClips(manifest: OpenCutManifestRead | undefined) {
  return clipsByTrack(manifest).filter(({ clip }) => clip.track_kind === "video");
}

function isJsonObject(value: unknown): value is Record<string, JsonValue> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function clipDuration(clip: EditableClip): string {
  const value = clip.duration_seconds;
  return typeof value === "number" || typeof value === "string" ? String(value) : "";
}

function clipValue(clip: EditableClip, key: string): string {
  const value = clip[key];
  return value === undefined || value === null ? "—" : String(value);
}

function editableValue(clip: EditableClip, key: string, fallback = ""): string {
  const value = clip[key];
  return value === undefined || value === null ? fallback : String(value);
}

function metadataValue(metadata: EditableMetadata, key: string, fallback = ""): string {
  const value = metadata[key];
  return value === undefined || value === null ? fallback : String(value);
}

function transitionKind(clip: EditableClip): "cut" | "crossfade" {
  const value = clip.transition;
  if (typeof value === "string" && value.toLowerCase() === "crossfade") return "crossfade";
  if (isJsonObject(value) && String(value.kind ?? value.type ?? "").toLowerCase() === "crossfade") {
    return "crossfade";
  }
  return "cut";
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function formatJson(value: unknown): string {
  return JSON.stringify(value, null, 2);
}

/**
 * Short human reference for a server identity.
 *
 * Raw UUIDs and hashes are development/diagnostic facts: the creative surface
 * shows a short reference and keeps the full identifier in the collapsed
 * diagnostics block below it.
 */
function shortReference(value: unknown): string {
  const text = typeof value === "string" ? value : String(value ?? "");
  return text ? text.slice(0, 8) : "—";
}

function isSessionVersion(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value) && value >= 1;
}

const EDIT_SESSION_STATUS_LABEL: Record<string, string> = {
  draft: "草稿",
  active: "编辑中",
  archived: "已归档",
};

/**
 * Editing workspace over the persisted EditingAdapter session.
 *
 * Without a sessionId this remains the existing read-only formal OpenCut
 * manifest preview. A session is created only by an explicit button click;
 * after that, all editing state comes from the exact persisted session query.
 */
export function EditingWorkspace({
  projectId,
  workType,
  projectScopeUnavailable = false,
  sessionId,
  clipId,
  onSelectedClipChange,
  onDirtyStateChange,
  saveActionRef,
  onOpenShot,
  onSessionCreated,
  onSessionSelected,
}: EditingWorkspaceProps) {
  const queryClient = useQueryClient();
  const localSaveButton = useRef<HTMLButtonElement>(null);
  const saveButton = saveActionRef ?? localSaveButton;
  const [feedback, setFeedback] = useState<string | null>(null);
  const [selectedClipId, setSelectedClipId] = useState<string | null>(clipId ?? null);
  const [exported, setExported] = useState<EditExportRead | null>(null);
  const hasSession = Boolean(sessionId);
  const manifest = useQuery({
    queryKey: queryKeys.production.opencutManifest(projectId),
    queryFn: () => fetchOpenCutManifest(projectId),
    enabled: Boolean(projectId) && !hasSession,
  });
  const [scopeChoice, setScopeChoice] = useState("");
  const episodic = workType === "serial_comic" || workType === "single_comic";
  const script = useQuery({
    queryKey: queryKeys.script.workspace(projectId),
    queryFn: () => fetchScriptWorkspace(projectId),
    enabled: episodic,
    retry: false,
  });
  const episodes = script.data?.episodes ?? [];
  const episode =
    workType === "single_comic" && episodes.length === 1
      ? episodes[0]
      : episodes.find((item) => item.id === scopeChoice);
  const scopeReady =
    !projectScopeUnavailable &&
    (!episodic || Boolean(episode) || (workType === "serial_comic" && scopeChoice === "project"));
  const persistedSession = useQuery({
    queryKey: queryKeys.editing.session(projectId, sessionId),
    queryFn: () => fetchEditSession(projectId, sessionId!),
    enabled: Boolean(projectId) && hasSession,
  });
  const selectedSession =
    persistedSession.data?.id === sessionId ? persistedSession.data : undefined;
  const episodeId = hasSession ? selectedSession?.episode_id : episode?.id;
  const contextEpisode = episodes.find((item) => item.id === episodeId);
  const episodeLabel = contextEpisode
    ? `第 ${contextEpisode.episode_number} 集${contextEpisode.title ? ` · ${contextEpisode.title}` : ""}`
    : selectedSession?.name;
  const showSubject = useContext(SetStudioSubject);
  useLayoutEffect(() => {
    if (!showSubject) return;
    if (episodeId) {
      showSubject({ label: episodeLabel || "当前分集", context: { episode_id: episodeId } });
    } else if (selectedSession || (!hasSession && scopeReady)) {
      showSubject({ label: "项目剪辑", context: {} });
    } else if (hasSession) {
      showSubject({ label: "剪辑范围待读取", context: {}, pending: true });
    }
    return () => showSubject(null);
  }, [showSubject, episodeId, episodeLabel, selectedSession, hasSession, scopeReady]);
  const currentSessionVersion = persistedSession.data?.version;
  const [publicPickerOpen, setPublicPickerOpen] = useState(false);
  const [publicDraftKinds, setPublicDraftKinds] = useState<PublicVisualKinds>(() => new Map());
  const [projectPickerOpen, setProjectPickerOpen] = useState(false);
  const projectAssets = useInfiniteQuery({
    queryKey: queryKeys.editing.assetSources(projectId),
    queryFn: ({ pageParam, signal }) => fetchEditAssetSources(projectId, pageParam, signal),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor ?? undefined,
    enabled: hasSession && projectPickerOpen,
    retry: false,
  });
  const assetMembers = useMemo(
    () => projectAssets.data?.pages.flatMap((page) => page.items) ?? [],
    [projectAssets.data],
  );
  const projectSources = useMemo(
    () => new Map(assetMembers.map((member) => [member.asset_version_reference_id, member])),
    [assetMembers],
  );
  const [directorSuggestionOpen, setDirectorSuggestionOpen] = useState(false);
  const timeline = useTimelineDraft(projectId, sessionId, persistedSession.data);
  const { draft, baseline, dirty, updateClipField, updateTimelineMetadata } = timeline;
  const inspectorClips = draft?.clips.map((clip, index) => {
    const isProjectAsset = isAssetSource(clip, "source");
    const isPublic = Boolean(publicSourceKey(clip.source));
    const visual = assetCutMedia(projectId, sessionId, clip, "source", projectSources);
    return {
      clip,
      media: {
        isProjectAsset,
        label: `${isProjectAsset || isPublic ? "片段" : "镜头"} ${index + 1}`,
        still:
          visual?.kind === "image" ||
          (isPublic && publicVisualKind(clip, publicDraftKinds) !== "video"),
        canRetainSourceAudio:
          isProjectAsset &&
          isJsonObject(clip.source) &&
          typeof clip.source.asset_version_reference_id === "string" &&
          visual?.kind === "video",
        audio: assetCutMedia(projectId, sessionId, clip, "audio_source", projectSources),
      },
    };
  });
  useEffect(() => onDirtyStateChange?.(dirty), [dirty, onDirtyStateChange]);
  const clipIndex = Math.max(
    0,
    draft?.clips.findIndex((clip) => String(clip.id ?? "") === selectedClipId) ?? -1,
  );
  const selectClip = (index: number) => {
    const clip = draft?.clips[index];
    if (clip) {
      const id = String(clip.id ?? index);
      setSelectedClipId(id);
      onSelectedClipChange?.(id);
    }
  };

  function applyPickedSource(selection: CutSourceSelection) {
    const publicKey = publicSourceKey(selection.source);
    const kind = selection.mediaKind;
    if (publicKey && kind !== "audio") {
      setPublicDraftKinds((current) =>
        current.get(publicKey) === kind ? current : new Map(current).set(publicKey, kind),
      );
    }
    const id = timeline.applyCutSource(selection, String(draft?.clips[clipIndex]?.id ?? ""));
    setSelectedClipId(id);
    onSelectedClipChange?.(id);
    setExported(null);
    setFeedback("已更新剪辑草稿，请保存时间线。");
  }

  const {
    filmHistory,
    displayedFilm,
    selectHistoryRun,
    preparationPreview,
    voiceChoice,
    changeVoice,
    selectedKeys,
    setSelectedKeys,
    exportFilm: runFinalFilmExport,
    pending: finalFilmPending,
    error: finalFilmError,
  } = useFinalFilmExport({
    projectId,
    sessionId,
    version: currentSessionVersion,
    dirty,
  });

  useEffect(() => {
    setFeedback(null);
    setExported(null);
  }, [projectId, sessionId]);
  useEffect(() => setSelectedClipId(clipId ?? null), [projectId, sessionId, clipId]);

  const {
    suggestionPreview,
    suggestionIsStale,
    suggestionError,
    repairRouting,
    repairError,
    selectedSuggestionOps,
    setSelectedSuggestionOps,
    suggestionPending,
    rejectionPending,
    repairPending,
    submitSuggestion,
    submitRepairRouting,
    rejectSuggestion,
    clearAfterSave,
  } = useEditingDirector({
    projectId,
    sessionId,
    session: persistedSession.data,
    onFeedback: setFeedback,
  });

  const create = useMutation({
    mutationFn: () => {
      if (!scopeReady) throw new Error("请选择剪辑范围。");
      return createEditSession(
        projectId,
        episode
          ? `第 ${episode.episode_number} 集 · ${episode.title || "分集剪辑"}`
          : workType === "serial_comic"
            ? "整剧汇编"
            : undefined,
        episode?.id,
      );
    },
    onSuccess: (created) => {
      setFeedback(null);
      void queryClient.invalidateQueries({ queryKey: queryKeys.editing.sessions(projectId) });
      onSessionCreated?.(created.id);
    },
    onError: (error: unknown) => {
      setFeedback(`创建 EditSession 失败：${errorMessage(error)}`);
    },
  });

  const save = useMutation({
    mutationFn: (input: TimelineSaveInput) =>
      saveEditTimeline(input.projectId, input.sessionId, input.timeline, input.expectedVersion),
    onSuccess: (saved, input) => {
      void queryClient.invalidateQueries({
        queryKey: queryKeys.editing.episodeDeliveries(projectId),
      });
      if (!timeline.acceptSaved(saved, input)) return;
      setFeedback("时间线已保存。");
      setExported(null);
      clearAfterSave();
      queryClient.setQueryData(queryKeys.editing.session(projectId, sessionId), saved);
      void queryClient.invalidateQueries({ queryKey: queryKeys.editing.sessions(projectId) });
    },
    onError: (error: unknown, input: TimelineSaveInput) => {
      if (!timeline.isCurrentSave(input)) return;
      // Keep draft/baseline untouched so failed saves leave the editor dirty.
      setFeedback(
        error instanceof ApiError && error.status === 409
          ? "保存时间线失败：服务器时间线已更新；本地未保存草稿已保留。请重新加载后手动合并，再次保存。"
          : `保存时间线失败：${errorMessage(error)}`,
      );
    },
  });

  function submitSave() {
    if (save.isPending) return;
    try {
      save.mutate(timeline.captureSave());
    } catch (error: unknown) {
      setFeedback(`保存时间线失败：${errorMessage(error)}`);
    }
  }

  const exportMutation = useMutation({
    mutationFn: () => {
      if (!sessionId) throw new Error("请先创建或选择剪辑会话");
      return exportEditSession(projectId, sessionId);
    },
    onSuccess: (result) => {
      setExported(result);
      setFeedback(null);
    },
    onError: (error: unknown) => {
      setFeedback(`导出时间线失败：${errorMessage(error)}`);
    },
  });

  function moveClip(index: number, offset: -1 | 1) {
    timeline.moveClip(index, offset);
    setFeedback(null);
    setExported(null);
  }

  function applySuggestionToDraft(operationIndices: number[] | null) {
    if (!suggestionPreview || !draft || suggestionIsStale || rejectionPending) return;
    const operations = suggestionPreview.suggestion.plan.operations;
    const indices = operationIndices ?? operations.map((_operation, index) => index);
    if (indices.length === 0) {
      setFeedback("请先选择至少一条剪辑操作。");
      return;
    }

    const failure = timeline.applySuggestion(
      indices.map((index) => operations[index]).filter((op) => op !== undefined),
      suggestionPreview.suggestion.base_session_version,
    );
    if (failure) {
      setFeedback(failure);
      return;
    }
    setFeedback("建议已应用到时间线草稿；请检查后显式保存。");
    setExported(null);
  }

  function updateClipDuration(index: number, value: string) {
    const parsed = Number(value);
    if (!Number.isFinite(parsed) || parsed < 0) return;
    timeline.updateClipField(index, "duration_seconds", parsed);
    setFeedback(null);
    setExported(null);
  }

  if (hasSession) {
    return (
      <div
        className="qc-project-page editing-workspace"
        data-testid="editing-workspace"
        data-session-id={sessionId}
      >
        <PageHeader
          title="剪辑成片"
          actions={
            draft &&
            baseline && (
              <div className="editing-session-actions">
                <span className="editing-save-status">
                  {persistedSession.data?.episode_id ? `${persistedSession.data.name} · ` : ""}
                  {draft.clips.length} 个片段 · v{timeline.baselineVersion} ·{" "}
                  {dirty ? "未保存" : "已保存"}
                </span>
                <Button
                  type="button"
                  tone={dirty ? "primary" : "default"}
                  data-testid="save-edit-timeline"
                  ref={saveButton}
                  onClick={submitSave}
                  disabled={!dirty || save.isPending}
                >
                  {save.isPending ? "保存中…" : "保存时间线"}
                </Button>
                <Button
                  type="button"
                  tone={dirty ? "default" : "primary"}
                  data-testid="export-final-film"
                  onClick={() => void runFinalFilmExport()}
                  disabled={
                    dirty || !draft.clips.length || finalFilmPending !== null || save.isPending
                  }
                >
                  {finalFilmPending === "prepare"
                    ? "准备素材…"
                    : finalFilmPending === "tail"
                      ? "等待成片任务…"
                      : finalFilmPending === "render"
                        ? "正在生成成片…"
                        : "导出成片 MP4"}
                </Button>
              </div>
            )
          }
        />
        {preparationPreview && (
          <Card>
            <SectionHeader title="成片素材确认" />
            <p>
              复用 {preparationPreview.reuse.length} 项素材或任务，最多发送{" "}
              {preparationPreview.max_external_model_operations} 次外部模型请求。
            </p>
            {preparationPreview.blockers.map((code) => (
              <Alert key={code} type="warning" description={`成片准备受阻（${code}）`} />
            ))}
            {preparationPreview.operations.map((op) => (
              <div key={op.operation_key}>
                <Field>
                  <Checkbox
                    checked={selectedKeys.includes(op.operation_key)}
                    disabled={Boolean(finalFilmPending)}
                    onChange={(event) =>
                      setSelectedKeys((keys) =>
                        event.target.checked
                          ? [...keys, op.operation_key]
                          : keys.filter((key) => key !== op.operation_key),
                      )
                    }
                  />
                  {
                    (
                      {
                        voice: "配音",
                        subtitle: "字幕",
                        composite: "合成",
                        video_drift_review: "视频检查",
                        continuity_review: "连续性检查",
                      } as Record<string, string>
                    )[op.kind]
                  }{" "}
                  · 镜头 {op.shot_number}
                  {op.requires_provider
                    ? ` · 外部模型 ${String(op.model_identity?.model_id ?? "")}`
                    : " · 本地处理"}
                  {op.dialogue && <span>「{op.dialogue}」</span>}
                </Field>
                {op.egress && <EgressSummary egress={op.egress} />}
              </div>
            ))}
            <Button
              type="button"
              disabled={
                Boolean(finalFilmPending) ||
                preparationPreview.blockers.length > 0 ||
                selectedKeys.length !== preparationPreview.operations.length
              }
              onClick={() => void runFinalFilmExport(true)}
            >
              确认所选操作并导出
            </Button>
          </Card>
        )}
        {persistedSession.isLoading && (
          <p className="muted" data-testid="editing-session-loading">
            正在读取剪辑会话…
          </p>
        )}
        {persistedSession.isError && (
          <Alert
            data-testid="editing-session-error"
            role="note"
            type="error"
            showIcon
            description={<>无法读取剪辑会话，请刷新页面重试。</>}
          />
        )}

        {persistedSession.data && draft && baseline && (
          <>
            <div className="editing-cut-layout">
              <EditingPreviewWorkspace
                key={`${projectId}:${sessionId}`}
                projectId={projectId}
                sessionId={sessionId!}
                baselineVersion={timeline.baselineVersion!}
                draft={draft}
                dirty={dirty}
                projectSources={projectSources}
                publicDraftKinds={publicDraftKinds}
                selectedIndex={clipIndex}
                onSelectClip={selectClip}
                onUpdateClip={(index, clip) => {
                  timeline.replaceClip(index, clip);
                  setFeedback(null);
                  setExported(null);
                }}
                onReorder={(from, to) => {
                  timeline.reorderClip(from, to);
                  setFeedback(null);
                  setExported(null);
                }}
              />
              <div className="editing-cut-controls">
                <section className="editing-session-editor" data-testid="edit-session-editor">
                  <header>
                    <h2>{copy.inspector}</h2>
                    {dirty && (
                      <span data-testid="edit-session-dirty" role="status">
                        有未保存修改
                      </span>
                    )}
                  </header>
                  <Disclosure
                    title="选用本项目素材"
                    compact
                    lazy
                    open={projectPickerOpen}
                    onOpenChange={setProjectPickerOpen}
                  >
                    {projectPickerOpen && (
                      <ProjectAssetCutPicker
                        key={sessionId}
                        items={assetMembers}
                        loading={projectAssets.isFetching && !projectAssets.isFetchingNextPage}
                        unavailable={projectAssets.isError && !projectAssets.data}
                        onRetry={() => void projectAssets.refetch()}
                        nextPage={
                          projectAssets.hasNextPage
                            ? {
                                loading: projectAssets.isFetchingNextPage,
                                failed: projectAssets.isFetchNextPageError,
                                load: () => void projectAssets.fetchNextPage(),
                              }
                            : undefined
                        }
                        clip={draft.clips[clipIndex]}
                        onUse={(selection) => {
                          applyPickedSource(selection);
                          setProjectPickerOpen(false);
                        }}
                      />
                    )}
                  </Disclosure>
                  <Disclosure
                    title="选用公共素材"
                    compact
                    lazy
                    open={publicPickerOpen}
                    onOpenChange={setPublicPickerOpen}
                  >
                    {publicPickerOpen && (
                      <PublicCutPicker
                        key={sessionId}
                        projectId={projectId}
                        clip={draft.clips[clipIndex]}
                        onUse={(selection) => {
                          applyPickedSource(selection);
                          setPublicPickerOpen(false);
                        }}
                      />
                    )}
                  </Disclosure>
                  {draft.clips[clipIndex] && formalClipSource(draft.clips[clipIndex]) && (
                    <EditingClipSource
                      key={`${projectId}:${sessionId}:${String(draft.clips[clipIndex].id)}`}
                      projectId={projectId}
                      sessionId={sessionId!}
                      clip={draft.clips[clipIndex]}
                      onOpenShot={onOpenShot}
                      onReplaced={() => saveButton.current?.focus()}
                      onReplace={(replacement) => {
                        timeline.replaceClip(clipIndex, replacement);
                        setFeedback(copy.sourceReplaced);
                        setExported(null);
                      }}
                    />
                  )}
                  {draft.clips.length === 0 ? (
                    <p className="muted" data-testid="edit-session-no-clips">
                      选用本项目已采用的图片或视频，添加第一个片段。
                    </p>
                  ) : (
                    <ol>
                      {inspectorClips?.map(({ clip, media }, index) => (
                        <Form
                          component="li"
                          layout="vertical"
                          key={`${clipValue(clip, "id")}-${index}`}
                          data-testid="edit-session-clip"
                          data-selected={clipIndex === index ? "true" : "false"}
                        >
                          <div className="editing-clip-summary">
                            <Button
                              type="button"
                              className="editing-clip-focus"
                              aria-pressed={clipIndex === index}
                              data-testid={`editing-clip-focus-${index}`}
                              onClick={() => selectClip(index)}
                            >
                              <strong>
                                {index + 1}. {editingClipLabel(clip, index)}
                              </strong>
                            </Button>
                            <Disclosure
                              title={copy.details}
                              compact
                              testId={`clip-diagnostics-${index}`}
                            >
                              <MetadataList
                                items={[
                                  { label: copy.clip, value: clipValue(clip, "id") },
                                  { label: copy.artifact, value: clipValue(clip, "artifact_id") },
                                  { label: copy.episode, value: clipValue(clip, "episode_id") },
                                  { label: copy.scene, value: clipValue(clip, "scene_id") },
                                  { label: copy.shot, value: clipValue(clip, "shot_id") },
                                ]}
                              />
                            </Disclosure>
                          </div>
                          <Field>
                            时间线时长（秒）
                            <Input
                              type="number"
                              min="0"
                              step="0.001"
                              aria-label={`${media.label} 时长`}
                              value={clipDuration(clip)}
                              onChange={(event) => updateClipDuration(index, event.target.value)}
                            />
                          </Field>
                          {!media.still && (
                            <Field>
                              入点（秒）
                              <Input
                                type="number"
                                min="0"
                                step="0.001"
                                data-testid={`clip-source-in-${index}`}
                                aria-label={`${media.label} 入点`}
                                value={editableValue(clip, "source_in_seconds", "0")}
                                onChange={(event) =>
                                  updateClipField(index, "source_in_seconds", event.target.value)
                                }
                              />
                            </Field>
                          )}
                          {!media.still && (
                            <Field>
                              出点（秒）
                              <Input
                                type="number"
                                min="0"
                                step="0.001"
                                aria-label={`${media.label} 出点`}
                                data-testid={`clip-source-out-${index}`}
                                placeholder={copy.sourceEnd}
                                value={editableValue(clip, "source_out_seconds")}
                                onChange={(event) =>
                                  updateClipField(
                                    index,
                                    "source_out_seconds",
                                    event.target.value === "" ? null : event.target.value,
                                  )
                                }
                              />
                            </Field>
                          )}
                          <Field>
                            {clip.retain_source_audio === true ? "原声音量" : "配音音量"}
                            <Input
                              type="number"
                              min="0"
                              max="1"
                              step="0.01"
                              aria-label={`${media.label} ${clip.retain_source_audio === true ? "原声音量" : "配音音量"}`}
                              data-testid={`clip-audio-volume-${index}`}
                              value={editableValue(clip, "audio_volume", "1")}
                              onChange={(event) =>
                                updateClipField(index, "audio_volume", Number(event.target.value))
                              }
                            />
                          </Field>
                          <Field className="editing-subtitle-field">
                            字幕文本
                            <Textarea
                              rows={2}
                              data-testid={`clip-subtitle-${index}`}
                              aria-label={`${media.label} 字幕`}
                              value={editableValue(clip, "subtitle")}
                              onChange={(event) =>
                                updateClipField(index, "subtitle", event.target.value)
                              }
                            />
                          </Field>
                          <AudioArtifactPicker
                            key={`${projectId}:${sessionId}:${String(clip.id ?? index)}:audio`}
                            projectId={projectId}
                            label={`${media.label} 配音`}
                            testId={`clip-audio-${index}`}
                            value={editableValue(clip, "audio_id")}
                            defaultLabel={
                              media.isProjectAsset
                                ? "未选用片段音轨"
                                : publicCutUrl(projectId, clip, "source")
                                  ? "无替代音轨"
                                  : "沿用镜头对白"
                            }
                            publicPreviewUrl={publicCutUrl(projectId, clip, "audio_source")}
                            assetPreviewUrl={media.audio?.url}
                            allowMute
                            muted={clip.muted === true}
                            retainSourceAudio={clip.retain_source_audio === true}
                            onRetainSourceAudio={
                              media.canRetainSourceAudio
                                ? () => {
                                    const next: EditableClip = {
                                      ...clip,
                                      audio_id: null,
                                      muted: false,
                                      retain_source_audio: true,
                                    };
                                    delete next.audio_source;
                                    delete next.audio_selection_snapshot;
                                    timeline.replaceClip(index, next);
                                  }
                                : undefined
                            }
                            onChange={(artifactId, muted) => {
                              const next: EditableClip = {
                                ...clip,
                                audio_id: artifactId || (draft.schema_version === 2 ? null : ""),
                                muted,
                              };
                              delete next.audio_source;
                              delete next.audio_selection_snapshot;
                              delete next.retain_source_audio;
                              timeline.replaceClip(index, next);
                            }}
                          />
                          <Field>
                            转场
                            <Select
                              data-testid={`clip-transition-${index}`}
                              aria-label={`${media.label} 转场`}
                              value={transitionKind(clip)}
                              onChange={(event) =>
                                updateClipField(
                                  index,
                                  "transition",
                                  event === "crossfade"
                                    ? { kind: "crossfade", duration_seconds: 0.25 }
                                    : { kind: "cut" },
                                )
                              }
                            >
                              <option value="cut">直接切换</option>
                              <option value="crossfade">交叉淡化</option>
                            </Select>
                          </Field>
                          <div className="editing-session-clip-actions">
                            <Button
                              type="button"
                              data-testid={`move-clip-up-${index}`}
                              onClick={() => moveClip(index, -1)}
                              disabled={index === 0}
                            >
                              上移
                            </Button>
                            <Button
                              type="button"
                              data-testid={`move-clip-down-${index}`}
                              onClick={() => moveClip(index, 1)}
                              disabled={index === draft.clips.length - 1}
                            >
                              下移
                            </Button>
                          </div>
                        </Form>
                      ))}
                    </ol>
                  )}
                  <Disclosure title="背景音乐（可选）">
                    <div className="editing-session-music" data-testid="timeline-music-controls">
                      <AudioArtifactPicker
                        key={`${projectId}:${sessionId}:music`}
                        projectId={projectId}
                        label="背景音乐"
                        testId="timeline-music-artifact"
                        value={metadataValue(draft.metadata, "music_artifact_id")}
                        defaultLabel="不使用背景音乐"
                        onChange={(artifactId) =>
                          updateTimelineMetadata("music_artifact_id", artifactId)
                        }
                      />
                      <Field>
                        音乐音量
                        <Input
                          type="number"
                          min="0"
                          max="1"
                          step="0.01"
                          data-testid="timeline-music-volume"
                          value={
                            draft.metadata.music_volume === undefined
                              ? "0.12"
                              : String(draft.metadata.music_volume)
                          }
                          onChange={(event) =>
                            updateTimelineMetadata("music_volume", event.target.value)
                          }
                        />
                      </Field>
                    </div>
                  </Disclosure>
                  <Disclosure title={copy.moreActions}>
                    <Button
                      type="button"
                      data-testid="export-edit-session"
                      onClick={() => exportMutation.mutate()}
                      disabled={exportMutation.isPending}
                    >
                      {exportMutation.isPending ? copy.exportingData : copy.exportData}
                    </Button>
                  </Disclosure>
                  {dirty && (
                    <p
                      className="editing-final-film-dirty-gate"
                      data-testid="final-film-dirty-gate"
                    >
                      时间线有未保存修改；保存后才能导出成片，避免导出旧的服务器版本。
                    </p>
                  )}
                </section>
                <Disclosure title="版本与来源">
                  <section className="editing-session-facts" data-testid="edit-session-facts">
                    <SectionHeader title={persistedSession.data.name} />
                    <MetadataList
                      items={[
                        {
                          label: copy.sessionReference,
                          value: shortReference(persistedSession.data.id),
                          testId: "edit-session-reference",
                        },
                        {
                          label: copy.status,
                          value:
                            EDIT_SESSION_STATUS_LABEL[persistedSession.data.status] ??
                            persistedSession.data.status,
                        },
                        {
                          label: copy.version,
                          value: isSessionVersion(persistedSession.data.version)
                            ? `v${persistedSession.data.version}`
                            : "—",
                          testId: "edit-session-version",
                        },
                        { label: copy.shotCount, value: draft.clips.length },
                      ]}
                    />
                    <Disclosure title={copy.details} testId="edit-session-diagnostics">
                      <MetadataList
                        items={[{ label: copy.sessionReference, value: persistedSession.data.id }]}
                      />
                      <h4>生产血缘（只读）</h4>
                      <pre data-testid="edit-session-lineage">
                        {formatJson(persistedSession.data.production_lineage)}
                      </pre>
                    </Disclosure>
                  </section>
                </Disclosure>
                <Disclosure
                  title="导演剪辑建议"
                  open={directorSuggestionOpen}
                  onOpenChange={(open) => {
                    setDirectorSuggestionOpen(open);
                    if (open) focusProjectDirector();
                  }}
                >
                  <section
                    className="editing-director-suggestion"
                    data-testid="editing-director-suggestion"
                    data-project-id={projectId}
                    data-session-id={sessionId}
                  >
                    <header>
                      <div>
                        <p className="editing-director-suggestion-kicker">Director suggestion</p>
                        <h2>剪辑建议预览</h2>
                      </div>
                      <span data-testid="editing-suggestion-current-version">
                        当前 EditSession v
                        {isSessionVersion(currentSessionVersion) ? currentSessionVersion : "—"}
                      </span>
                    </header>
                    <p className="editing-director-suggestion-note">
                      建议只形成待审核
                      Proposal，不会应用到时间线；应用后的时间线仍由下方手动编辑和显式保存控制。
                    </p>
                    {directorSuggestionOpen && (
                      <ProjectDirectorAction>
                        <Button
                          type="button"
                          data-testid="request-editing-director-suggestion"
                          onClick={submitSuggestion}
                          disabled={suggestionPending || !isSessionVersion(currentSessionVersion)}
                        >
                          {suggestionPending ? "正在请求建议…" : "请求剪辑建议"}
                        </Button>
                        <Button
                          type="button"
                          data-testid="request-repair-routing"
                          onClick={submitRepairRouting}
                          disabled={repairPending || !isSessionVersion(currentSessionVersion)}
                        >
                          {repairPending ? "正在判定…" : "判断是否需要生产 Repair"}
                        </Button>
                      </ProjectDirectorAction>
                    )}

                    {suggestionPending && (
                      <p
                        className="editing-director-suggestion-status"
                        data-testid="editing-suggestion-pending"
                        role="status"
                      >
                        正在基于当前 EditSession v{currentSessionVersion} 生成建议…
                      </p>
                    )}
                    {suggestionError && (
                      <p
                        className="editing-director-suggestion-error"
                        data-testid="editing-suggestion-error"
                        role="alert"
                      >
                        {suggestionError}
                      </p>
                    )}

                    {repairError && (
                      <p
                        className="editing-repair-routing-error"
                        data-testid="editing-repair-routing-error"
                        role="alert"
                      >
                        {repairError}
                      </p>
                    )}
                    {repairRouting && (
                      <article
                        className="editing-repair-routing-result"
                        data-testid="editing-repair-routing-result"
                        data-can-fix={repairRouting.can_fix_in_timeline}
                        data-proposal-id={repairRouting.proposal_id ?? ""}
                        data-session-version={repairRouting.session_version}
                      >
                        <h3>
                          {repairRouting.can_fix_in_timeline
                            ? "可以在时间线内修复"
                            : "需要制作修复"}
                        </h3>
                        <p data-testid="editing-repair-routing-reason">{repairRouting.reason}</p>
                        {!repairRouting.can_fix_in_timeline && (
                          <>
                            <p className="callout" data-testid="editing-repair-routing-notice">
                              修复提案已创建但不会自动执行；请到审片或镜头生产层打开修复方案，确认后再执行。
                            </p>
                            <Disclosure compact title="技术信息">
                              <dl>
                                <dt>proposal_id</dt>
                                <dd>{repairRouting.proposal_id}</dd>
                                <dt>item_id</dt>
                                <dd>{repairRouting.item_id}</dd>
                                <dt>需要修复的镜头</dt>
                                <dd>{repairRouting.shot_ids?.join(", ") || "—"}</dd>
                              </dl>
                            </Disclosure>
                          </>
                        )}
                      </article>
                    )}

                    {suggestionPreview && (
                      <article
                        className="editing-director-suggestion-preview"
                        data-testid="editing-suggestion-preview"
                        data-proposal-id={suggestionPreview.proposal_id}
                        data-item-id={suggestionPreview.item_id}
                        data-base-session-version={
                          suggestionPreview.suggestion.base_session_version
                        }
                      >
                        <header>
                          <div>
                            <h3>待确认剪辑建议（未应用）</h3>
                            <p>这是待确认建议预览，不是已应用的时间线事件。</p>
                          </div>
                          <span data-testid="editing-suggestion-pending-status">待确认</span>
                        </header>
                        <dl className="editing-director-suggestion-identities">
                          <dt>基于版本</dt>
                          <dd data-testid="editing-suggestion-base-version">
                            v{suggestionPreview.suggestion.base_session_version}
                          </dd>
                          {suggestionPreview.director_evidence && (
                            <>
                              <dt>文本模型</dt>
                              <dd data-testid="editing-suggestion-model-evidence">
                                {suggestionPreview.director_evidence.actual_model ??
                                  suggestionPreview.director_evidence.model_id}
                                · {suggestionPreview.director_evidence.turn_id.slice(0, 8)}
                              </dd>
                            </>
                          )}
                        </dl>
                        <Disclosure compact title="技术信息">
                          <dl className="editing-director-suggestion-identities">
                            <dt>proposal_id</dt>
                            <dd data-testid="editing-suggestion-proposal-id">
                              {suggestionPreview.proposal_id}
                            </dd>
                            <dt>item_id</dt>
                            <dd data-testid="editing-suggestion-item-id">
                              {suggestionPreview.item_id}
                            </dd>
                          </dl>
                        </Disclosure>

                        <section
                          className="editing-director-suggestion-operations"
                          data-testid="editing-suggestion-operations"
                        >
                          <h4>建议操作</h4>
                          {suggestionPreview.suggestion.plan.operations.length === 0 ? (
                            <p className="muted">没有可展示的建议操作。</p>
                          ) : (
                            <ol>
                              {suggestionPreview.suggestion.plan.operations.map(
                                (operation, index) => (
                                  <li
                                    key={`${operation.operation}-${index}`}
                                    data-testid="editing-suggestion-operation"
                                    data-operation={operation.operation}
                                  >
                                    <Field>
                                      <Checkbox
                                        type="checkbox"
                                        data-testid={`editing-suggestion-op-select-${index}`}
                                        aria-label={`采用第 ${index + 1} 条剪辑操作`}
                                        checked={selectedSuggestionOps[index] === true}
                                        disabled={suggestionIsStale || rejectionPending}
                                        onChange={(event) =>
                                          setSelectedSuggestionOps((current) => ({
                                            ...current,
                                            [index]: event.target.checked,
                                          }))
                                        }
                                      />
                                      采用
                                    </Field>
                                    <strong>
                                      {EDITING_OPERATION_LABELS[operation.operation] ?? "调整剪辑"}
                                    </strong>
                                    {operation.operation === "reorder_clips" ? (
                                      <span>顺序：{operation.clip_ids.join(" → ")}</span>
                                    ) : operation.operation === "set_clip_duration" ? (
                                      <span>
                                        片段 {operation.clip_id} · 时长 {operation.duration_seconds}
                                        s
                                      </span>
                                    ) : (
                                      <span>
                                        片段 {operation.clip_id} · 字幕{" "}
                                        {operation.subtitle || "（关闭）"}
                                      </span>
                                    )}
                                  </li>
                                ),
                              )}
                            </ol>
                          )}
                          <div className="editing-suggestion-apply-actions">
                            <Button
                              type="button"
                              data-testid="editing-suggestion-apply-all"
                              onClick={() => applySuggestionToDraft(null)}
                              disabled={
                                suggestionIsStale ||
                                rejectionPending ||
                                suggestionPreview.suggestion.plan.operations.length === 0
                              }
                            >
                              全部采用到草稿
                            </Button>
                            <Button
                              type="button"
                              data-testid="editing-suggestion-apply-selected"
                              onClick={() =>
                                applySuggestionToDraft(
                                  Object.entries(selectedSuggestionOps)
                                    .filter(([, selected]) => selected)
                                    .map(([index]) => Number(index)),
                                )
                              }
                              disabled={
                                suggestionIsStale ||
                                rejectionPending ||
                                !Object.values(selectedSuggestionOps).some(Boolean)
                              }
                            >
                              采用所选到草稿
                            </Button>
                            <Button
                              type="button"
                              data-testid="editing-suggestion-reject"
                              onClick={rejectSuggestion}
                              disabled={suggestionIsStale || rejectionPending}
                            >
                              拒绝建议
                            </Button>
                          </div>
                        </section>

                        <dl className="editing-director-suggestion-explanations">
                          <dt>原因</dt>
                          <dd data-testid="editing-suggestion-rationale">
                            {suggestionPreview.suggestion.rationale}
                          </dd>
                          <dt>收益</dt>
                          <dd data-testid="editing-suggestion-benefit">
                            {suggestionPreview.suggestion.benefit}
                          </dd>
                          <dt>创作代价</dt>
                          <dd data-testid="editing-suggestion-cost">
                            {suggestionPreview.suggestion.cost}
                          </dd>
                          <dt>风险</dt>
                          <dd data-testid="editing-suggestion-risk">
                            {suggestionPreview.suggestion.risk}
                          </dd>
                          <dt>影响范围</dt>
                          <dd data-testid="editing-suggestion-impact">
                            {suggestionPreview.suggestion.impact}
                          </dd>
                        </dl>
                        {suggestionIsStale && (
                          <p
                            className="editing-director-suggestion-stale"
                            data-testid="editing-suggestion-stale"
                            role="alert"
                          >
                            当前剪辑版本已变化，这条建议已过期；请重新请求。它不会自动重试、保存或修改时间线。
                          </p>
                        )}
                        <p className="editing-director-suggestion-footer">
                          采用操作会写入时间线草稿；必须显式保存后才会成为新时间线版本。
                        </p>
                      </article>
                    )}
                  </section>
                </Disclosure>
              </div>
            </div>

            <div className="editing-secondary-tools">
              <Disclosure title="切换已有剪辑">
                <EditingSessionPicker
                  projectId={projectId}
                  sessionId={sessionId}
                  disabled={
                    dirty || finalFilmPending !== null || save.isPending || exportMutation.isPending
                  }
                  onSelect={onSessionSelected}
                />
              </Disclosure>

              {draft?.schema_version !== 2 && draft?.clips.length ? (
                <Disclosure compact title="本次导出配音">
                  <ExecutionBindingSelect
                    kind="voice"
                    bindingId={voiceChoice.bindingId}
                    voiceId={voiceChoice.voiceId}
                    disabled={finalFilmPending !== null}
                    onChange={(id) => changeVoice(id, "")}
                    onVoiceChange={(id) => changeVoice(voiceChoice.bindingId, id)}
                  />
                </Disclosure>
              ) : null}
            </div>
            <EditingDeliverables
              projectId={projectId}
              history={filmHistory.data ?? []}
              loading={filmHistory.isLoading}
              failed={filmHistory.isError}
              refreshing={filmHistory.isFetching}
              onRefresh={() => void filmHistory.refetch()}
              onSelect={selectHistoryRun}
              film={displayedFilm}
              currentVersion={currentSessionVersion}
            />
            {workType === "serial_comic" && <SeriesDeliveryPanel projectId={projectId} />}
            {finalFilmError && (
              <Alert
                data-testid="final-film-error"
                role="alert"
                type="error"
                showIcon
                description={<>{finalFilmError}</>}
              />
            )}

            {exported && (
              <Card data-testid="edit-session-export">
                <SectionHeader title={copy.exportedData} />
                <MetadataList
                  items={[
                    { label: copy.format, value: exported.format },
                    { label: copy.clipCount, value: exported.clip_count },
                    { label: copy.durationSeconds, value: exported.duration_seconds },
                  ]}
                />
              </Card>
            )}
          </>
        )}
        {feedback && (
          <p
            className="editing-session-feedback"
            role={feedback.includes("失败") ? "alert" : "status"}
          >
            {feedback}
          </p>
        )}
      </div>
    );
  }

  const clips = clipsByTrack(manifest.data);
  const formalVideoClips = videoClips(manifest.data);
  const formalShotIds = new Set(formalVideoClips.map(({ clip }) => clip.shot_id));
  const incompleteShotCount =
    manifest.data?.shots.filter((shot) => !formalShotIds.has(shot.shot_id)).length ?? 0;
  const isEmptyProject = manifest.data?.shots.length === 0 && clips.length === 0;

  return (
    <div className="qc-project-page editing-workbench-entry" data-testid="editing-workspace">
      <PageHeader
        title="剪辑成片"
        description="选择已有剪辑，或用正式镜头和已采用的素材创建时间线。"
      >
        <span data-testid="editing-read-only">{copy.readOnlySource}</span>
      </PageHeader>
      <EditingSessionPicker projectId={projectId} onSelect={onSessionSelected} />
      <Card className="editing-create-session">
        <SectionHeader title="新建剪辑" />
        {manifest.isLoading && (
          <p className="muted" data-testid="editing-loading">
            正在读取正式剪辑时间线…
          </p>
        )}
        {manifest.isError && (
          <Alert
            role="note"
            type="error"
            showIcon
            description={<>无法读取剪辑时间线：{errorMessage(manifest.error)}</>}
          />
        )}
        {!manifest.isLoading && !manifest.isError && !manifest.data && (
          <p className="muted" data-testid="editing-empty-project">
            项目暂无可交接的正式视频。
          </p>
        )}
        {episodic && (
          <Field>
            <span>剪辑范围</span>
            <Select
              aria-label="剪辑范围"
              value={episode?.id ?? scopeChoice}
              onChange={setScopeChoice}
              disabled={create.isPending || script.isPending}
              options={[
                { value: "", label: "选择分集" },
                ...episodes.map((item) => ({
                  value: item.id,
                  label: `第 ${item.episode_number} 集 · ${item.title || "未命名"}`,
                })),
                ...(workType === "serial_comic" ? [{ value: "project", label: "整剧汇编" }] : []),
              ]}
            />
          </Field>
        )}
        {episodic && script.isError && (
          <Alert
            type="error"
            description="无法读取分集，请重新加载。"
            action={<Button onClick={() => void script.refetch()}>重试</Button>}
          />
        )}
        {!manifest.isError && (
          <Button
            type="button"
            tone="primary"
            data-testid="create-edit-session"
            onClick={() => create.mutate()}
            disabled={create.isPending || manifest.isLoading || !manifest.data || !scopeReady}
          >
            {create.isPending
              ? "正在创建剪辑会话…"
              : formalVideoClips.length === 0
                ? "创建空剪辑草稿"
                : "创建可编辑剪辑会话"}
          </Button>
        )}
      </Card>
      {workType === "serial_comic" && <SeriesDeliveryPanel projectId={projectId} />}
      {manifest.data && !manifest.isError && (
        <>
          <MetadataList
            items={[
              { label: copy.duration, value: `${manifest.data.timeline.duration_seconds}s` },
              { label: copy.aspectRatio, value: manifest.data.timeline.aspect_ratio },
              {
                label: copy.formalShots,
                value: `${formalVideoClips.length} / ${manifest.data.shots.length}`,
              },
            ]}
          />
          {isEmptyProject && (
            <p className="muted" data-testid="editing-empty-project">
              项目暂无镜头或正式视频可交接。
            </p>
          )}
          {incompleteShotCount > 0 && (
            <p className="callout" data-testid="editing-partial-state">
              {`已交接 ${formalVideoClips.length} 个正式视频；另有 ${incompleteShotCount} 个镜头尚未确认正式视频，已跳过，不会进入时间线。`}
            </p>
          )}
          <EditingSourceInventory manifest={manifest.data} />
          {feedback && (
            <p
              className="editing-session-feedback"
              role={feedback.includes("失败") ? "alert" : "status"}
            >
              {feedback}
            </p>
          )}
        </>
      )}
    </div>
  );
}
