import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  forwardRef,
  useCallback,
  useEffect,
  useImperativeHandle,
  useLayoutEffect,
  useRef,
  useState,
  type ReactNode,
  type ForwardedRef,
} from "react";

import { Button, Disclosure, Field, Input, Select, Textarea } from "../../components/ui";
import { ApiError } from "../../lib/api";
import { queryKeys } from "../../lib/queryKeys";
import { discardAcceptedShotSuggestion, type ShotSuggestionDraftRef } from "../director/api";
import { updateShotCanvas } from "./api";
import { shotTypeOptionsFor } from "../../lib/shotLabels";
import { updateShotDesign } from "./api";
import { fetchShotWorkbench } from "./api";
import type { ShotLite, ShotVoiceSettings as ShotVoiceSettingsValue } from "./api";
import { ShotVoiceSettings } from "./ShotVoiceSettings";
import { AssetMentionInput, containsAssetMention } from "../../components/assets/AssetMentionInput";
import { ShotGenerationSettings } from "./ShotGenerationSettings";
import { parseDirectorState, pendingShotSuggestion } from "./shotDraftStorage";
import {
  configuredVideoMode,
  shotGenerationSettings,
  shotVideoSettings,
  type ShotVideoMode,
} from "./shotNextAction";

/** Save control handed to the production block so "保存镜头" can be primary. */
export type ShotDesignSaveControl = {
  dirty: boolean;
  saving: boolean;
  promptReferencesReady: { image_keyframe: boolean; video: boolean };
  save: () => void;
  videoMode: ShotVideoMode;
  setVideoMode: (mode: ShotVideoMode) => void;
};

export type ShotDesignPanelHandle = {
  /** Adopt the next server revision only if the editor is still clean now. */
  acceptExternalSave: () => boolean;
};

type ShotDesignPanelProps = {
  projectId: string;
  shot: ShotLite;
  onSaved?: () => void | Promise<void>;
  onDirtyChange?: (dirty: boolean) => void;
  /** Optional Scene-owned draft so closing the Context Sheet cannot drop it. */
  draft?: ShotDesignDraft;
  onDraftChange?: (draft: ShotDesignDraft) => void;
  /**
   * One-shot external draft replacement used by the Director suggestion
   * preview. Applying it only changes this editor's local draft; save remains
   * the existing explicit /design mutation.
   */
  applyDraft?: ShotDesignDraft | null;
  /** Character / reference picker, rendered under the dialogue. */
  references?: ReactNode;
  /** Generation block, rendered between the shot facts and the prompts. */
  production?: (control: ShotDesignSaveControl) => ReactNode;
  promptsOpen?: boolean;
  onPromptsOpenChange?: (open: boolean) => void;
  lastFrameCount?: number;
};

export type ShotDesignDraft = {
  /** Scene-owned canvas draft; omitted by visual-only Director suggestions. */
  dialogue?: string;
  image_prompt: string;
  video_prompt: string;
  director_state: Record<string, unknown>;
  /** Preserve an in-progress JSON edit, including temporarily invalid text. */
  director_state_text?: string;
  suggestion?: ShotSuggestionDraftRef;
};

type PromptReferenceState = { prompt: string; ready: boolean };
type EditorVisit = { scope: string };

type EditorAction = {
  visit: EditorVisit;
  editRevision: number;
  projectId: string;
  shotId: string;
  sceneId: string;
  onSaved: ShotDesignPanelProps["onSaved"];
};

type SaveDesignAction = EditorAction & {
  expectedVersion: number;
  directorStateText: string;
  draft: ShotDesignDraft;
  designDirty: boolean;
  canvas: Omit<Parameters<typeof updateShotCanvas>[2], "expected_version"> | null;
};

function serializeDirectorState(state: Record<string, unknown> | null | undefined): string {
  return JSON.stringify(state ?? {}, null, 2);
}

function readVoiceSettings(state: Record<string, unknown>): ShotVoiceSettingsValue {
  const value = state.voice;
  if (value === undefined) return { voice_id: null, rate_percent: 0 };
  if (value === null || typeof value !== "object" || Array.isArray(value)) {
    throw new Error("配音设置必须是对象");
  }
  const settings = value as Record<string, unknown>;
  const voiceId = settings.voice_id === undefined ? null : settings.voice_id;
  const rate = settings.rate_percent === undefined ? 0 : settings.rate_percent;
  if (voiceId !== null && typeof voiceId !== "string") {
    throw new Error("配音音色必须是音色标识或 null");
  }
  if (typeof rate !== "number" || !Number.isInteger(rate) || rate < -30 || rate > 30) {
    throw new Error("配音语速必须是 -30 到 30 之间的整数");
  }
  return { voice_id: voiceId, rate_percent: rate };
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/**
 * A save that the server refused because the Shot moved on.
 *
 * The local draft is kept: the user compares it with the server truth and
 * decides whether to reload. Nothing is overwritten automatically.
 */
type SaveConflict = {
  expectedVersion: number;
  actualVersion: number;
  message: string;
};

function conflictOf(error: unknown, attemptedVersion: number): SaveConflict | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null;
  if (error.code.startsWith("SHOT_SUGGESTION_DRAFT_")) return null;
  const details = error.details as { expected_version?: unknown; actual_version?: unknown } | null;
  const actual = details?.actual_version;
  return {
    expectedVersion:
      typeof details?.expected_version === "number" ? details.expected_version : attemptedVersion,
    actualVersion: typeof actual === "number" ? actual : attemptedVersion + 1,
    message: error.message,
  };
}

function serverDesign(shot: {
  dialogue?: string | null;
  image_prompt?: string | null;
  video_prompt?: string | null;
  director_state?: Record<string, unknown> | null;
}): ShotDesignDraft {
  const directorState = { ...(shot.director_state ?? {}) };
  return {
    dialogue: shot.dialogue ?? "",
    image_prompt: shot.image_prompt ?? "",
    video_prompt: shot.video_prompt ?? "",
    director_state: directorState,
    director_state_text: serializeDirectorState(directorState),
  };
}

/**
 * P3 shot design panel with an explicitly controlled, server-seeded draft.
 *
 * The draft never becomes authoritative by itself: saving uses the current
 * server version, and the parent must refetch the SceneWorkspace before the
 * panel reports the draft as clean. This keeps production actions tied to
 * server truth rather than a browser-only version or prompt.
 */
function ShotDesignPanelContent(
  {
    projectId,
    shot,
    onSaved,
    onDirtyChange,
    draft: controlledDraft,
    onDraftChange,
    applyDraft,
    references,
    production,
    promptsOpen,
    onPromptsOpenChange,
    lastFrameCount = 0,
  }: ShotDesignPanelProps,
  ref: ForwardedRef<ShotDesignPanelHandle>,
) {
  const scope = `${projectId}:${shot.id}`;
  const [visit, setVisit] = useState<EditorVisit>(() => ({ scope }));
  const activeVisit = useRef<EditorVisit | null>(null);
  const editRevision = useRef(0);
  const syncAfterExplicitSave = useRef(false);
  const client = useQueryClient();
  useLayoutEffect(() => {
    activeVisit.current = visit;
    syncAfterExplicitSave.current = false;
    return () => {
      activeVisit.current = null;
    };
  }, [visit]);

  // An unsaved draft keeps the server version it was edited from. A background
  // refresh may reveal a conflict, but cannot silently rebase or erase it.
  const [baseline, setBaseline] = useState(shot);
  const currentDirty = useRef(false);
  const markEdited = () => {
    editRevision.current += 1;
    currentDirty.current = true;
    syncAfterExplicitSave.current = false;
  };
  const [imageReferenceState, setImageReferenceState] = useState<PromptReferenceState | null>(null);
  const [videoReferenceState, setVideoReferenceState] = useState<PromptReferenceState | null>(null);
  const [visual, setVisual] = useState(shot.visual_description);
  // Canvas facts: stored on the Shot itself and written through the CanvasRevision
  // gate (`PATCH /shots/{id}/canvas`), which is the only endpoint that advances
  // visual_description / shot_type / camera_move / duration_seconds.
  const [shotType, setShotType] = useState(shot.shot_type);
  const [cameraMove, setCameraMove] = useState(shot.camera_move ?? "");
  const [durationSeconds, setDurationSeconds] = useState(shot.duration_seconds ?? "");
  const [localDraft, setLocalDraft] = useState<ShotDesignDraft>(() => serverDesign(shot));
  const [message, setMessage] = useState("");
  const [conflict, setConflict] = useState<SaveConflict | null>(null);

  const adoptCanvas = useCallback((current: ShotLite) => {
    setVisual(current.visual_description);
    setShotType(current.shot_type);
    setCameraMove(current.camera_move ?? "");
    setDurationSeconds(current.duration_seconds ?? "");
  }, []);

  if (visit.scope !== scope) {
    // React retries this render before committing children, while keeping the form mounted.
    setVisit({ scope });
    setBaseline(shot);
    adoptCanvas(shot);
    setLocalDraft(serverDesign(shot));
    setImageReferenceState(null);
    setVideoReferenceState(null);
    setMessage("");
    setConflict(null);
  }

  const draft = controlledDraft ?? localDraft;
  const imagePrompt = draft.image_prompt;
  const videoPrompt = draft.video_prompt;
  const imageHasMentions = containsAssetMention(imagePrompt);
  const videoHasMentions = containsAssetMention(videoPrompt);
  const setImageReferencesReady = useCallback(
    (ready: boolean) => {
      if (!imageHasMentions || activeVisit.current !== visit) return;
      setImageReferenceState((state) =>
        state?.prompt === imagePrompt && state.ready === ready
          ? state
          : { prompt: imagePrompt, ready },
      );
    },
    [imageHasMentions, imagePrompt, visit],
  );
  const setVideoReferencesReady = useCallback(
    (ready: boolean) => {
      if (!videoHasMentions || activeVisit.current !== visit) return;
      setVideoReferenceState((state) =>
        state?.prompt === videoPrompt && state.ready === ready
          ? state
          : { prompt: videoPrompt, ready },
      );
    },
    [videoHasMentions, videoPrompt, visit],
  );
  const dialogue = draft.dialogue ?? shot.dialogue ?? "";
  const directorStateText =
    draft.director_state_text ?? serializeDirectorState(draft.director_state);
  const updateDraft = (next: ShotDesignDraft, fromServer = false) => {
    if (!fromServer) markEdited();
    if (next.image_prompt !== imagePrompt) setImageReferenceState(null);
    if (next.video_prompt !== videoPrompt) setVideoReferenceState(null);
    if (onDraftChange) {
      onDraftChange(next);
      return;
    }
    setLocalDraft(next);
  };

  let parsedDirectorState: Record<string, unknown> | null = null;
  let voiceSettings: ShotVoiceSettingsValue | null = null;
  try {
    parsedDirectorState = parseDirectorState(directorStateText);
    voiceSettings = readVoiceSettings(parsedDirectorState);
  } catch {
    // Keep invalid advanced JSON intact; structured controls must not erase it.
  }
  // Timeline duration and requested Provider generation duration are different facts.
  const generationSettings = shotGenerationSettings(parsedDirectorState);
  const videoSettings = shotVideoSettings(generationSettings);
  const videoMode = configuredVideoMode(videoSettings.mode_id, {
    hasFormalKeyframe: Boolean(shot.formal_keyframe_artifact_id),
    lastFrameCount,
  });
  const updateGenerationSettings = (
    stage: "image_keyframe" | "video",
    settings: Record<string, unknown>,
  ) => {
    if (!parsedDirectorState) return;
    const state = {
      ...parsedDirectorState,
      generation_settings: { ...generationSettings, [stage]: settings },
    };
    updateDraft({
      ...draft,
      director_state: state,
      director_state_text: serializeDirectorState(state),
    });
  };
  const updateVoice = (voice: ShotVoiceSettingsValue) => {
    if (!parsedDirectorState) return;
    const state = { ...parsedDirectorState, voice };
    updateDraft({
      ...draft,
      director_state: state,
      director_state_text: serializeDirectorState(state),
    });
  };

  const serverDirectorStateText = serializeDirectorState(baseline.director_state);
  const designDirty =
    Boolean(draft.suggestion) ||
    draft.image_prompt !== baseline.image_prompt ||
    draft.video_prompt !== baseline.video_prompt ||
    directorStateText !== serverDirectorStateText;
  const canvasDirty =
    dialogue !== (baseline.dialogue ?? "") ||
    visual !== baseline.visual_description ||
    shotType !== baseline.shot_type ||
    cameraMove !== (baseline.camera_move ?? "") ||
    durationSeconds !== (baseline.duration_seconds ?? "");
  const dirty = designDirty || canvasDirty;
  useLayoutEffect(() => {
    currentDirty.current = dirty;
  }, [dirty, visit]);
  useImperativeHandle(
    ref,
    () => ({
      acceptExternalSave: () => {
        if (currentDirty.current) return false;
        syncAfterExplicitSave.current = true;
        return true;
      },
    }),
    [],
  );

  // Within one visit, a clean editor or an explicit Save can adopt a newer read.
  // Keep the draft's baseline when a background refresh finds a conflict.
  useEffect(() => {
    // Clearing a Scene-owned draft can render the old snapshot before refetch
    // finishes. Only a new server revision can consume the Save/reload boundary.
    if (shot.version <= baseline.version) return;
    if (dirty && !syncAfterExplicitSave.current) {
      setConflict({
        expectedVersion: baseline.version,
        actualVersion: shot.version,
        message: "服务器镜头已更新，草稿已保留，请核对后载入最新版本。",
      });
      return;
    }
    syncAfterExplicitSave.current = false;
    setBaseline(shot);
    adoptCanvas(shot);
    if (!onDraftChange) {
      setLocalDraft(serverDesign(shot));
    }
  }, [baseline.version, dirty, shot, onDraftChange, adoptCanvas]);

  useEffect(() => {
    if (!applyDraft) return;
    const state = { ...applyDraft.director_state };
    // A visual-only suggestion must not reset the creator's voice or dialogue.
    if (!("voice" in state) && parsedDirectorState?.voice !== undefined) {
      state.voice = parsedDirectorState.voice;
    }
    updateDraft({
      dialogue: applyDraft.dialogue ?? dialogue,
      image_prompt: applyDraft.image_prompt,
      video_prompt: applyDraft.video_prompt,
      director_state: state,
      director_state_text: serializeDirectorState(state),
      ...(applyDraft.suggestion ? { suggestion: applyDraft.suggestion } : {}),
    });
    setMessage("已应用导演建议，保存镜头后生效。");
  }, [applyDraft]); // eslint-disable-line react-hooks/exhaustive-deps -- apply is one-shot

  // Keep the sibling production controls informed without persisting a
  // second copy of the design. The callback is deliberately effect-based so
  // a shot switch cannot synchronously leak the previous shot's dirty state.
  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty, onDirtyChange]);

  const editorAction = (): EditorAction => ({
    visit,
    editRevision: editRevision.current,
    projectId,
    shotId: shot.id,
    sceneId: shot.scene_id,
    onSaved,
  });
  const stillEditing = (action: EditorAction) =>
    activeVisit.current === action.visit && editRevision.current === action.editRevision;
  const [recoverSuggestion, setRecoverSuggestion] = useState<ShotSuggestionDraftRef | null>(null);
  const [closedSuggestion, setClosedSuggestion] = useState(false);

  const save = useMutation({
    retry: false,
    mutationFn: async (action: SaveDesignAction) => {
      const directorState = parseDirectorState(action.directorStateText);
      readVoiceSettings(directorState);
      // Two explicit server gates, in the order that keeps the version chain
      // honest: the CanvasRevision gate owns the Shot's canvas facts and is the
      // only writer of a new Shot version, so the design write that follows must
      // use the version that write produced instead of the stale prop.
      let expectedVersion = action.expectedVersion;
      if (action.canvas) {
        const canvas = await updateShotCanvas(action.projectId, action.shotId, {
          ...action.canvas,
          expected_version: expectedVersion,
        });
        expectedVersion = canvas?.shot?.version ?? expectedVersion;
      }
      if (action.designDirty) {
        await updateShotDesign(action.projectId, action.shotId, {
          expected_version: expectedVersion,
          director_state: directorState,
          image_prompt: action.draft.image_prompt,
          video_prompt: action.draft.video_prompt,
          ...(action.draft.suggestion ? { suggestion: action.draft.suggestion } : {}),
        });
      }
    },
    onSuccess: async (_result, action) => {
      if (!stillEditing(action)) {
        await client.invalidateQueries({
          queryKey: queryKeys.scene.workspace(action.projectId, action.sceneId),
          exact: true,
        });
        return;
      }
      // Do not use the mutation response as a local fake Shot/version. The
      // SceneWorkspace refetch is the only path that can make this draft
      // clean and enable production again.
      setConflict(null);
      setRecoverSuggestion(null);
      setClosedSuggestion(false);
      syncAfterExplicitSave.current = true;
      await action.onSaved?.();
      if (stillEditing(action)) {
        setMessage(action.canvas || action.designDirty ? "已保存。" : "没有需要保存的修改。");
      }
    },
    onError: (error: unknown, action) => {
      // Keep the draft untouched on a stale-version or validation failure so
      // the user can compare it with the server truth and decide whether to
      // retry. ApiError.message is the backend's real detail.
      if (!stillEditing(action)) return;
      setConflict(conflictOf(error, action.expectedVersion));
      const pending = pendingShotSuggestion(error);
      const closed = error instanceof ApiError && error.code === "SHOT_SUGGESTION_DRAFT_CLOSED";
      setRecoverSuggestion(pending);
      setClosedSuggestion(closed);
      setMessage(
        pending
          ? "草稿已保留，请重新关联该镜头待保存的导演建议。"
          : closed
            ? "该建议的草稿选择已结束。载入服务端版本前，当前草稿会保留。"
            : `保存失败：${errorMessage(error)}`,
      );
    },
  });
  const saving = save.isPending && save.variables?.visit === visit;
  const saveCurrent = () => {
    if (activeVisit.current !== visit || saving) return;
    save.mutate({
      ...editorAction(),
      expectedVersion: baseline.version,
      directorStateText,
      draft,
      designDirty,
      canvas: canvasDirty
        ? {
            visual_description: visual,
            shot_type: shotType,
            camera_move: cameraMove,
            dialogue,
            duration_seconds: durationSeconds,
          }
        : null,
    });
  };

  /** Explicitly adopt the server's design after a version conflict. */
  const reloadServer = useMutation({
    mutationFn: async (action: EditorAction & { suggestion?: ShotSuggestionDraftRef }) => {
      const workbench = await fetchShotWorkbench(action.projectId, action.shotId);
      const freshShot = workbench.shot;
      if (freshShot?.id !== action.shotId || freshShot.project_id !== action.projectId) {
        throw new Error("服务器未返回该镜头的当前设计");
      }
      if (action.suggestion) {
        await discardAcceptedShotSuggestion(action.projectId, action.shotId, action.suggestion);
      }
      return freshShot;
    },
    onSuccess: async (freshShot, action) => {
      if (!stillEditing(action) || freshShot.version < baseline.version) return;
      syncAfterExplicitSave.current = true;
      setBaseline(freshShot);
      adoptCanvas(freshShot);
      updateDraft(serverDesign(freshShot), true);
      setConflict(null);
      setRecoverSuggestion(null);
      setClosedSuggestion(false);
      await action.onSaved?.();
      if (stillEditing(action)) setMessage("已载入最新版本。");
    },
    onError: (error: unknown, action) => {
      if (stillEditing(action)) setMessage(`载入服务器设计失败：${errorMessage(error)}`);
    },
  });

  return (
    <div className="df-shot-design" data-testid="shot-design-panel" data-shot-id={shot.id}>
      <Field>
        画面描述
        <Textarea
          aria-label="画面描述"
          rows={4}
          value={visual}
          placeholder="这一镜看到什么：人物、动作、环境、光线"
          onChange={(event) => {
            markEdited();
            setVisual(event.target.value);
          }}
        />
      </Field>
      <Field>
        对白
        <Textarea
          aria-label="对白／旁白文本"
          rows={2}
          value={dialogue}
          onChange={(event) => updateDraft({ ...draft, dialogue: event.target.value })}
          placeholder="台词或旁白，可留空"
        />
      </Field>

      {references && (
        <div className="df-shot-field">
          <span className="df-shot-label">角色 / 参考</span>
          {references}
        </div>
      )}

      <Disclosure
        compact
        title="镜头参数"
        description={`${shotTypeOptionsFor(shotType).find((option) => option.value === shotType)?.label ?? "景别"} · ${cameraMove || "固定机位"} · ${durationSeconds || "—"} 秒`}
        testId="shot-camera-parameters"
        lazy
      >
        <div className="df-shot-camera" data-testid="shot-design-camera-facts">
          <Field>
            景别
            <Select
              aria-label="镜头类型"
              value={shotType}
              onChange={(event) => {
                markEdited();
                setShotType(event);
              }}
            >
              {shotTypeOptionsFor(shotType).map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </Select>
          </Field>
          <Field>
            运镜
            <Input
              aria-label="机位运动"
              value={cameraMove}
              onChange={(event) => {
                markEdited();
                setCameraMove(event.target.value);
              }}
              placeholder="缓慢推近"
            />
          </Field>
          <Field>
            镜头时长（剪辑）
            <Input
              aria-label="时长（秒）"
              type="number"
              min="0.1"
              max="30"
              step="0.1"
              value={durationSeconds}
              onChange={(event) => {
                markEdited();
                setDurationSeconds(event.target.value);
              }}
            />
          </Field>
        </div>
      </Disclosure>

      {(["image_keyframe", "video"] as const).map((stage) => (
        <ShotGenerationSettings
          key={stage}
          projectId={projectId}
          stage={stage}
          mode={stage === "video" ? videoMode : "text_to_image"}
          settings={
            stage === "video"
              ? videoSettings
              : generationSettings.image_keyframe &&
                  typeof generationSettings.image_keyframe === "object" &&
                  !Array.isArray(generationSettings.image_keyframe)
                ? (generationSettings.image_keyframe as Record<string, unknown>)
                : {}
          }
          disabled={!parsedDirectorState}
          onChange={(settings) => updateGenerationSettings(stage, settings)}
        />
      ))}

      {message && (
        <p className="df-shot-hint" data-testid="shot-design-message" role="status">
          {message}
        </p>
      )}
      {recoverSuggestion && (
        <Button
          type="button"
          tone="ghost"
          onClick={() => {
            updateDraft({ ...draft, suggestion: recoverSuggestion });
            setRecoverSuggestion(null);
            setMessage("已关联待保存的导演建议，请重试保存。");
          }}
        >
          关联待保存的导演建议
        </Button>
      )}
      {closedSuggestion && (
        <Button
          type="button"
          tone="ghost"
          disabled={reloadServer.isPending}
          onClick={() => reloadServer.mutate({ ...editorAction(), suggestion: draft.suggestion })}
        >
          放弃草稿并载入服务端版本
        </Button>
      )}
      {conflict && (
        <div className="df-shot-hint err" data-testid="shot-design-conflict" role="alert">
          <p>
            镜头已在别处更新（本地 v{conflict.expectedVersion}，当前 v{conflict.actualVersion}
            ）。草稿已保留。
          </p>
          <Button
            tone="ghost"
            data-testid="shot-design-reload-server"
            disabled={reloadServer.isPending && reloadServer.variables?.visit === visit}
            onClick={() => reloadServer.mutate({ ...editorAction(), suggestion: draft.suggestion })}
          >
            载入最新版本
          </Button>
        </div>
      )}

      {production ? (
        production({
          dirty,
          saving,
          promptReferencesReady: {
            image_keyframe:
              !imageHasMentions ||
              (imageReferenceState?.prompt === imagePrompt && imageReferenceState.ready),
            video:
              !videoHasMentions ||
              (videoReferenceState?.prompt === videoPrompt && videoReferenceState.ready),
          },
          save: saveCurrent,
          videoMode,
          setVideoMode: (mode) =>
            updateGenerationSettings("video", { ...videoSettings, mode_id: mode }),
        })
      ) : (
        // Standalone use (outside the inspector) keeps its own save row.
        <div className="df-shot-design-save">
          {dirty ? (
            <span className="df-status warn" data-testid="shot-design-dirty" role="status">
              未保存
            </span>
          ) : (
            <span className="df-status ok" data-testid="shot-design-saved-state" role="status">
              已保存 v{shot.version}
            </span>
          )}
          <Button
            tone="primary"
            onClick={saveCurrent}
            disabled={saving || !dirty}
            data-testid="save-shot-design"
          >
            保存镜头
          </Button>
        </div>
      )}

      <Disclosure
        compact
        lazy={!imageHasMentions && !videoHasMentions}
        title="提示词"
        testId="shot-design-prompts"
        open={promptsOpen}
        onOpenChange={onPromptsOpenChange}
      >
        <AssetMentionInput
          key={`${scope}:image`}
          projectId={projectId}
          shotId={shot.id}
          stage="image"
          ariaLabel="图片提示词"
          label="画面提示词"
          onValidityChange={setImageReferencesReady}
          value={draft.image_prompt}
          placeholder="留空时使用画面描述"
          onChange={(value) => updateDraft({ ...draft, image_prompt: value })}
        />
        <AssetMentionInput
          key={`${scope}:video`}
          projectId={projectId}
          shotId={shot.id}
          stage="video"
          ariaLabel="视频提示词"
          onValidityChange={setVideoReferencesReady}
          value={draft.video_prompt}
          placeholder="动作如何发展；留空时使用画面描述"
          onChange={(value) => updateDraft({ ...draft, video_prompt: value })}
        />
      </Disclosure>
      <Disclosure compact title="配音" testId="shot-design-voice" lazy>
        {voiceSettings ? (
          <ShotVoiceSettings
            projectId={projectId}
            returnTo={`/projects/${projectId}/scenes/${shot.scene_id}?shotId=${shot.id}`}
            value={voiceSettings}
            onChange={updateVoice}
          />
        ) : (
          <p role="alert">配音设置无效，请联系管理员修复后再调整。</p>
        )}
        <p className="df-shot-hint">导出成片时按这里的音色和语速生成配音。</p>
      </Disclosure>
    </div>
  );
}

export const ShotDesignPanel = forwardRef(ShotDesignPanelContent);
ShotDesignPanel.displayName = "ShotDesignPanel";
