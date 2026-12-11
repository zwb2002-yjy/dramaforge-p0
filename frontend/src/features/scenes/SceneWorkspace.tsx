import { projectWorkspaceHref } from "../../lib/workspaceRoutes";
import { useQuery } from "@tanstack/react-query";
import {
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { SetStudioSubject } from "../../components/workstation/StudioSelection";
import { focusProjectDirector } from "../../components/workstation/projectNavigation";

import type { ReferenceResolutionState } from "../../components/assets/AssetReferencePicker";
import { Button, Dialog, Alert, Disclosure, Field, Select } from "../../components/ui";
import { timeOfDayLabel } from "../../lib/sceneLabels";
import { CinematicCanvas } from "../shots/CinematicCanvas";
import { ShotCandidateTray } from "../shots/ShotCandidateTray";
import { ShotInspector, type InspectorFocus } from "../shots/ShotInspector";
import { ShotStrip } from "../shots/ShotStrip";
import { ShotContinuityCompare } from "../shots/ShotContinuityCompare";
import {
  isConfirmableShotCandidate,
  parseShotCandidates,
  type ShotCandidate,
} from "../shots/shotCandidates";
import type { ShotExecutionReference, ShotLite } from "../shots/api";
import type { ShotDesignDraft } from "../shots/ShotDesignPanel";
import {
  clearShotDraft,
  detectDraftConflicts,
  discardStoredShotDraft,
  loadShotDraft,
  saveShotDraft,
  restoreShotDraft,
  shotDraftFromServer,
  type DraftConflictChoices,
  type StoredShotDraft,
} from "../shots/shotDraftStorage";
import { hasActiveSceneRuns, SCENE_ACTIVE_REFETCH_MS } from "../production/sceneRunState";
import { fetchSceneWorkspace, type SceneWorkspaceRead } from "./api";
import { queryKeys } from "../../lib/queryKeys";
import { SceneAnimaticPreview } from "./SceneAnimaticPreview";
import { UnsavedChangesDialog } from "./UnsavedChangesDialog";
import { SceneDiscussionStage, type DiscussionSelection } from "../director/SceneDiscussionStage";
import { BatchFillActions } from "../production";
import { replaceMentionLabel } from "../../lib/mentionLabels";

type SceneWorkspaceProps = {
  projectId: string;
  sceneId: string;
  initialShotId?: string;
  routeShotId?: string | null;
  openDirector?: boolean;
  openPrompts?: boolean;
  openGenerate?: boolean;
  openCandidates?: boolean;
  onOpenEditing?: () => void;
  editingReturnHref?: string;
  onOpenOverview?: () => void;
  onDirtyShotChange?: (shotId: string | null) => void;
  onSelectedShotChange?: (shotId: string) => void;
};

type ShotReferenceContext = {
  references: ShotExecutionReference[];
  ready: boolean;
};

type InspectorVisit = { scope: string | null };
type InspectorDraftState = {
  visit: InspectorVisit;
  dirty: boolean;
  suggestion: ShotDesignDraft | null;
};

const EMPTY_REFERENCE_CONTEXT: ShotReferenceContext = { references: [], ready: false };
const EMPTY_TRACE: unknown[] = [];
const EMPTY_SHOTS: SceneWorkspaceRead["shots"] = [];
const EMPTY_BINDINGS: NonNullable<SceneWorkspaceRead["references"]>[string] = [];

function sameReferences(left: ShotExecutionReference[], right: ShotExecutionReference[]): boolean {
  return JSON.stringify(left) === JSON.stringify(right);
}

function draftFromShot(shot: ShotLite): ShotDesignDraft {
  return {
    dialogue: shot.dialogue ?? "",
    image_prompt: shot.image_prompt,
    video_prompt: shot.video_prompt,
    director_state: { ...shot.director_state },
    director_state_text: JSON.stringify(shot.director_state ?? {}, null, 2),
  };
}

function initialFocus(
  openGenerate: boolean,
  openPrompts: boolean,
  openDirector: boolean,
): { focus: InspectorFocus; revision: number } | null {
  const focus = openGenerate
    ? "generate"
    : openPrompts
      ? "prompts"
      : openDirector
        ? "director"
        : null;
  return focus ? { focus, revision: 1 } : null;
}

/**
 * Scene/Shot workbench: central canvas, compact shot strip, state-driven
 * candidate tray and one right-hand Shot inspector.
 *
 * SceneWorkspaceRead remains the only server snapshot. Selection, local
 * candidate preview, reference resolution drafts and design drafts are view
 * state scoped to the current Scene; none create a second media or
 * production fact source.
 */
export function SceneWorkspace({
  projectId,
  sceneId,
  initialShotId,
  routeShotId,
  openDirector = false,
  openPrompts = false,
  openGenerate = false,
  openCandidates = false,
  onOpenEditing,
  editingReturnHref,
  onOpenOverview,
  onDirtyShotChange,
  onSelectedShotChange,
}: SceneWorkspaceProps) {
  const [localShotId, setLocalShotId] = useState<string | null>(initialShotId ?? null);
  const selectedShotId = routeShotId === undefined ? localShotId : routeShotId;
  const [previewCandidate, setPreviewCandidate] = useState<{
    scope: string;
    candidate: ShotCandidate;
  } | null>(null);
  const [referenceDrafts, setReferenceDrafts] = useState<Record<string, ShotReferenceContext>>({});
  // Inspector section requests, tray and strip are pure UI state.
  const [focusRequest, setFocusRequest] = useState(() =>
    initialFocus(openGenerate, openPrompts, openDirector),
  );
  const [trayExpanded, setTrayExpanded] = useState<boolean | null>(openCandidates ? true : null);
  const [stripExpanded, setStripExpanded] = useState(false);
  const trayAnchor = useRef<HTMLDivElement>(null);
  const sceneHeader = useRef<HTMLElement>(null);
  const [focusedDiscussion, setFocusedDiscussion] = useState<{
    selection: DiscussionSelection;
    scope: string;
  } | null>(null);
  // Shared design draft lives here so closing the Context Sheet keeps it.
  const [inspectorDraft, setInspectorDraft] = useState<InspectorDraftState>({
    visit: { scope: null },
    dirty: false,
    suggestion: null,
  });
  const [designDrafts, setDesignDrafts] = useState<Record<string, ShotDesignDraft>>({});
  const [pendingSwitch, setPendingSwitch] = useState<{
    visit: InspectorVisit;
    shotId: string;
  } | null>(null);
  const [animaticOpen, setAnimaticOpen] = useState(false);
  const workspace = useQuery({
    queryKey: queryKeys.scene.workspace(projectId, sceneId),
    queryFn: () => fetchSceneWorkspace(projectId, sceneId),
    enabled: Boolean(projectId) && Boolean(sceneId),
    refetchInterval: (query) =>
      hasActiveSceneRuns(query.state.data?.trace as Record<string, unknown[]> | undefined)
        ? SCENE_ACTIVE_REFETCH_MS
        : false,
  });
  const refreshWorkspace = workspace.refetch;

  useEffect(() => {
    setLocalShotId(initialShotId ?? null);
    setPreviewCandidate(null);
    setReferenceDrafts({});
    setFocusRequest(initialFocus(openGenerate, openPrompts, openDirector));
    setTrayExpanded(openCandidates ? true : null);
    setStripExpanded(false);
    setFocusedDiscussion(null);
    setDesignDrafts({});
    setPendingSwitch(null);
    setAnimaticOpen(false);
    // Scope changes reset drafts; navigating within the same Scene must not.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectId, sceneId]);

  const data = workspace.data as SceneWorkspaceRead | undefined;
  const shots = data?.shots ?? EMPTY_SHOTS;
  const selected = (
    selectedShotId !== null
      ? (shots.find((shot) => shot.id === selectedShotId) ?? null)
      : (shots[0] ?? null)
  ) as ShotLite | null;
  const selectedShotKey = selected?.id ?? null;
  const selectedScope = selectedShotKey === null ? null : `${projectId}:${selectedShotKey}`;
  const visit = inspectorDraft.visit;
  if (visit.scope !== selectedScope) {
    setInspectorDraft({ visit: { scope: selectedScope }, dirty: false, suggestion: null });
  }
  const designDirty = visit.scope === selectedScope && inspectorDraft.dirty;
  const suggestionDraft = visit.scope === selectedScope ? inspectorDraft.suggestion : null;
  const pendingShotId = pendingSwitch?.visit === visit ? pendingSwitch.shotId : null;
  const activeVisit = useRef<InspectorVisit | null>(null);
  useLayoutEffect(() => {
    activeVisit.current = visit;
    return () => {
      activeVisit.current = null;
    };
  }, [visit]);
  const setDesignDirty = useCallback(
    (dirty: boolean) => {
      setInspectorDraft((state) =>
        state.visit === visit && state.dirty !== dirty ? { ...state, dirty } : state,
      );
    },
    [visit],
  );
  const setSuggestionDraft = useCallback(
    (suggestion: ShotDesignDraft | null) => {
      setInspectorDraft((state) =>
        state.visit === visit && state.suggestion !== suggestion ? { ...state, suggestion } : state,
      );
    },
    [visit],
  );
  const applySuggestionDraft = useCallback(
    (target: ShotLite, draft: ShotDesignDraft) => {
      if (target.project_id !== projectId) return;
      const scope = `${projectId}:${target.id}`;
      const baseline = shotDraftFromServer(target);
      const directorState = { ...draft.director_state };
      if (!("voice" in directorState) && baseline.director_state.voice !== undefined) {
        directorState.voice = baseline.director_state.voice;
      }
      saveShotDraft(
        projectId,
        target.id,
        target.version,
        {
          ...draft,
          dialogue: baseline.dialogue,
          director_state: directorState,
          director_state_text: JSON.stringify(directorState, null, 2),
        },
        baseline,
      );
      setInspectorDraft((state) =>
        state.visit.scope === scope ? { ...state, dirty: true, suggestion: draft } : state,
      );
    },
    [projectId],
  );
  const selectedBindingRows = (selected && data?.references?.[selected.id]) || EMPTY_BINDINGS;

  useEffect(() => {
    onDirtyShotChange?.(designDirty ? selectedShotKey : null);
  }, [designDirty, onDirtyShotChange, selectedShotKey]);

  useEffect(() => setPreviewCandidate(null), [selectedScope]);

  const selectShot = useCallback(
    (shotId: string) => {
      // An explicit route selection already exists before workspace data arrives.
      // Do not issue another navigation while the router is restoring that Scene.
      if (shotId === selectedShotId || shotId === selectedShotKey) return;
      if (designDirty) {
        setPendingSwitch({ visit, shotId });
        return;
      }
      if (routeShotId === undefined) setLocalShotId(shotId);
      setFocusedDiscussion(null);
      setPreviewCandidate(null);
      onSelectedShotChange?.(shotId);
    },
    [designDirty, selectedShotId, selectedShotKey, onSelectedShotChange, routeShotId, visit],
  );
  const selectFromRoute = useRef(selectShot);
  selectFromRoute.current = selectShot;
  useEffect(() => {
    if (routeShotId === undefined && initialShotId) selectFromRoute.current(initialShotId);
  }, [initialShotId, routeShotId]);
  useEffect(() => {
    const focus = initialFocus(openGenerate, openPrompts, openDirector);
    if (focus) setFocusRequest((current) => ({ ...focus, revision: (current?.revision ?? 0) + 1 }));
    if (openCandidates) setTrayExpanded(true);
  }, [openGenerate, openPrompts, openDirector, openCandidates]);

  const requestFocus = useCallback((focus: InspectorFocus) => {
    setFocusRequest((current) => ({ focus, revision: (current?.revision ?? 0) + 1 }));
  }, []);

  const reviewCandidates = useCallback(() => {
    setTrayExpanded(true);
    trayAnchor.current?.scrollIntoView?.({ block: "nearest" });
  }, []);

  const handleExecuted = useCallback(async () => {
    // Generate fired: surface the Candidate review surface without leaving the
    // Canvas. The tray re-reads candidates from the refreshed workspace.
    if (activeVisit.current === visit) setTrayExpanded(true);
    await refreshWorkspace();
  }, [refreshWorkspace, visit]);

  const handleFactsChanged = useCallback(async () => {
    await refreshWorkspace();
  }, [refreshWorkspace]);

  const handleDesignSaved = useCallback(async () => {
    if (activeVisit.current !== visit) return;
    if (selectedShotKey !== null && selectedScope !== null) {
      clearShotDraft(projectId, selectedShotKey);
      setDesignDrafts((current) => {
        const next = { ...current };
        delete next[selectedScope];
        return next;
      });
    }
    setDesignDirty(false);
    setSuggestionDraft(null);
    await refreshWorkspace();
  }, [
    selectedShotKey,
    selectedScope,
    refreshWorkspace,
    projectId,
    visit,
    setDesignDirty,
    setSuggestionDraft,
  ]);

  const updateDesignDraft = useCallback(
    (draft: ShotDesignDraft) => {
      if (activeVisit.current !== visit || selectedScope === null || !selected) return;
      setDesignDrafts((current) => ({ ...current, [selectedScope]: draft }));
      saveShotDraft(projectId, selected.id, selected.version, draft, shotDraftFromServer(selected));
    },
    [selectedScope, selected, projectId, visit],
  );

  const updateDesignDirty = useCallback(
    (dirty: boolean) => {
      if (activeVisit.current !== visit) return;
      setDesignDirty(dirty);
      if (dirty || selectedScope === null) return;
      setDesignDrafts((current) => {
        if (!(selectedScope in current)) return current;
        const next = { ...current };
        delete next[selectedScope];
        return next;
      });
    },
    [selectedScope, setDesignDirty, visit],
  );

  const updateReferenceResolution = useCallback(
    (state: ReferenceResolutionState, references: ShotExecutionReference[]) => {
      if (activeVisit.current !== visit || selectedScope === null) return;
      setReferenceDrafts((current) => {
        const previous = current[selectedScope] ?? EMPTY_REFERENCE_CONTEXT;
        const ready = state === "ready";
        if (previous.ready === ready && sameReferences(previous.references, references)) {
          return current;
        }
        return {
          ...current,
          [selectedScope]: {
            references: references.map((reference) => ({ ...reference })),
            ready,
          },
        };
      });
    },
    [selectedScope, visit],
  );

  const selectedReferenceContext =
    (selectedScope && referenceDrafts[selectedScope]) || EMPTY_REFERENCE_CONTEXT;
  const selectedReferences = selectedReferenceContext.references;
  const selectedReferencesReady = selectedReferenceContext.ready;
  const candidates = useMemo(
    () => (selected ? (data?.candidates?.[selected.id] ?? []) : []),
    [data?.candidates, selected],
  );
  const parsedCandidates = useMemo(() => parseShotCandidates(candidates), [candidates]);
  const hasReadyCandidates = parsedCandidates.some(isConfirmableShotCandidate);
  const currentPreview =
    previewCandidate?.scope === selectedScope
      ? (parsedCandidates.find(
          (candidate) =>
            candidate.artifactId === previewCandidate.candidate.artifactId &&
            candidate.stage === previewCandidate.candidate.stage,
        ) ?? null)
      : null;
  const showSubject = useContext(SetStudioSubject);
  const scene = data?.scene;
  const discussion =
    focusedDiscussion?.scope === selectedScope ? focusedDiscussion.selection : null;
  const changeDiscussionContext = useCallback(
    (selection: DiscussionSelection | null) => {
      setFocusedDiscussion(selection && selectedScope ? { selection, scope: selectedScope } : null);
    },
    [selectedScope],
  );
  useLayoutEffect(() => {
    if (!showSubject) return;
    if (!scene || scene.id !== sceneId) {
      showSubject({ label: "场景范围待读取", context: {}, pending: true });
    } else {
      const shotIds = new Set(discussion?.shots.map((shot) => shot.id) ?? []);
      const relatedShots = shots.filter((shot) => shotIds.has(shot.id));
      const related = [
        ...(selected ? [selected] : []),
        ...relatedShots.filter((shot) => shot.id !== selected?.id),
      ];
      const assetIds = [
        ...new Set(
          discussion?.identities.flatMap((subject) =>
            subject.asset_id ? [subject.asset_id] : [],
          ) ?? [],
        ),
      ];
      const focusLabel = relatedShots.length
        ? ` · 关注镜头 ${relatedShots.map((shot) => shot.shot_number).join("、")}`
        : "";
      const identityLabel = discussion?.identities.length
        ? ` · 关注身份参考 ${discussion.identities.map((item) => item.label || "所选对象").join("、")}`
        : "";
      showSubject({
        label: selected
          ? `镜头 ${selected.shot_number} · ${scene.location_name}${focusLabel}${identityLabel}`
          : scene.location_name,
        context: {
          episode_id: scene.episode_id,
          selected_refs: [
            { kind: "scene", id: scene.id },
            ...related.map((shot) => ({ kind: "shot" as const, id: shot.id })),
            ...assetIds.map((id) => ({ kind: "asset" as const, id })),
          ],
        },
        expectedVersions: {
          ...(scene.version >= 1 ? { [`scene:${scene.id}`]: scene.version } : {}),
          ...Object.fromEntries(related.map((shot) => [`shot:${shot.id}`, shot.version])),
        },
        unsavedShot: Boolean(selected && designDirty),
      });
    }
  }, [showSubject, scene, sceneId, selected, designDirty, discussion, shots]);
  useLayoutEffect(() => () => showSubject?.(null), [showSubject]);
  const trace = (selected && data?.trace?.[selected.id]) || EMPTY_TRACE;
  const localDraft = selectedScope === null ? undefined : designDrafts[selectedScope];
  const designDraft = useMemo(
    () => (selected ? (localDraft ?? draftFromShot(selected)) : undefined),
    [localDraft, selected],
  );
  const updateReferenceLabel = useCallback(
    (before: string, after: string) => {
      if (activeVisit.current !== visit || selectedScope === null || !selected) return;
      setDesignDrafts((current) => {
        const draft = current[selectedScope] ?? draftFromShot(selected);
        return {
          ...current,
          [selectedScope]: {
            ...draft,
            image_prompt: replaceMentionLabel(draft.image_prompt, before, after),
            video_prompt: replaceMentionLabel(draft.video_prompt, before, after),
          },
        };
      });
    },
    [selected, selectedScope, visit],
  );
  const backToPreview = useCallback(() => {
    sceneHeader.current?.scrollIntoView({ block: "start" });
    sceneHeader.current
      ?.querySelector<HTMLButtonElement>('[data-testid="scene-inspector-jump"]')
      ?.focus({ preventScroll: true });
  }, []);
  const canvas = useMemo(
    () => (
      <SceneDiscussionStage
        key={`${projectId}:${sceneId}`}
        projectId={projectId}
        shots={shots}
        selectedShotId={selectedShotKey}
        subjects={selectedBindingRows}
        onOpenDirector={focusProjectDirector}
        onSelectShot={selectShot}
        onDiscussionContext={changeDiscussionContext}
      >
        <CinematicCanvas
          projectId={projectId}
          shot={selected}
          candidates={candidates}
          selectedCandidate={currentPreview}
          trace={trace}
        />
      </SceneDiscussionStage>
    ),
    [
      candidates,
      changeDiscussionContext,
      currentPreview,
      projectId,
      sceneId,
      selectShot,
      selected,
      selectedBindingRows,
      selectedShotKey,
      shots,
      trace,
    ],
  );

  const [storedDraft, setRecoverableDraft] = useState<StoredShotDraft | null>(null);
  const recoverableDraft =
    storedDraft?.projectId === projectId && storedDraft.shotId === selectedShotKey
      ? storedDraft
      : null;
  const [recoveryOpen, setRecoveryOpen] = useState(false);
  const [recoveryChoices, setRecoveryChoices] = useState<DraftConflictChoices>({});
  const [discardingRecovery, setDiscardingRecovery] = useState(false);
  const [recoveryError, setRecoveryError] = useState<string | null>(null);

  useEffect(() => {
    setRecoveryOpen(false);
    setRecoveryChoices({});
    setRecoveryError(null);
  }, [selected?.id, selected?.version]);

  useEffect(() => {
    if (!selectedShotKey) {
      setRecoverableDraft(null);
      return;
    }
    const stored = loadShotDraft(projectId, selectedShotKey);
    setRecoverableDraft(stored);
  }, [selectedShotKey, projectId]);

  const draftConflicts = useMemo(
    () => (selected && recoverableDraft ? detectDraftConflicts(selected, recoverableDraft) : null),
    [selected, recoverableDraft],
  );

  const handleRestoreDraft = useCallback(() => {
    if (!selected || selectedScope === null || !recoverableDraft) return;
    const conflicts = detectDraftConflicts(selected, recoverableDraft);
    if (conflicts.conflicts.some((item) => !recoveryChoices[item.field])) {
      setRecoveryOpen(true);
      return;
    }
    const restored = restoreShotDraft(selected, recoverableDraft, recoveryChoices);
    setDesignDrafts((current) => ({
      ...current,
      [selectedScope]: restored,
    }));
    clearShotDraft(projectId, selected.id);
    const serverDraft = shotDraftFromServer(selected);
    const hasLocalChanges = JSON.stringify(restored) !== JSON.stringify(serverDraft);
    if (hasLocalChanges) {
      saveShotDraft(projectId, selected.id, selected.version, restored, serverDraft);
    }
    setDesignDirty(hasLocalChanges);
    setRecoveryOpen(false);
    setRecoverableDraft(null);
  }, [selected, selectedScope, recoverableDraft, recoveryChoices, projectId, setDesignDirty]);

  const handleDiscardDraft = useCallback(async () => {
    if (!selected || selectedScope === null) return;
    setDiscardingRecovery(true);
    setRecoveryError(null);
    try {
      await discardStoredShotDraft(projectId, selected.id, recoverableDraft?.draft.suggestion);
    } catch (error) {
      if (activeVisit.current === visit) {
        setRecoveryError(error instanceof Error ? error.message : "放弃失败，草稿已保留。");
      }
      return;
    } finally {
      setDiscardingRecovery(false);
    }
    if (activeVisit.current !== visit) return;
    setRecoverableDraft(null);
    setDesignDrafts((current) => {
      if (!(selectedScope in current)) return current;
      const next = { ...current };
      delete next[selectedScope];
      return next;
    });
    setDesignDirty(false);
  }, [selected, selectedScope, projectId, recoverableDraft, setDesignDirty, visit]);

  return (
    <div className="qc-scene-workspace" data-testid="scene-workspace">
      <header ref={sceneHeader} className="qc-scene-header">
        <div className="qc-scene-context" data-testid="scene-context">
          <a
            className="qc-scene-back"
            href={projectWorkspaceHref(projectId, { tool: "production", focus: "structure" })}
            aria-label="返回全片分镜总览"
            onClick={(event) => {
              if (onOpenOverview) {
                event.preventDefault();
                onOpenOverview();
              }
            }}
          >
            ← 全片分镜
          </a>
          <span className="director-stage-kicker">分镜</span>
          <h1>{data?.scene.location_name ?? "场景"}</h1>
          <span>
            {data?.scene.episode_number}.{data?.scene.scene_number} ·{" "}
            {timeOfDayLabel(data?.scene.time_of_day)}
          </span>
          {data?.scene.synopsis && <p>{data.scene.synopsis}</p>}
        </div>
        <div className="qc-scene-header-actions">
          <span className="df-num">{shots.length} 个镜头</span>
          <Button
            className="df-scene-compact-jump"
            data-testid="scene-inspector-jump"
            disabled={!selected}
            onClick={() => requestFocus("design")}
          >
            编辑镜头
          </Button>
          <Button
            tone="ghost"
            data-testid="scene-animatic-play-btn"
            onClick={() => setAnimaticOpen(true)}
          >
            场景连播
          </Button>
          <a
            className="qc-overview-primary"
            href={editingReturnHref ?? projectWorkspaceHref(projectId, { tool: "editing" })}
            data-testid="scene-edit-entry"
            onClick={(event) => {
              if (onOpenEditing) {
                event.preventDefault();
                onOpenEditing();
              }
            }}
          >
            {editingReturnHref ? "返回剪辑" : "进入剪辑"}
          </a>
        </div>
      </header>

      {recoverableDraft && selected && (
        <Alert
          type={draftConflicts?.hasConflict ? "warning" : "info"}
          showIcon
          style={{ margin: "8px 16px" }}
          data-testid="recoverable-draft-banner"
          title={
            draftConflicts?.hasConflict
              ? "发现未保存的本地草稿（服务端已有更新）"
              : "发现未保存的本地草稿"
          }
          description={
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
              <span>
                镜头 {selected.shot_number} 在本地保留了上次未提交的设计修改。
                {draftConflicts?.hasConflict && (
                  <span style={{ color: "var(--color-warning, #d46b08)", marginLeft: 8 }}>
                    服务端已有新版本（v{selected.version}，草稿基线 v
                    {recoverableDraft.baselineVersion}），请核对以下字段：
                    {draftConflicts.conflicts.map((c) => c.label).join("、")}。
                  </span>
                )}
              </span>
              <div style={{ display: "flex", gap: "8px" }}>
                <Button
                  size="small"
                  tone="ghost"
                  disabled={discardingRecovery}
                  onClick={() => void handleDiscardDraft()}
                >
                  放弃本地草稿
                </Button>
                <Button
                  size="small"
                  tone={draftConflicts?.hasConflict ? "danger" : "primary"}
                  disabled={discardingRecovery}
                  onClick={handleRestoreDraft}
                >
                  {draftConflicts?.hasConflict ? "核对并恢复草稿" : "恢复草稿"}
                </Button>
              </div>
              {recoveryError && <span role="alert">{recoveryError}</span>}
            </div>
          }
        />
      )}

      <Dialog
        open={recoveryOpen && Boolean(recoverableDraft)}
        title="核对草稿冲突"
        onClose={() => setRecoveryOpen(false)}
        testId="shot-draft-recovery-dialog"
        actions={
          <Button
            tone="primary"
            onClick={handleRestoreDraft}
            disabled={draftConflicts?.conflicts.some((item) => !recoveryChoices[item.field])}
          >
            恢复选定修改到草稿
          </Button>
        }
      >
        <p>仅恢复选定字段，保存前不会修改服务端。服务端版本再次变化时须重新核对。</p>
        {draftConflicts?.conflicts.map((item) => (
          <section key={item.field}>
            <strong>{item.label}</strong>
            {recoverableDraft?.baseline && (
              <p>编辑原值：{JSON.stringify(item.baselineValue) ?? "未设置"}</p>
            )}
            <p>本地草稿：{JSON.stringify(item.localValue) ?? "未设置"}</p>
            <p>服务端值：{JSON.stringify(item.serverValue) ?? "未设置"}</p>
            <Field>
              选择 {item.label}
              <Select
                aria-label={`恢复字段 ${item.field}`}
                value={recoveryChoices[item.field] ?? ""}
                onChange={(value) =>
                  setRecoveryChoices((current) => ({
                    ...current,
                    [item.field]: value as "local" | "server",
                  }))
                }
              >
                <option value="" disabled>
                  请选择
                </option>
                <option value="server">采用服务端值</option>
                <option value="local">保留本地修改</option>
              </Select>
            </Field>
          </section>
        ))}
      </Dialog>

      {data && selectedShotId !== null && !selected && (
        <p role="alert">目标镜头不在此场景，请重新选择镜头。</p>
      )}
      {workspace.isError && (
        <Alert
          data-testid="scene-sync-error"
          role="note"
          type="error"
          showIcon
          description={
            <>
              {data
                ? `连接中断，状态待同步：${String(workspace.error)}`
                : `无法读取场景工作区：${String(workspace.error)}`}
            </>
          }
        />
      )}
      {data && hasActiveSceneRuns(data.trace as Record<string, unknown[]>) && (
        <p className="qc-scene-sync" data-testid="scene-active-sync" role="status">
          正在生成，完成后会自动更新。
        </p>
      )}
      {workspace.isLoading && !data && (
        <p className="qc-scene-loading" data-testid="scene-workspace-loading">
          正在加载画面…
        </p>
      )}

      <div className="df-scene-layout" data-selected-shot-id={selectedShotKey ?? undefined}>
        <div className="df-scene-main" data-testid="scene-stage">
          {canvas}
          <div ref={trayAnchor}>
            <ShotCandidateTray
              key={selectedScope}
              projectId={projectId}
              shot={selected}
              candidates={candidates}
              references={selectedReferences}
              selectedCandidate={currentPreview}
              expanded={trayExpanded ?? hasReadyCandidates}
              onToggleExpanded={() => setTrayExpanded((value) => !(value ?? hasReadyCandidates))}
              onPreviewCandidate={(candidate) => {
                if (activeVisit.current !== visit) return;
                setPreviewCandidate(
                  candidate && selectedScope ? { scope: selectedScope, candidate } : null,
                );
              }}
              onConfirmed={async () => {
                if (activeVisit.current === visit) setPreviewCandidate(null);
                await workspace.refetch();
              }}
            />
          </div>
          <ShotStrip
            projectId={projectId}
            shots={shots}
            selectedShotId={selectedShotKey}
            onSelectShot={selectShot}
            expanded={stripExpanded}
            onToggleExpanded={() => setStripExpanded((value) => !value)}
            traceByShot={(data?.trace ?? {}) as Record<string, unknown[]>}
          />
          <ShotContinuityCompare
            projectId={projectId}
            shots={shots}
            shotId={selectedShotKey}
            candidate={currentPreview}
            bindings={selectedBindingRows}
          />
          <Disclosure title="批量制作" compact lazy>
            <BatchFillActions projectId={projectId} sceneId={sceneId} />
          </Disclosure>
        </div>
        <ShotInspector
          projectId={projectId}
          shot={selected}
          references={selectedReferences}
          referencesReady={selectedReferencesReady}
          trace={trace}
          candidates={parsedCandidates}
          onResolutionChange={updateReferenceResolution}
          onExecuted={handleExecuted}
          onReviewCandidates={reviewCandidates}
          designDirty={designDirty}
          onDesignDirtyChange={updateDesignDirty}
          designDraft={designDraft}
          onDesignDraftChange={updateDesignDraft}
          onReferenceLabelChanged={updateReferenceLabel}
          suggestionDraft={suggestionDraft}
          onApplySuggestionDraft={applySuggestionDraft}
          onDesignSaved={handleDesignSaved}
          onFactsChanged={handleFactsChanged}
          focusRequest={focusRequest}
          onBackToPreview={backToPreview}
        />
      </div>
      {pendingShotId !== null && (
        <UnsavedChangesDialog
          title="切换镜头前先处理当前草稿"
          detail="当前镜头有未保存的设计。返回保存可继续编辑；放弃后才会切换，草稿不会带到下一个镜头。"
          discardLabel="放弃并切换"
          onReturnToSave={() => {
            setPendingSwitch(null);
            requestFocus("generate");
          }}
          onDiscard={async () => {
            if (selectedShotKey !== null && selectedScope !== null) {
              await discardStoredShotDraft(projectId, selectedShotKey, designDraft?.suggestion);
              if (activeVisit.current !== visit) return;
              setDesignDrafts((current) => {
                const next = { ...current };
                delete next[selectedScope];
                return next;
              });
            }
            setDesignDirty(false);
            setSuggestionDraft(null);
            if (routeShotId === undefined) setLocalShotId(pendingShotId);
            setFocusedDiscussion(null);
            onSelectedShotChange?.(pendingShotId);
            setPreviewCandidate(null);
            setPendingSwitch(null);
          }}
        />
      )}
      <Dialog
        open={animaticOpen}
        title={`场景连播 · ${data?.scene.location_name ?? "预览"}`}
        size="wide"
        onClose={() => setAnimaticOpen(false)}
        testId="scene-animatic-player-dialog"
      >
        <SceneAnimaticPreview
          projectId={projectId}
          shots={shots}
          candidates={data?.candidates}
          dialogueTracks={data?.dialogue_tracks}
          onSelectShot={(shotId) => {
            selectShot(shotId);
            setAnimaticOpen(false);
          }}
        />
      </Dialog>
    </div>
  );
}
