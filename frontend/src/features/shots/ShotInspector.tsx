import {
  memo,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";

import {
  AssetReferencePicker,
  type ReferenceResolutionState,
} from "../../components/assets/AssetReferencePicker";
import { Button, Disclosure } from "../../components/ui";
import { SetShotDirectorScope } from "../../components/workstation/ShotDirectorScope";
import { getSelectedWorkspaceId } from "../../lib/navigationPreferences";
import { CreativeCapabilitiesPanel } from "../production/CreativeCapabilitiesPanel";
import { ShotDirectorSuggestionPanel } from "../director/ShotDirectorSuggestionPanel";
import { focusProjectDirector } from "../../components/workstation/projectNavigation";
import {
  ShotDesignPanel,
  type ShotDesignDraft,
  type ShotDesignPanelHandle,
} from "./ShotDesignPanel";
import { ShotDetailsBody } from "./ShotDetailsPanel";
import { ShotProductionActions } from "./ShotProductionActions";
import { parseDirectorState } from "./shotDraftStorage";
import { configuredVideoMode, shotGenerationSettings, shotVideoSettings } from "./shotNextAction";
import { useShotProductionQueries } from "./shotProductionQueries";
import type { ShotExecutionReference, ShotLite } from "./api";
import type { ShotCandidate } from "./shotCandidates";
import "./shot-inspector.css";

/** Sections that a deep link or the canvas can open on arrival. */
export type InspectorFocus = "design" | "generate" | "prompts" | "director" | null;

type ShotInspectorProps = {
  projectId: string;
  shot: ShotLite | null;
  references: ShotExecutionReference[];
  referencesReady: boolean;
  trace: unknown[];
  candidates: ShotCandidate[];
  onResolutionChange: (
    state: ReferenceResolutionState,
    references: ShotExecutionReference[],
  ) => void;
  onExecuted: () => void | Promise<void>;
  onReviewCandidates: () => void;
  designDirty: boolean;
  onDesignDirtyChange: (dirty: boolean) => void;
  designDraft?: ShotDesignDraft;
  onDesignDraftChange: (draft: ShotDesignDraft) => void;
  onReferenceLabelChanged?: (before: string, after: string) => void;
  suggestionDraft: ShotDesignDraft | null;
  onApplySuggestionDraft: (draft: ShotDesignDraft | null) => void;
  onDesignSaved: () => void | Promise<void>;
  onFactsChanged: () => void | Promise<void>;
  /** Bumps whenever something asks for a section; the latest request wins. */
  focusRequest?: { focus: InspectorFocus; revision: number } | null;
  onBackToPreview?: () => void;
};

/**
 * The single right-hand inspector of the selected Shot.
 *
 * Organised around the Shot, not around tools: what the frame shows, who is
 * in it, how the camera moves, then one primary next step. Prompts, suggestions,
 * voice and execution details are on-demand disclosures. All
 * facts still come from the SceneWorkspace read; drafts stay Scene-owned.
 */
export const ShotInspector = memo(function ShotInspector({
  projectId,
  shot,
  references,
  referencesReady,
  trace,
  candidates,
  onResolutionChange,
  onExecuted,
  onReviewCandidates,
  designDirty,
  onDesignDirtyChange,
  designDraft,
  onDesignDraftChange,
  onReferenceLabelChanged,
  suggestionDraft,
  onApplySuggestionDraft,
  onDesignSaved,
  onFactsChanged,
  focusRequest,
  onBackToPreview,
}: ShotInspectorProps) {
  const shotScope = shot ? `${projectId}:${shot.id}` : null;
  const root = useRef<HTMLElement>(null);
  const design = useRef<ShotDesignPanelHandle>(null);
  const [openScope, setOpenScope] = useState(shotScope);
  const [directorOpen, setDirectorOpen] = useState(false);
  const [detailsOpen, setDetailsOpen] = useState(false);
  const [promptsOpen, setPromptsOpen] = useState(focusRequest?.focus === "prompts");
  if (openScope !== shotScope) {
    setOpenScope(shotScope);
    setDirectorOpen(false);
    setDetailsOpen(false);
    setPromptsOpen(false);
  }
  const handledFocus = useRef<number | null>(null);
  const changePromptsOpen = useCallback(
    (open: boolean) => {
      if (!open && focusRequest?.focus === "prompts") {
        handledFocus.current = focusRequest.revision;
      }
      setPromptsOpen(open);
    },
    [focusRequest],
  );
  const currentVisit = useRef<symbol | null>(null);
  const currentDirty = useRef(designDirty);
  const setShotDirectorScope = useContext(SetShotDirectorScope);
  const lastFrameCount = references.filter(
    (reference) => reference.purpose === "last_frame",
  ).length;
  const readMode = useMemo(() => {
    let draftState = designDraft?.director_state ?? shot?.director_state ?? null;
    if (designDraft?.director_state_text !== undefined) {
      try {
        draftState = parseDirectorState(designDraft.director_state_text);
      } catch {
        draftState = null;
      }
    }
    return configuredVideoMode(shotVideoSettings(shotGenerationSettings(draftState)).mode_id, {
      hasFormalKeyframe: Boolean(shot?.formal_keyframe_artifact_id),
      lastFrameCount,
    });
  }, [designDraft, shot?.director_state, shot?.formal_keyframe_artifact_id, lastFrameCount]);
  // These facts have project, workspace and mode identities. The observer can
  // stay mounted even as the form and its per-shot operations change identity.
  const productionQueries = useShotProductionQueries(
    projectId,
    getSelectedWorkspaceId(),
    readMode,
    Boolean(shot),
  );

  const handleSaved = useCallback(async () => {
    onApplySuggestionDraft(null);
    await onDesignSaved();
  }, [onApplySuggestionDraft, onDesignSaved]);

  useLayoutEffect(() => {
    currentVisit.current = Symbol(shotScope ?? undefined);
    return () => {
      currentVisit.current = null;
    };
  }, [shotScope]);

  useLayoutEffect(() => {
    currentDirty.current = designDirty;
  }, [designDirty, shotScope]);

  useLayoutEffect(() => {
    if (!setShotDirectorScope) return;
    if (!shot) {
      setShotDirectorScope(null);
      return;
    }
    const visit = currentVisit.current;
    setShotDirectorScope({
      shot,
      dirty: designDirty,
      onApplied: () => {
        if (currentVisit.current !== visit) return;
        if (!currentDirty.current && design.current?.acceptExternalSave()) void handleSaved();
        else void onFactsChanged();
      },
    });
  }, [setShotDirectorScope, shot, shotScope, designDirty, handleSaved, onFactsChanged]);
  useLayoutEffect(() => () => setShotDirectorScope?.(null), [setShotDirectorScope]);

  // Deep links (?tool=…) and canvas entries reveal one section and bring it
  // into view. Nothing here writes a fact.
  useEffect(() => {
    if (!shotScope || !focusRequest?.focus || !root.current) return;
    if (handledFocus.current === focusRequest.revision) return;
    const focus = focusRequest.focus;
    if (focus === "prompts") {
      if (!promptsOpen) {
        setPromptsOpen(true);
        return;
      }
      const section = root.current.querySelector<HTMLElement>(
        '[data-testid="shot-design-prompts"]',
      );
      if (!section) return;
      // The disclosure mounts its editor lazily and animates its height.
      const observer = new ResizeObserver(() => {
        const prompt = section.querySelector<HTMLTextAreaElement>("textarea");
        if (
          !prompt?.offsetHeight ||
          prompt.getBoundingClientRect().bottom > section.getBoundingClientRect().bottom
        ) {
          return;
        }
        handledFocus.current = focusRequest.revision;
        prompt.scrollIntoView?.({ block: "center" });
        observer.disconnect();
      });
      observer.observe(section);
      return () => observer.disconnect();
    }
    handledFocus.current = focusRequest.revision;
    if (focus === "design") {
      root.current.scrollIntoView?.({ block: "start" });
      root.current
        .querySelector<HTMLTextAreaElement>('textarea[aria-label="画面描述"]')
        ?.focus({ preventScroll: true });
      return;
    }
    if (focus === "director") setDirectorOpen(true);
    const target = root.current.querySelector<HTMLElement>(
      focus === "generate"
        ? '[data-testid="shot-production-actions"]'
        : '[data-testid="shot-inspector-director"]',
    );
    target?.scrollIntoView?.({ block: "nearest" });
  }, [focusRequest, promptsOpen, shotScope]);

  if (!shot) {
    return (
      <aside className="df-inspector" data-testid="shot-inspector" aria-label="当前镜头">
        <p className="df-inspector-empty">从下方选择一个镜头。</p>
      </aside>
    );
  }

  return (
    <aside
      ref={root}
      className="df-inspector"
      data-testid="shot-inspector"
      data-shot-id={shot.id}
      aria-label={`镜头 ${shot.shot_number}`}
    >
      <header className="df-inspector-header">
        <h2>镜头 {shot.shot_number}</h2>
        {onBackToPreview && (
          <Button className="df-scene-compact-jump" tone="ghost" onClick={onBackToPreview}>
            返回预览
          </Button>
        )}
        {designDirty ? (
          <span className="df-status warn" data-testid="shot-design-dirty" role="status">
            未保存
          </span>
        ) : (
          <span className="df-status ok" data-testid="shot-design-saved-state" role="status">
            已保存
          </span>
        )}
      </header>

      <ShotDesignPanel
        ref={design}
        projectId={projectId}
        shot={shot}
        draft={designDraft}
        onDraftChange={onDesignDraftChange}
        applyDraft={suggestionDraft}
        onSaved={handleSaved}
        onDirtyChange={onDesignDirtyChange}
        lastFrameCount={lastFrameCount}
        references={
          <AssetReferencePicker
            key={`references:${shotScope}`}
            projectId={projectId}
            shotId={shot.id}
            onResolutionChange={onResolutionChange}
            onLabelChanged={onReferenceLabelChanged}
          />
        }
        promptsOpen={promptsOpen}
        onPromptsOpenChange={changePromptsOpen}
        production={(control) => (
          <ShotProductionActions
            key={`production:${shotScope}`}
            projectId={projectId}
            shot={shot}
            references={references}
            referencesReady={referencesReady}
            promptReferencesReady={control.promptReferencesReady}
            dirty={control.dirty}
            configuredVideoMode={control.videoMode}
            projectQueries={productionQueries}
            onVideoModeChange={control.setVideoMode}
            trace={trace}
            candidates={candidates}
            onExecuted={onExecuted}
            onSave={control.save}
            saving={control.saving}
            onReviewCandidates={onReviewCandidates}
            onOpenDetails={() => setDetailsOpen(true)}
            onDirectorDelegated={() => setDirectorOpen(true)}
          />
        )}
      />

      <Disclosure
        compact
        title="镜头建议"
        description="查看本镜头的建议和执行回执"
        testId="shot-inspector-director"
        open={directorOpen}
        onOpenChange={(open) => {
          setDirectorOpen(open);
          if (open) focusProjectDirector();
        }}
      >
        {directorOpen && (
          <>
            <ShotDirectorSuggestionPanel
              key={`suggestion:${shotScope}`}
              projectId={projectId}
              shot={shot}
              dirty={designDirty}
              onApplyDraft={onApplySuggestionDraft}
            />
            <Disclosure compact className="df-inspector-subsection" title="创作手法">
              <CreativeCapabilitiesPanel
                key={`methods:${shotScope}`}
                projectId={projectId}
                shotId={shot.id}
              />
            </Disclosure>
          </>
        )}
      </Disclosure>

      <Disclosure
        compact
        title="详情"
        testId="shot-inspector-details"
        open={detailsOpen}
        onOpenChange={setDetailsOpen}
      >
        {detailsOpen && <ShotDetailsBody projectId={projectId} shot={shot} trace={trace} />}
      </Disclosure>
    </aside>
  );
});
