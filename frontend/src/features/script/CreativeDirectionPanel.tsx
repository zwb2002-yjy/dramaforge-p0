import { projectWorkspaceHref } from "../../lib/workspaceRoutes";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  useEffect,
  useLayoutEffect,
  useContext,
  useRef,
  useState,
  useMemo,
  useCallback,
  useSyncExternalStore,
  type MutableRefObject,
  type ReactNode,
  type RefObject,
  type SetStateAction,
} from "react";

import {
  ApiError,
  artifactVisionPreviewUrl,
  fileVisionPreviewUrl,
  publicVisionPreviewUrl,
} from "../../lib/api";
import { MoreHorizontal, Send, Sparkle, UserRound } from "lucide-react";
import {
  ProjectDirectorDraftContext,
  StudioSelection,
  StudioSubjectContext,
} from "../../components/workstation/StudioSelection";
import type { ShotDirectorScope } from "../../components/workstation/ShotDirectorScope";
import type { DirectorGoalFocus } from "../../components/workstation/projectChatLayout";
import { StudioMediaThumbnail } from "../../components/workstation/StudioMediaThumbnail";
import {
  ActionLink,
  Button,
  Dialog,
  Disclosure,
  Dropdown,
  ExternalLink,
  Field,
  Textarea,
} from "../../components/ui";
import { ContentFields } from "../research/ResearchContent";
import {
  ConversationGoalCard,
  DeliveryGoals,
  type DeliveredFilmBase,
  type GoalDeliveryRevision,
  type GoalDiscussion,
} from "../director/DeliveryGoals";
import {
  agentAdvisoryLabel,
  agentErrorCode,
  agentErrorMessage,
  agentInterjectionLabel,
  agentTurnFailureMessage,
} from "../director/agentPanelLabels";
import { useDeliveryGoal, useProjectDirectorThread } from "../director/deliveryGoalQueries";
import { AgentProposalCard } from "../director/AgentProposalCard";
import { DirectorAgentPanel } from "../director/DirectorAgentPanel";
import { discussionTarget, questionTarget, sameTarget } from "../director/discussionTarget";
import { ShotSpeakerChooser } from "../director/ShotSpeakerChooser";
import {
  SHOT_SPEAKER_REQUEST,
  savedSpeakerChoices,
  type SavedSpeakerChoice,
} from "../director/savedDialogueSpeaker";
import {
  DirectorMemoryNotes,
  DirectorMemoryOutcome,
  DirectorMemoryScope,
} from "../director/DirectorMemory";
import { DirectorQuestionChoices } from "../director/DirectorQuestionChoices";
import { StoryCastProposalCard } from "../director/StoryCastProposalCard";
import { DirectorTurnUsage, DirectorWorkTrace } from "../director/DirectorWorkTrace";
import { useDirectorTurnStream } from "../director/useDirectorTurnStream";
import { CitationLinks } from "../knowledge/SourceExcerptDrawer";
import { reviewTargetHref } from "../review/reviewTarget";
import { ProjectAgentActivity } from "../director/ProjectAgentActivity";
import { queryKeys } from "../../lib/queryKeys";
import {
  getDirectorAgentRequest,
  getDirectorTurn,
  openProjectDirectorThread,
  promoteDirectorMemory,
  readDirectorAgentThread,
  removeDirectorPersonalCreativeSkill,
  saveDirectorPersonalCreativeSkill,
  sendDirectorAgentMessage,
  sendDirectorInterjection,
  stopDirectorAgentTurn,
  retryDirectorAgentTurn,
  withdrawDirectorMemoryPromotion,
  isDirectorTargetChanged,
} from "../director/api";
import { fetchCurrentUser } from "../access/api";
import {
  getSelectedWorkspaceId,
  subscribeSelectedWorkspaceId,
} from "../../lib/navigationPreferences";
import {
  fetchCreativeDirection,
  saveCreativeDirection,
  type DirectionComparison,
  type StoryDirectionOption,
} from "./api";
import { ResearchExcerptPreviewCard } from "../research/ResearchExcerptPreviewCard";
import { StoryDirectionComparison, DirectionDiscussionSource } from "./StoryDirectionComparison";
import {
  compareDirectionPrompt,
  directionRejections,
  directionsInReply,
  emptyDirection,
} from "./storyDirectionOptions";
import type { components } from "../../shared/api/generated";
import "./creative-direction.css";

type CreativeDirectionPanelProps = {
  onPlanReadyChange?: (ready: boolean) => void;
  templateDraft?: { id: number; text: string } | null;
  projectId: string;
  projectWorkspaceId?: string;
  goal?: string;
  goalFocus?: DirectorGoalFocus | null;
  canFocusGoal?: boolean;
  focusOnAttachment?: boolean;
  shotScope?: ShotDirectorScope | null;
  onOpenModelSettings?: () => void;
};
type ConversationInput = Omit<components["schemas"]["AgentRequest"], "request_key">;

function sameDelivery(left: DeliveredFilmBase, right: DeliveredFilmBase) {
  return (
    left.master_run_id === right.master_run_id &&
    left.plan_id === right.plan_id &&
    left.plan_hash === right.plan_hash &&
    left.plan_revision === right.plan_revision
  );
}

function readDeliveryDraft(key: string | null): GoalDeliveryRevision | null {
  if (!key) return null;
  try {
    const draft = JSON.parse(sessionStorage.getItem(key) ?? "null") as GoalDeliveryRevision | null;
    const base = draft?.base;
    if (
      typeof draft?.goal !== "string" ||
      typeof draft.source_thread_id !== "string" ||
      typeof base?.master_run_id !== "string" ||
      typeof base.plan_id !== "string" ||
      typeof base.plan_hash !== "string" ||
      !/^[a-f0-9]{64}$/.test(base.plan_hash) ||
      !Number.isInteger(base.plan_revision) ||
      base.plan_revision < 1
    )
      return null;
    return draft;
  } catch {
    return null;
  }
}

function readGoalDraftId(key: string | null): string | null {
  try {
    return key ? sessionStorage.getItem(key) || null : null;
  } catch {
    return null;
  }
}

function readPendingMessage(key: string): ConversationInput | null {
  try {
    return JSON.parse(sessionStorage.getItem(`${key}:body`) ?? "null") as ConversationInput | null;
  } catch {
    return null;
  }
}

interface PendingDirectorRetry {
  workspace: string | null;
  owner: string;
  thread: string;
  turn: string;
  key: string;
  revision: number;
  confirmUnknown: boolean;
}

function storedRetry(
  key: string,
  request: string | null,
  thread: string | null,
  owner: string | undefined,
  workspace: string | null,
): PendingDirectorRetry | null {
  if (!thread || !request) return null;
  try {
    const value = JSON.parse(sessionStorage.getItem(key + ":retry") ?? "null");
    return value?.thread === thread &&
      value.key === request &&
      value.owner === owner &&
      value.workspace === workspace &&
      typeof value.turn === "string" &&
      Number.isInteger(value.revision) &&
      typeof value.confirmUnknown === "boolean"
      ? value
      : null;
  } catch {
    return null;
  }
}

const MEDIA_PROMPTS = [
  { label: "修改画面", text: "我想修改当前画面的" },
  { label: "调整风格", text: "我想把当前画面的风格调整为" },
  { label: "继续优化", text: "请在当前画面的基础上继续优化，重点是" },
];

const STORY_PROMPTS = [
  { label: "讨论构思", text: "我想和你讨论这个构思" },
  { label: "调整风格", text: "我希望这个项目的风格是" },
  { label: "完善故事", text: "请帮我完善故事，重点是" },
];

/** A submission whose outcome the transport cannot resolve may still have been billed. */
const INDETERMINATE_TRANSPORT = new Set(["unknown_submission", "submission_started"]);
const indeterminateTransport = (status: unknown) =>
  typeof status === "string" && INDETERMINATE_TRANSPORT.has(status);

// The Director reads "today" and "tomorrow" in the user's own clock.
const userClock = () => ({ utc_offset_minutes: 0 - new Date().getTimezoneOffset() });

function directorRequestKey(kind: "answer" | "direction" | "interject") {
  // LAN HTTP supports getRandomValues, but not randomUUID.
  const nonce = Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) =>
    byte.toString(16).padStart(2, "0"),
  ).join("");
  return `${kind}:${nonce}`;
}

function DirectionReplyActions({
  text,
  onCompare,
}: {
  text: string;
  onCompare: (options: StoryDirectionOption[]) => void;
}) {
  const options = directionsInReply(text);
  return options ? (
    <Button tone="ghost" onClick={() => onCompare(options)}>
      比较这组方向
    </Button>
  ) : null;
}

function DirectorTranscript({
  projectId,
  transcript,
  followLatest,
  latest,
  busy,
  children,
}: {
  projectId: string;
  transcript: RefObject<HTMLDivElement>;
  followLatest: MutableRefObject<boolean>;
  latest: boolean;
  busy: boolean;
  children: ReactNode;
}) {
  const content = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const list = transcript.current;
    const body = content.current;
    if (!list || !body || typeof ResizeObserver === "undefined") return;
    const sizes = new Map<Element, { width: number; height: number }>();
    const observer = new ResizeObserver((entries) => {
      let changed = false;
      for (const entry of entries) {
        const { width, height } = entry.contentRect;
        const previous = sizes.get(entry.target);
        if (previous?.width !== width || previous?.height !== height) {
          sizes.set(entry.target, { width, height });
          changed = true;
        }
      }
      const viewport = sizes.get(list);
      const contents = sizes.get(body);
      if (
        changed &&
        latest &&
        followLatest.current &&
        viewport &&
        contents &&
        viewport.height > 0
      ) {
        // ResizeObserver supplies the completed layout: no scrollHeight read on selection renders.
        list.scrollTop = Math.max(0, contents.height - viewport.height);
      }
    });
    observer.observe(list);
    observer.observe(body);
    return () => observer.disconnect();
  }, [projectId, transcript, followLatest, latest]);
  return (
    <div
      className="institution-conversation"
      aria-label="项目对话记录"
      role="log"
      aria-busy={busy}
      tabIndex={0}
      ref={transcript}
      onWheel={(event) => {
        if (event.deltaY < 0) followLatest.current = false;
      }}
      onKeyDown={(event) => {
        if (
          event.target === event.currentTarget &&
          ["ArrowUp", "PageUp", "Home"].includes(event.key)
        ) {
          followLatest.current = false;
        }
      }}
      onScroll={(event) => {
        const el = event.currentTarget;
        followLatest.current = latest && el.scrollHeight - el.scrollTop - el.clientHeight < 32;
      }}
    >
      <div className="institution-conversation-content" ref={content}>
        {children}
      </div>
    </div>
  );
}

/**
 * Project creative direction plus a project-scoped Director discussion.
 *
 * The note is user-authored context for the story brief; the discussion reuses
 * the existing agent thread (one per project scope) and only copies an
 * assistant message into the draft when the user explicitly adopts it.
 */
export function CreativeDirectionPanel(props: CreativeDirectionPanelProps) {
  const workspace = useSyncExternalStore(subscribeSelectedWorkspaceId, getSelectedWorkspaceId);
  return (
    <ProjectDiscussion
      key={JSON.stringify([props.projectId, workspace])}
      {...props}
      workspaceId={workspace}
    />
  );
}

function ProjectDiscussion({
  workspaceId,
  projectId,
  onPlanReadyChange,
  templateDraft,
  projectWorkspaceId,
  goal,
  goalFocus,
  canFocusGoal = true,
  focusOnAttachment,
  shotScope,
  onOpenModelSettings,
}: CreativeDirectionPanelProps & { workspaceId: string | null }) {
  const modelSettingsHref = projectWorkspaceHref(projectId, {
    settings: "models",
    settingsProject: true,
  });
  const workspaceMatches = !projectWorkspaceId || workspaceId === projectWorkspaceId;
  const studio = useContext(StudioSelection);
  const selectedSubject = useContext(StudioSubjectContext);
  const selection = workspaceMatches ? studio?.attachment : null;
  const selectedPart = selection && "part" in selection ? selection.part : null;
  const selectedReview = selection && "frameReview" in selection ? selection.frameReview : null;
  const discussion =
    selection && ("research_ref" in selection || "knowledge_ref" in selection) ? selection : null;
  const knowledge = discussion && "knowledge_ref" in discussion ? discussion : null;
  const research = discussion && "research_ref" in discussion ? discussion : null;
  const excerptPreview = research?.excerptPreview;
  const subject = workspaceMatches ? selectedSubject : null;
  const scopedShot = subject?.context.selected_refs?.find((ref) => ref.kind === "shot")?.id;
  const media =
    // A shot-scoped thread only shows that shot's media. A project-level thread may
    // reference whatever surface the creator is looking at (review player, tray).
    !workspaceMatches || (scopedShot && studio?.media?.shotId !== scopedShot)
      ? null
      : studio?.media;
  const preview = selection ? null : media;
  const shotDirty = Boolean(subject?.unsavedShot);
  const scopePending = Boolean(subject?.pending);
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(false);
  const [compareOpen, setCompareOpen] = useState(false);
  const [edit, setEdit] = useState<{
    text: string;
    baseVersion: number;
    comparison?: DirectionComparison | null;
  } | null>(null);
  const [comparison, setComparison] = useState<{
    options: StoryDirectionOption[];
    selected: number | null;
    baseVersion: number;
    sourceMessageId: string | null;
    rejectionDrafts: Record<number, string>;
  } | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const storageKey = `df.project.director.${projectId}`;
  const [openedThread, setOpenedThread] = useState<string | null>(null);
  const discovery = useProjectDirectorThread(projectId, workspaceMatches);
  const existingThread =
    discovery.data?.scope_type === "project" && discovery.data.scope_entity_id === projectId
      ? discovery.data.id
      : null;
  const threadId = workspaceMatches ? (existingThread ?? openedThread) : null;
  const user = useQuery({
    queryKey: queryKeys.auth.currentUser(),
    queryFn: fetchCurrentUser,
    retry: false,
  });
  const userId = user.data?.id;
  const draftKey =
    workspaceMatches && userId && workspaceId
      ? `${storageKey}.${userId}.${workspaceId}.draft`
      : null;
  const composerReady = !projectWorkspaceId || Boolean(draftKey);
  const deliveredDraftKey = draftKey ? `${draftKey}.delivered-film-base` : null;
  const restoredDelivery = useMemo(() => readDeliveryDraft(deliveredDraftKey), [deliveredDraftKey]);
  const [deliveryDraft, setDeliveryDraft] = useState<{
    key: string | null;
    target: GoalDeliveryRevision | null;
  } | null>(null);
  const deliveredRevision = workspaceMatches
    ? deliveryDraft?.key === deliveredDraftKey
      ? deliveryDraft.target
      : restoredDelivery
    : null;
  const setDeliveredRevision = useCallback(
    (target: GoalDeliveryRevision | null) => {
      setDeliveryDraft({ key: deliveredDraftKey, target });
      if (!deliveredDraftKey) return;
      if (target) sessionStorage.setItem(deliveredDraftKey, JSON.stringify(target));
      else sessionStorage.removeItem(deliveredDraftKey);
    },
    [deliveredDraftKey],
  );
  const restored = useMemo(
    () => (draftKey ? (sessionStorage.getItem(draftKey) ?? "") : ""),
    [draftKey],
  );
  const [localDraft, setLocalDraft] = useState<{
    key: string | null;
    text: string;
  } | null>(null);
  const question = workspaceMatches && localDraft?.key === draftKey ? localDraft.text : restored;
  const composer = useContext(ProjectDirectorDraftContext);
  const draftReader = composer?.reader;
  useLayoutEffect(() => {
    if (!draftReader || !workspaceMatches || !composerReady) return;
    const reader = { projectId, read: () => question };
    draftReader.current = reader;
    return () => {
      if (draftReader.current === reader) draftReader.current = null;
    };
  }, [draftReader, projectId, question, workspaceMatches, composerReady]);
  const setQuestion = useCallback(
    (action: SetStateAction<string>) => {
      setLocalDraft((current) => {
        const previous = current?.key === draftKey ? current.text : restored;
        return {
          key: draftKey,
          text: typeof action === "function" ? action(previous) : action,
        };
      });
    },
    [draftKey, restored],
  );
  useLayoutEffect(() => {
    if (!draftKey || localDraft?.key !== draftKey) return;
    if (localDraft.text) sessionStorage.setItem(draftKey, localDraft.text);
    else sessionStorage.removeItem(draftKey);
  }, [localDraft, draftKey]);
  const lastSuggestedQuestion = useRef<string | null>(null);
  const suggestedQuestion =
    discussion?.prompt ??
    (selectedReview ? "请只根据这些画面指出能定位的问题；没有依据时请说明。" : null);
  useEffect(() => {
    if (!suggestedQuestion) return;
    const prior = lastSuggestedQuestion.current;
    setQuestion((value) => (!value.trim() || value === prior ? suggestedQuestion : value));
    lastSuggestedQuestion.current = suggestedQuestion;
  }, [suggestedQuestion, setQuestion]);
  const submitLock = useRef(false);
  const sentText = useRef<string | null>(null);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const transcript = useRef<HTMLDivElement>(null);
  const composerInput = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    if ((focusOnAttachment || selectedReview) && selection && composerReady) {
      composerInput.current?.focus({ preventScroll: true });
    }
  }, [focusOnAttachment, selection, selectedReview, composerReady]);
  const followLatest = useRef(true);
  const [modelSetup, setModelSetup] = useState(false);
  const [goalsOpen, setGoalsOpen] = useState(false);
  const [readyPlanGoalId, setReadyPlanGoalId] = useState<string | null>(null);
  const [dismissedGoalFocus, setDismissedGoalFocus] = useState<DirectorGoalFocus | null>(null);
  const focusedGoal = goalFocus && goalFocus !== dismissedGoalFocus ? goalFocus : null;
  useEffect(() => {
    if (goalFocus) setGoalsOpen(false);
  }, [goalFocus]);
  // Keep the user's explicit discussion target alongside the existing scoped draft.
  // Only the opaque ID survives reload; the current server read grants no new authority.
  const goalDraftKey = draftKey ? draftKey + ".goal-discussion" : null;
  const restoredGoalId = useMemo(() => readGoalDraftId(goalDraftKey), [goalDraftKey]);
  const [goalDraft, setGoalDraft] = useState<{ key: string | null; id: string | null } | null>(
    null,
  );
  const selectedGoalId = !workspaceMatches
    ? null
    : goalDraft?.key === goalDraftKey
      ? goalDraft.id
      : restoredGoalId;
  function selectGoalDiscussion(id: string | null) {
    setGoalDraft({ key: goalDraftKey, id });
    if (!goalDraftKey) return;
    try {
      if (id) sessionStorage.setItem(goalDraftKey, id);
      else sessionStorage.removeItem(goalDraftKey);
    } catch {
      // An unavailable storage backend must not invalidate this live selection.
    }
  }
  const goalIdForRead =
    selectedGoalId && /^[a-z0-9_-]{1,128}$/i.test(selectedGoalId) ? selectedGoalId : null;
  const currentGoalRead = useDeliveryGoal(projectId, goalIdForRead, workspaceMatches);
  const currentGoalId = selectedReview ? null : selectedGoalId;
  const currentGoal =
    currentGoalRead.isSuccess &&
    currentGoalRead.data?.id === currentGoalId &&
    currentGoalRead.data.project_id === projectId &&
    threadId &&
    currentGoalRead.data.source_thread_id === threadId
      ? currentGoalRead.data
      : null;
  const goalFinished = Boolean(
    currentGoal && ["succeeded", "failed", "cancelled"].includes(currentGoal.status),
  );
  const goalReadPending = Boolean(
    goalIdForRead &&
    (currentGoalRead.isPending || currentGoalRead.isFetching || discovery.isPending),
  );
  const goalReadError = currentGoalRead.isError || discovery.isError;
  const currentGoalReady = Boolean(
    currentGoal &&
    !goalReadPending &&
    !goalReadError &&
    (currentGoal.desired_state === "pause"
      ? currentGoal.status === "paused"
      : currentGoal.desired_state === "run" &&
        ["planning", "waiting", "running"].includes(currentGoal.status)),
  );
  const target =
    selectedReview && selectedReview.parts[0]
      ? {
          ui_context: {
            selected_refs: [
              { kind: "shot" as const, id: selectedReview.shotId },
              { kind: "artifact" as const, id: selectedReview.parts[0].artifact_id },
            ],
          },
          expected_versions: { [`shot:${selectedReview.shotId}`]: selectedReview.shotVersion },
        }
      : discussionTarget(subject, media);
  const scopeKey = JSON.stringify([draftKey, target, currentGoalId, deliveredRevision?.base]);
  const [memoryChoice, setMemoryChoice] = useState<{
    key: string;
    scope: NonNullable<ConversationInput["memory_scope"]>;
  } | null>(null);
  const memoryScope = memoryChoice?.key === scopeKey ? memoryChoice.scope : null;
  useEffect(() => {
    setMemoryChoice((choice) => (choice?.key === scopeKey ? choice : null));
  }, [scopeKey]);
  // A prepared correction uses relative wording (e.g. “this shot”). Keep its
  // original target with the tab draft, including across a settings round trip.
  const preparedKey = draftKey && draftKey + ".memory-target";
  const [preparedFor, setPreparedFor] = useState<string | null>(null);
  const preparedTarget =
    question.trim() && (preparedFor ?? (preparedKey && sessionStorage.getItem(preparedKey)));
  const movedReference = Boolean(preparedTarget && (preparedTarget !== scopeKey || selection));
  useLayoutEffect(() => {
    if (question.trim() || !composerReady) return;
    setPreparedFor(null);
    if (preparedKey) sessionStorage.removeItem(preparedKey);
  }, [question, composerReady, preparedKey]);
  const [attachment, setAttachment] = useState<{
    id: string;
    shotId: string;
    hash: string;
    time: number | null;
  } | null>(null);
  const [loadedPreview, setLoadedPreview] = useState("");
  const attached =
    attachment?.id === preview?.id &&
    attachment?.shotId === preview?.shotId &&
    attachment?.hash === preview?.contentHash
      ? attachment
      : null;
  const previewUrl =
    selectedPart?.kind === "public_asset"
      ? publicVisionPreviewUrl(projectId, selectedPart)
      : selectedPart
        ? fileVisionPreviewUrl(
            projectId,
            selectedPart.file_revision_id,
            selectedPart.source_fragment_id,
            selectedPart.expected_content_hash,
          )
        : attached
          ? artifactVisionPreviewUrl(projectId, attached.id, attached.hash, attached.time)
          : "";
  useEffect(() => {
    setAttachment(null);
    setLoadedPreview("");
  }, [projectId, preview?.shotId, preview?.id, preview?.contentHash]);
  const attachSelected = () => {
    if (!preview?.contentHash) return;
    const time = preview.video
      ? Math.floor((preview.player.current?.currentTime ?? 0) * 1000)
      : null;
    setLoadedPreview("");
    setAttachment({
      id: preview.id,
      shotId: preview.shotId,
      hash: preview.contentHash,
      time,
    });
  };
  const pendingKey = (projectWorkspaceId ? draftKey : storageKey) + ".pending-request";
  const [pending, setPending] = useState<{ key: string; request: string | null } | null>(null);
  const pendingRequest = !composerReady
    ? null
    : pending?.key === pendingKey
      ? pending.request
      : sessionStorage.getItem(pendingKey);
  const setPendingRequest = useCallback(
    (request: string | null) => setPending({ key: pendingKey, request }),
    [pendingKey],
  );
  const pendingAnswer = pendingRequest?.startsWith("answer:") ?? false;
  const [answeredId, setAnsweredId] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const direction = useQuery({
    queryKey: ["creative-direction", projectId],
    queryFn: () => fetchCreativeDirection(projectId),
    enabled: open && workspaceMatches,
    retry: false,
  });
  const [historyOffset, setHistoryOffset] = useState<number | null>(null);
  const thread = useQuery({
    queryKey: ["direction-thread", projectId, threadId],
    queryFn: ({ signal }) => readDirectorAgentThread(projectId, threadId!, undefined, signal),
    enabled: threadId !== null,
    retry: false,
  });
  const olderThread = useQuery({
    queryKey: ["direction-thread-history", projectId, threadId, historyOffset],
    queryFn: ({ signal }) =>
      readDirectorAgentThread(projectId, threadId!, historyOffset ?? undefined, signal),
    enabled: Boolean(threadId && historyOffset !== null),
    retry: false,
  });

  const draft = edit?.text ?? direction.data?.direction ?? "";

  function setDirectionDraft(text: string) {
    if (direction.data)
      setEdit({
        text,
        baseVersion: edit?.baseVersion ?? direction.data.profile_version,
        comparison: edit ? edit.comparison : direction.data.comparison,
      });
  }

  async function openComparison(proposed?: StoryDirectionOption[], messageId?: string) {
    setOpen(true);
    if (!proposed && comparison) {
      setCompareOpen(true);
      return;
    }
    const row = await queryClient.fetchQuery({
      queryKey: ["creative-direction", projectId],
      queryFn: () => fetchCreativeDirection(projectId),
    });
    const saved = edit ? edit.comparison : row.comparison;
    setComparison({
      baseVersion: edit?.baseVersion ?? row.profile_version,
      options: proposed ?? saved?.options ?? [emptyDirection(), emptyDirection()],
      selected: proposed ? null : (saved?.selected_index ?? null),
      sourceMessageId: proposed ? (messageId ?? null) : (saved?.source_message_id ?? null),
      rejectionDrafts: Object.fromEntries(
        (proposed ? [] : (saved?.rejections ?? [])).map(({ index, forbidden_phrases }) => [
          index,
          forbidden_phrases.join("\n"),
        ]),
      ),
    });
    setCompareOpen(true);
  }

  const messages = thread.data?.messages ?? [];
  const memory = thread.data?.memory;
  const personalSkill = thread.data?.personal_creative_skill;
  const updatePersonalSkill = useMutation({
    mutationFn: async (preferenceId: string | null) => {
      const expectedVersion = personalSkill?.version ?? 0;
      if (preferenceId === null) {
        return removeDirectorPersonalCreativeSkill(projectId, expectedVersion);
      }
      if (!threadId) throw new Error("对话尚未打开。");
      return saveDirectorPersonalCreativeSkill(projectId, {
        source_thread_id: threadId,
        source_preference_id: preferenceId,
        expected_version: expectedVersion,
      });
    },
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["direction-thread", projectId] }),
  });
  const updateMemoryPromotion = useMutation({
    mutationFn: async ({ action, itemId }: { action: "promote" | "withdraw"; itemId: string }) => {
      if (!threadId) throw new Error("对话尚未打开。");
      return action === "promote"
        ? promoteDirectorMemory(projectId, threadId, itemId)
        : withdrawDirectorMemoryPromotion(projectId, threadId, itemId);
    },
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["direction-thread", projectId] }),
  });
  const visibleMessages =
    historyOffset === null
      ? messages
      : (olderThread.data?.messages ?? []).slice(
          0,
          Math.max(0, (thread.data?.offset ?? 0) - historyOffset),
        );
  const threadPage = historyOffset === null ? thread.data : olderThread.data;
  const last = messages.at(-1);
  const inlineMediaMessage =
    preview &&
    [...messages].reverse().find((item) => {
      const references = item.context?.selected_refs ?? [];
      return (
        item.role === "assistant" &&
        references.some((ref) => ref.kind === "shot" && ref.id === preview.shotId) &&
        references.some((ref) => ref.kind === "artifact" && ref.id === preview.id)
      );
    });
  const lastTurnId = last?.turn_id;
  const previous = useQuery({
    queryKey: ["project-conversation-last-turn", projectId, threadId, lastTurnId],
    queryFn: () => getDirectorTurn(projectId, lastTurnId!),
    enabled: !!lastTurnId && (!pendingRequest || pendingAnswer),
    retry: false,
  });
  const observed =
    previous.data?.thread_id === threadId && previous.data?.id === lastTurnId
      ? previous.data
      : null;
  const replyTarget = questionTarget(projectId, threadId, thread.data, observed, subject, media);
  const observedReceipt = useQuery({
    queryKey: ["project-director-receipt", projectId, threadId, observed?.request_key],
    queryFn: ({ signal }) =>
      getDirectorAgentRequest(projectId, threadId!, observed!.request_key, signal),
    enabled: Boolean(!pendingRequest && threadId && observed?.request_key),
    retry: false,
  });
  const observedTurn =
    observed &&
    observedReceipt.data?.turn?.turn_id === observed.id &&
    observedReceipt.data.acceptance?.request_key === observed.request_key &&
    observedReceipt.data.acceptance.thread_id === threadId
      ? observedReceipt.data.turn
      : undefined;
  const [naturalGoalPreview, setNaturalGoalPreview] = useState<{
    scopeKey: string;
    id: string;
  } | null>(null);
  const rawProposalIds = pendingRequest ? undefined : observed?.output_snapshot?.proposal_ids;
  const rawGoalId = pendingRequest
    ? null
    : (observedTurn?.master_run_id ?? observed?.output_snapshot?.master_run_id);
  const visibleGoalId =
    focusedGoal?.goalId ??
    (selectedGoalId
      ? goalIdForRead
      : typeof rawGoalId === "string"
        ? rawGoalId
        : naturalGoalPreview?.scopeKey === scopeKey
          ? naturalGoalPreview.id
          : null);
  const shotProposalIds = Array.isArray(rawProposalIds)
    ? rawProposalIds.filter((id): id is string => typeof id === "string")
    : [];
  const awaitingReply = Boolean(
    pendingRequest ||
    (observed &&
      ["queued", "thinking", "awaiting_execution"].includes(
        observedTurn?.status ?? observed.status,
      )),
  );
  function beginDeliveryRevision(target: GoalDeliveryRevision) {
    if (!composerReady || awaitingReply || submitLock.current) return;
    if (target.source_thread_id !== threadId) {
      setError("无法核对这版成片所在的项目对话，请重新选择。");
      return;
    }
    selectGoalDiscussion(null);
    setDeliveredRevision(target);
    setGoalsOpen(false);
    setError(null);
    composerInput.current?.focus();
  }

  function beginGoalDiscussion(target: GoalDiscussion, episodeNumber?: number) {
    if (!composerReady || (deliveredRevision && (awaitingReply || submitLock.current))) return;
    if (target.source_thread_id !== threadId) {
      setError("当前对话无法继续此目标，请刷新后重新选择。");
      return;
    }
    setDeliveredRevision(null);
    setDismissedGoalFocus(goalFocus ?? null);
    selectGoalDiscussion(target.id);
    setGoalsOpen(false);
    setError(null);
    if (episodeNumber !== undefined) {
      const scope = `请只调整第 ${episodeNumber} 集，其余各集保留。具体调整：`;
      setQuestion((draft) => (draft.startsWith(scope) ? draft : `${scope}${draft}`));
    }
    composerInput.current?.focus();
  }
  useEffect(() => {
    if (observed && ["completed", "awaiting_user"].includes(observed.status)) {
      void queryClient.invalidateQueries({
        queryKey: ["direction-thread", projectId],
      });
    }
  }, [observed, projectId, queryClient]);
  const previousHistoryOffset = useRef(historyOffset);
  useLayoutEffect(() => {
    if (previousHistoryOffset.current === historyOffset) return;
    previousHistoryOffset.current = historyOffset;
    followLatest.current = historyOffset === null;
    const list = transcript.current;
    if (!list) return;
    // Explicit navigation positions the newly committed page, never the old page's DOM.
    list.scrollTop = historyOffset === null ? list.scrollHeight : 0;
    list.focus();
  }, [historyOffset]);
  function changeHistory(offset: number | null) {
    setHistoryOffset(offset);
  }
  const receipt = useQuery({
    queryKey: ["project-director-receipt", projectId, threadId, pendingRequest],
    queryFn: ({ signal }) => getDirectorAgentRequest(projectId, threadId!, pendingRequest!, signal),
    enabled: !!threadId && !!pendingRequest && !submitting,
    retry: false,
  });
  const receiptMismatch = Boolean(
    pendingRequest &&
    receipt.data &&
    ((receipt.data.acceptance?.request_key &&
      receipt.data.acceptance.request_key !== pendingRequest) ||
      (receipt.data.acceptance?.thread_id && receipt.data.acceptance.thread_id !== threadId) ||
      (receipt.data.turn?.thread_id && receipt.data.turn.thread_id !== threadId) ||
      (receipt.data.acceptance?.turn_id &&
        receipt.data.turn?.turn_id !== receipt.data.acceptance.turn_id) ||
      (pendingAnswer &&
        (!receipt.data.acceptance?.turn_id ||
          receipt.data.acceptance.thread_id !== threadId ||
          receipt.data.acceptance.request_key !== pendingRequest ||
          receipt.data.acceptance.master_run_id))),
  );
  useEffect(() => {
    if (
      !pendingRequest ||
      receiptMismatch ||
      receipt.data?.acceptance?.request_key !== pendingRequest ||
      sessionStorage.getItem(pendingKey) !== pendingRequest
    )
      return;
    const submitted = readPendingMessage(pendingKey);
    const state = receipt.data.turn?.status;
    if (
      pendingRequest &&
      state &&
      ["failed", "cancelled", "completed", "awaiting_user", "stale", "rejected"].includes(state)
    ) {
      if (pendingAnswer && submitted?.question_message_id)
        setAnsweredId(submitted.question_message_id);
      const original = pendingAnswer
        ? null
        : (sentText.current ??
          submitted?.content ??
          thread.data?.messages.find(
            (item) => item.id === receipt.data?.acceptance?.user_message_id,
          )?.content);
      if (indeterminateTransport(receipt.data?.turn.transport_status)) {
        if (original) setQuestion((current) => (current.trim() === original.trim() ? "" : current));
        setError("模型还没有返回确定结果，可以查看这条消息的状态。");
      } else if (state === "completed" || state === "awaiting_user") {
        setError(null);
        if (original) setQuestion((current) => (current.trim() === original.trim() ? "" : current));
      } else if (state === "failed") {
        setError(agentTurnFailureMessage(receipt.data?.turn.stop_reason));
      } else if (state === "stale" && receipt.data?.turn.stop_reason === "context_stale") {
        setError(agentTurnFailureMessage("context_stale"));
      } else if (state === "stale" || state === "cancelled" || state === "rejected") {
        setError(
          state === "stale"
            ? "要修改的内容已更新，可以按最新版本重新生成。"
            : "本轮已结束，未产生新的回复。",
        );
      }
      const accepted = receipt.data?.acceptance;
      if (submitted?.memory_scope) setMemoryChoice(null);
      if (
        submitted?.intent === "director" &&
        ["completed", "awaiting_user"].includes(state) &&
        receipt.data.turn?.proposal_ids?.length &&
        receipt.data.turn.master_run_id
      ) {
        // A plan remains visible during later dialogue without making it an
        // explicit composer target or blocking Send when production finishes.
        setNaturalGoalPreview({ scopeKey, id: receipt.data.turn.master_run_id });
      }
      const submittedDelivery = submitted?.delivered_film_base;
      if (
        deliveredRevision &&
        submittedDelivery &&
        sameDelivery(deliveredRevision.base, submittedDelivery) &&
        accepted?.thread_id === deliveredRevision.source_thread_id &&
        accepted.request_key === pendingRequest &&
        accepted.master_run_id &&
        submittedDelivery.master_run_id !== accepted.master_run_id
      ) {
        setDeliveredRevision(null);
      }
      sentText.current = null;
      sessionStorage.removeItem(pendingKey);
      sessionStorage.removeItem(pendingKey + ":body");
      sessionStorage.removeItem(pendingKey + ":intent");
      sessionStorage.removeItem(pendingKey + ":retry");
      setPendingRequest(null);
      void queryClient.invalidateQueries({
        queryKey: ["direction-thread", projectId],
      });
      void queryClient.invalidateQueries({
        queryKey: queryKeys.director.goals(projectId),
      });
    }
  }, [
    pendingRequest,
    pendingKey,
    pendingAnswer,
    receiptMismatch,
    setPendingRequest,
    receipt.data,
    thread.data,
    projectId,
    queryClient,
    scopeKey,
    setQuestion,
    deliveredRevision,
    setDeliveredRevision,
  ]);

  const save = useMutation({
    mutationFn: () => {
      if (!edit) throw new Error("没有待保存的修改");
      return saveCreativeDirection(projectId, {
        expected_profile_version: edit.baseVersion,
        direction: edit.text,
        ...(edit.comparison && { comparison: edit.comparison }),
      });
    },
    onSuccess: (saved) => {
      setError(null);
      setMessage("创作方向已保存。");
      setEdit(null);
      setComparison(null);
      setCompareOpen(false);
      queryClient.setQueryData(["creative-direction", projectId], saved);
      void queryClient.invalidateQueries({
        queryKey: queryKeys.director.goals(projectId),
      });
    },
    onError: (cause) => {
      setMessage(null);
      setError(cause instanceof Error ? cause.message : "保存失败");
    },
  });

  const send = useMutation({
    // Local installations can be reachable even when the browser reports no internet.
    // Check CSRF immediately and never queue a write for a later reconnect.
    networkMode: "always",
    retry: false,
    mutationFn: async ({ input, reuseKey }: { input: ConversationInput; reuseKey?: string }) => {
      const opened = threadId ? null : await openProjectDirectorThread(projectId);
      if (opened && (opened.scope_type !== "project" || opened.scope_entity_id !== projectId))
        throw new Error("无法核对当前项目会话，请重新打开项目。");
      if (!mounted.current) throw new Error("已离开当前项目。");
      if (projectWorkspaceId && getSelectedWorkspaceId() !== projectWorkspaceId)
        throw new Error("工作空间已切换，请返回原项目会话。");
      const id = opened?.id ?? threadId!;
      setOpenedThread(id);
      if (opened) queryClient.setQueryData(["project-director-thread", projectId], opened);
      const requestKey =
        reuseKey ?? directorRequestKey(input.question_message_id ? "answer" : "direction");
      sentText.current = input.question_message_id ? null : input.content;
      sessionStorage.setItem(pendingKey, requestKey);
      if (!reuseKey) {
        sessionStorage.removeItem(pendingKey + ":retry");
        sessionStorage.setItem(pendingKey + ":body", JSON.stringify(input));
        sessionStorage.setItem(pendingKey + ":intent", input.intent ?? "conversation");
      }
      setPendingRequest(requestKey);
      const accepted = await sendDirectorAgentMessage(projectId, id, {
        ...input,
        request_key: requestKey,
      });
      if (
        input.question_message_id &&
        (accepted.thread_id !== id ||
          accepted.request_key !== requestKey ||
          !accepted.turn_id ||
          accepted.master_run_id)
      )
        throw new Error("无法核对回答的身份，请读取原请求回执。");
      if (
        input.delivered_film_base &&
        (accepted.thread_id !== id ||
          accepted.request_key !== requestKey ||
          !accepted.master_run_id ||
          accepted.master_run_id === input.delivered_film_base.master_run_id)
      )
        throw new Error("无法核对新目标的身份，请读取原请求回执。");
      return accepted;
    },
    onMutate: () => setSubmitting(true),
    onSettled: () => {
      submitLock.current = false;
      setSubmitting(false);
    },
    onSuccess: (accepted, { input }) => {
      if (!mounted.current || getSelectedWorkspaceId() !== workspaceId) return;
      if (input.question_message_id) {
        setAnsweredId(input.question_message_id);
        setError(null);
        void queryClient.invalidateQueries({ queryKey: ["direction-thread", projectId] });
        return;
      }
      if (input.memory_scope) setMemoryChoice(null);
      if (input.intent === "create_goal" && accepted.master_run_id && !selectedGoalId) {
        setDismissedGoalFocus(goalFocus ?? null);
        selectGoalDiscussion(accepted.master_run_id);
      }
      if (
        input.delivered_film_base &&
        deliveredRevision &&
        sameDelivery(input.delivered_film_base, deliveredRevision.base)
      ) {
        setDeliveredRevision(null);
      }
      studio?.showAttachment(null);
      setAttachment(null);
      setError(null);
      void queryClient.invalidateQueries({
        queryKey: ["direction-thread", projectId],
      });
    },
    onError: (cause, { input, reuseKey }) => {
      if (!mounted.current || getSelectedWorkspaceId() !== workspaceId) return;
      const rejected = cause instanceof ApiError && cause.details.request_accepted === false;
      const answerReplay = Boolean(input.question_message_id && reuseKey);
      // A rejection of this attempt (including client-side CSRF failure) does not settle the original.
      if (rejected && !answerReplay) {
        sessionStorage.removeItem(pendingKey);
        sessionStorage.removeItem(pendingKey + ":body");
        sessionStorage.removeItem(pendingKey + ":intent");
        setPendingRequest(null);
      }
      if (rejected && !answerReplay && input.question_message_id && cause.status === 409) {
        setAnsweredId(input.question_message_id);
        setError("问题或讨论对象已更新，请查看最新对话。草稿已保留。");
        void queryClient.invalidateQueries({ queryKey: ["direction-thread", projectId] });
        return;
      }
      const code = agentErrorCode(cause) ?? "";
      if (input.question_message_id && rejected && code === "DIRECTOR_AGENT_CSRF_UNAVAILABLE") {
        setError(
          answerReplay
            ? "这次重试尚未发送，原回答仍待核对。"
            : "无法连接到工作台，回答尚未发送。请恢复连接后重新选择。",
        );
        return;
      }
      if (
        rejected &&
        cause.status === 409 &&
        (input.intent === "revise_goal" ||
          (input.intent === "director" && agentErrorCode(cause) === "MASTER_RUN_VERSION_CONFLICT"))
      ) {
        void queryClient.invalidateQueries({ queryKey: queryKeys.director.goals(projectId) });
        composerInput.current?.focus();
      }
      const needsModel = /MODEL_PROFILE|MODEL_UNAVAILABLE|TOOLS_UNAVAILABLE|MODEL_BINDING/.test(
        code,
      );
      setModelSetup(needsModel);
      setError(
        needsModel
          ? "当前项目没有可用的导演文本模型。请选择支持工具对话的文本连接，再发送这条消息。"
          : agentErrorMessage(cause),
      );
    },
  });

  const acceptedPending =
    !receiptMismatch && receipt.data?.acceptance?.request_key === pendingRequest
      ? receipt.data.acceptance
      : send.data?.request_key === pendingRequest
        ? send.data
        : null;
  const predecessorTurnId = acceptedPending?.turn_id ?? (awaitingReply ? observed?.id : null);
  const turnSummary = pendingRequest
    ? receiptMismatch
      ? undefined
      : receipt.data?.turn
    : observedTurn;
  const activeTurn = turnSummary ?? (pendingRequest ? null : observed);
  const activityTurnId =
    activeTurn && ("turn_id" in activeTurn ? activeTurn.turn_id : activeTurn.id);
  const activeTurnGoalId = turnSummary?.master_run_id ?? acceptedPending?.master_run_id;
  const goalTurnMismatch = Boolean(
    currentGoalId && awaitingReply && activeTurnGoalId !== currentGoalId,
  );
  const canReviseGoal = Boolean(
    !pendingAnswer &&
    !goalTurnMismatch &&
    currentGoalReady &&
    currentGoal &&
    (currentGoal.current_plan_id
      ? currentGoal.available_actions?.includes("replan")
      : currentGoal.status === "planning" && currentGoal.desired_state === "run"),
  );
  const canInterject = Boolean(
    activityTurnId &&
    workspaceId &&
    threadId &&
    workspaceMatches &&
    userId &&
    !submitting &&
    (!currentGoalId || (currentGoalReady && !goalTurnMismatch)) &&
    (activeTurn?.status === "queued" || activeTurn?.status === "thinking"),
  );
  const interjectionScope = `${userId}:${workspaceId}:${projectId}:${threadId}:${activityTurnId}:${currentGoalId}`;
  const lastInterjection = useRef<{ scope: string; content: string; key: string } | null>(null);
  const interject = useMutation({
    retry: false,
    mutationFn: (request: { content: string; key: string; scope: string }) =>
      sendDirectorInterjection(projectId, activityTurnId!, workspaceId!, {
        thread_id: threadId!,
        content: request.content,
        request_key: request.key,
      }),
    onSuccess: (receipt, request) => {
      if (
        !mounted.current ||
        getSelectedWorkspaceId() !== workspaceId ||
        request.scope !== interjectionScope ||
        receipt.turn_id !== activityTurnId
      )
        return;
      lastInterjection.current = null;
      setQuestion((draft) => (draft.trim() === request.content ? "" : draft));
      setError(null);
      void queryClient.invalidateQueries({ queryKey: ["direction-thread", projectId, threadId] });
    },
    onError: (cause, request) => {
      if (
        !mounted.current ||
        getSelectedWorkspaceId() !== workspaceId ||
        request.scope !== interjectionScope
      )
        return;
      setError(agentErrorMessage(cause));
      void queryClient.invalidateQueries({
        queryKey: ["project-conversation-last-turn", projectId, threadId],
      });
      void queryClient.invalidateQueries({
        queryKey: ["project-director-receipt", projectId, threadId],
      });
    },
    onSettled: () => {
      submitLock.current = false;
    },
  });
  function submitInterjection() {
    const content = question.trim();
    if (
      !canInterject ||
      preparedTarget ||
      !composerReady ||
      scopePending ||
      shotDirty ||
      !content ||
      content === sentText.current?.trim() ||
      submitLock.current
    )
      return;
    const previous = lastInterjection.current;
    const request =
      previous?.scope === interjectionScope && previous.content === content
        ? previous
        : { content, scope: interjectionScope, key: directorRequestKey("interject") };
    lastInterjection.current = request;
    submitLock.current = true;
    interject.mutate(request);
  }
  const streamTurnId = pendingRequest
    ? (acceptedPending?.turn_id ?? turnSummary?.turn_id)
    : (activityTurnId ?? lastTurnId);
  const live = useDirectorTurnStream({
    projectId,
    workspaceId,
    userId,
    turnId: streamTurnId,
    active: Boolean(threadId && awaitingReply && workspaceMatches),
    read(reason) {
      if (reason === "activity" || reason === "fallback" || reason === "terminal")
        void queryClient.invalidateQueries({
          queryKey: ["project-director-activity", projectId, streamTurnId],
        });
      if (reason === "activity") return;
      void queryClient.invalidateQueries({ queryKey: ["direction-thread", projectId, threadId] });
      void queryClient.invalidateQueries({
        queryKey: ["project-director-receipt", projectId, threadId],
      });
      void queryClient.invalidateQueries({
        queryKey: ["project-conversation-last-turn", projectId, threadId],
      });
      if (reason === "proposal" || reason === "terminal")
        void queryClient.invalidateQueries({ queryKey: queryKeys.director.goals(projectId) });
    },
  });
  const modelUsage = awaitingReply
    ? (live?.modelUsage ?? turnSummary?.model_usage)
    : turnSummary?.model_usage;
  const executionStartedAt = turnSummary?.execution_started_at;
  const workStartedAt = useMemo(() => {
    const parsed = executionStartedAt ? Date.parse(executionStartedAt) : Number.NaN;
    return Number.isFinite(parsed) ? parsed : null;
  }, [executionStartedAt]);
  const contextUtilization = useMemo(() => {
    const usage = turnSummary?.context_usage;
    return usage?.utilization != null && usage.window_tokens
      ? Math.round(usage.utilization * 100)
      : null;
  }, [turnSummary?.context_usage]);
  const usageAdvisory = live?.usageAdvisory ?? turnSummary?.usage_advisory ?? null;
  const [confirmNewFor, setConfirmNewFor] = useState<string | null>(null);
  const indeterminate =
    !awaitingReply &&
    observed &&
    ["failed", "cancelled"].includes(turnSummary?.status ?? observed.status) &&
    indeterminateTransport(turnSummary?.transport_status ?? observed.transport_status);
  const hasSavedReply = messages.some(
    (item) => item.role === "assistant" && item.turn_id === streamTurnId,
  );
  const observedStopReason = turnSummary?.stop_reason ?? observed?.wait_reason;
  const staleContext =
    (turnSummary?.status ?? observed?.status) === "stale" && observedStopReason === "context_stale";
  const nextStep = staleContext ? null : turnSummary?.next_step;
  const visibleProposalIds = [
    ...new Set([
      ...shotProposalIds,
      ...(thread.data?.pending_proposal_ids ?? []),
      ...(turnSummary?.proposal_ids ?? []),
      ...(live?.proposalIds ?? []),
    ]),
  ];
  const planReady = Boolean(
    turnSummary?.plan_id ||
    currentGoal?.current_plan_id ||
    (visibleGoalId && visibleGoalId === readyPlanGoalId) ||
    visibleProposalIds.length,
  );
  useEffect(() => {
    onPlanReadyChange?.(planReady);
  }, [onPlanReadyChange, planReady]);

  const stopTurn = useMutation({
    retry: false,
    mutationFn: () => {
      if (!activeTurn || !["queued", "thinking", "awaiting_execution"].includes(activeTurn.status))
        throw new Error("当前对话已经结束，请重新读取状态。");
      const turnId = "turn_id" in activeTurn ? activeTurn.turn_id : activeTurn.id;
      const revision = "turn_id" in activeTurn ? activeTurn.version : activeTurn.revision;
      return stopDirectorAgentTurn(projectId, turnId, {
        expected_revision: revision,
        request_key: `stop:${turnId}:${revision}`,
      });
    },
    onSettled: () => {
      void queryClient.invalidateQueries({
        queryKey: ["project-conversation-last-turn", projectId],
      });
      void queryClient.invalidateQueries({
        queryKey: ["project-director-receipt", projectId],
      });
      void queryClient.invalidateQueries({
        queryKey: ["direction-thread", projectId],
      });
    },
  });
  const pendingRetry = storedRetry(pendingKey, pendingRequest, threadId, userId, workspaceId);
  const retryTurn = useMutation({
    retry: false,
    mutationFn: async (intent: PendingDirectorRetry) => {
      return retryDirectorAgentTurn(projectId, intent.turn, {
        expected_revision: intent.revision,
        confirm_unknown_submission: intent.confirmUnknown,
        request_key: intent.key,
      });
    },
    onSuccess: (accepted, intent) => {
      if (
        !mounted.current ||
        intent.workspace !== getSelectedWorkspaceId() ||
        accepted.thread_id !== intent.thread ||
        accepted.request_key !== intent.key
      )
        return;
      setConfirmNewFor(null);
      setError(null);
      void queryClient.invalidateQueries({
        queryKey: ["direction-thread", projectId, intent.thread],
      });
    },
    onError: async (cause, intent) => {
      if (
        !mounted.current ||
        intent.workspace !== getSelectedWorkspaceId() ||
        sessionStorage.getItem(pendingKey) !== intent.key
      )
        return;
      if (
        agentErrorCode(cause) === "DIRECTOR_AGENT_RETRY_ALREADY_ACCEPTED" &&
        cause instanceof ApiError &&
        typeof cause.details.turn_id === "string"
      ) {
        try {
          const existing = await getDirectorTurn(projectId, cause.details.turn_id);
          if (mounted.current && existing.thread_id === intent.thread && existing.request_key) {
            sessionStorage.setItem(pendingKey, existing.request_key);
            sessionStorage.removeItem(pendingKey + ":retry");
            setPendingRequest(existing.request_key);
            return;
          }
        } catch {
          /* The original key remains available for a read-only receipt lookup. */
        }
      }
      if (
        cause instanceof ApiError &&
        cause.status >= 400 &&
        cause.status < 500 &&
        agentErrorCode(cause) !== "DIRECTOR_AGENT_RETRY_ALREADY_ACCEPTED"
      ) {
        sessionStorage.removeItem(pendingKey);
        sessionStorage.removeItem(pendingKey + ":retry");
        setPendingRequest(null);
      }
      setError(agentErrorMessage(cause));
      void queryClient.invalidateQueries({
        queryKey: ["project-conversation-last-turn", projectId, intent.thread],
      });
      void queryClient.invalidateQueries({
        queryKey: ["project-director-receipt", projectId, intent.thread],
      });
    },
    onSettled: () => {
      submitLock.current = false;
      if (mounted.current) setSubmitting(false);
    },
  });

  function startRetry(confirmUnknown: boolean, existing?: PendingDirectorRetry) {
    if (submitLock.current || !composerReady || !workspaceMatches || !threadId || !userId) return;
    if (!existing && (!observed || awaitingReply || observed.thread_id !== threadId)) return;
    const intent = existing ?? {
      workspace: workspaceId,
      owner: userId,
      thread: threadId,
      turn: observed!.id,
      revision: observed!.revision,
      confirmUnknown,
      key:
        "retry:" +
        Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) =>
          byte.toString(16).padStart(2, "0"),
        ).join(""),
    };
    if (intent.thread !== threadId || intent.owner !== userId || intent.workspace !== workspaceId)
      return;
    submitLock.current = true;
    sessionStorage.setItem(pendingKey + ":retry", JSON.stringify(intent));
    sessionStorage.removeItem(pendingKey + ":body");
    sessionStorage.removeItem(pendingKey + ":intent");
    sessionStorage.setItem(pendingKey, intent.key);
    setSubmitting(true);
    setPendingRequest(intent.key);
    retryTurn.mutate(intent);
  }

  const questionTargetReady = Boolean(
    replyTarget &&
    historyOffset === null &&
    composerReady &&
    !scopePending &&
    !shotDirty &&
    !thread.isError &&
    !previous.isError &&
    !previous.isFetching &&
    (!observedTurn?.assistant_message_id || observedTurn.assistant_message_id === last?.id) &&
    !send.isPending,
  );
  const canAnswer = questionTargetReady && !awaitingReply && last?.id !== answeredId;
  function answerQuestion(id: string, option: string) {
    if (
      !canAnswer ||
      !replyTarget ||
      !threadId ||
      last?.id !== id ||
      !last.question?.options.includes(option) ||
      submitLock.current
    )
      return;
    const cached = queryClient.getQueryData<components["schemas"]["DirectorAgentThreadRead"]>([
      "direction-thread",
      projectId,
      threadId,
    ]);
    if (cached?.messages.at(-1)?.id !== id) return;
    submitLock.current = true;
    followLatest.current = true;
    setModelSetup(false);
    setError(null);
    send.mutate({
      input: {
        intent: "conversation",
        resume_policy: "manual",
        question_message_id: id,
        content: option,
        ...userClock(),
        ...replyTarget,
      },
    });
  }

  // A missing receipt only describes this read. Replay must keep the original identity and body.
  const frozenAnswer =
    pendingAnswer && receipt.isSuccess && receipt.data === null && !acceptedPending
      ? readPendingMessage(pendingKey)
      : null;
  const canResendAnswer = Boolean(
    questionTargetReady &&
    !thread.isFetching &&
    !receipt.isFetching &&
    !submitting &&
    replyTarget &&
    frozenAnswer?.intent === "conversation" &&
    frozenAnswer.resume_policy === "manual" &&
    frozenAnswer.question_message_id &&
    frozenAnswer.question_message_id === last?.id &&
    last?.question?.options.includes(frozenAnswer.content) &&
    sameTarget(replyTarget, frozenAnswer.ui_context, frozenAnswer.expected_versions ?? {}),
  );
  function resendAnswer() {
    if (
      !canResendAnswer ||
      !frozenAnswer ||
      !pendingRequest ||
      submitLock.current ||
      sessionStorage.getItem(pendingKey) !== pendingRequest ||
      getSelectedWorkspaceId() !== workspaceId
    )
      return;
    submitLock.current = true;
    followLatest.current = true;
    setModelSetup(false);
    setError(null);
    send.mutate({ input: frozenAnswer, reuseKey: pendingRequest });
  }

  const canChooseSpeaker = Boolean(
    shotScope &&
    shotScope.shot.id === scopedShot &&
    !shotScope.dirty &&
    !currentGoal &&
    !deliveredRevision &&
    !selection &&
    !attached &&
    !preparedTarget &&
    !question.trim() &&
    !awaitingReply &&
    !send.isPending &&
    !pendingRequest &&
    !scopePending &&
    composerReady,
  );

  function submitSpeakerChoice(choice: SavedSpeakerChoice) {
    if (!canChooseSpeaker || !shotScope || submitLock.current) return;
    if (
      !savedSpeakerChoices(shotScope.shot).some(
        (saved) => saved.assetId === choice.assetId && saved.versionId === choice.versionId,
      )
    )
      return;
    const selected = discussionTarget(subject);
    const refs = selected.ui_context?.selected_refs ?? [];
    if (
      !refs.some((ref) => ref.kind === "shot" && ref.id === shotScope.shot.id) ||
      selected.expected_versions?.[`shot:${shotScope.shot.id}`] !== shotScope.shot.version
    )
      return;
    submitLock.current = true;
    followLatest.current = true;
    setModelSetup(false);
    setError(null);
    setQuestion(SHOT_SPEAKER_REQUEST);
    send.mutate({
      input: {
        ...selected,
        ui_context: {
          ...selected.ui_context,
          selected_refs: [
            ...refs.filter((ref) => ref.kind !== "asset"),
            { kind: "asset", id: choice.assetId },
          ],
        },
        content: SHOT_SPEAKER_REQUEST,
        intent: "conversation",
        resume_policy: "manual",
        ...userClock(),
      },
    });
  }

  function sameSpeakerTarget(frozen: ConversationInput) {
    const selections = frozen.ui_context?.selected_refs?.filter((ref) => ref.kind === "asset");
    const chosen = selections?.[0];
    if (
      frozen.content !== SHOT_SPEAKER_REQUEST ||
      selections?.length !== 1 ||
      !chosen ||
      !shotScope ||
      shotScope.shot.id !== scopedShot ||
      shotScope.dirty ||
      currentGoal ||
      deliveredRevision ||
      selection ||
      attached ||
      !savedSpeakerChoices(shotScope.shot).some((choice) => choice.assetId === chosen.id) ||
      frozen.expected_versions?.[`shot:${shotScope.shot.id}`] !== shotScope.shot.version
    )
      return false;
    return sameTarget(
      discussionTarget(subject),
      {
        ...frozen.ui_context,
        selected_refs: frozen.ui_context?.selected_refs?.filter((ref) => ref.kind !== "asset"),
      },
      frozen.expected_versions ?? {},
    );
  }

  function submitMessage(reuseKey?: string, continuing = false, action?: "revise_goal") {
    const text = question.trim();
    if (movedReference || ((preparedTarget || selectedReview) && (continuing || action))) return;
    if (reuseKey) {
      if (submitLock.current || !composerReady || scopePending || shotDirty) return;
      try {
        const frozen = readPendingMessage(pendingKey);
        if (!frozen) {
          setError("无法读取原请求内容，请继续核对服务器回执。");
          return;
        }
        if (
          pendingAnswer ||
          frozen.question_message_id ||
          reuseKey !== pendingRequest ||
          sessionStorage.getItem(pendingKey) !== reuseKey
        )
          return;
        if (
          !frozen.delivered_film_base &&
          !(frozen.content === SHOT_SPEAKER_REQUEST
            ? sameSpeakerTarget(frozen)
            : sameTarget(target, frozen.ui_context, frozen.expected_versions ?? {}))
        ) {
          setError("讨论对象或版本已变化，请先核对原请求回执。");
          return;
        }
        if (typeof frozen.content !== "string" || frozen.content !== question.trim()) {
          setError("内容已变化，请先核对原请求回执。新要求需要单独发送。");
          return;
        }
        submitLock.current = true;
        setError(null);
        send.mutate({ input: frozen, reuseKey });
      } catch {
        setError("无法读取原请求内容，请继续核对服务器回执。");
      }
      return;
    }
    if (
      submitLock.current ||
      !composerReady ||
      scopePending ||
      shotDirty ||
      !text ||
      (previewUrl && loadedPreview !== previewUrl) ||
      (awaitingReply && !action)
    )
      return;
    if (
      indeterminate &&
      messages.some(
        (item) =>
          item.role === "user" && item.turn_id === observed.id && item.content.trim() === text,
      )
    ) {
      setConfirmNewFor(observed.id);
      return;
    }
    const delivery = continuing ? deliveredRevision : null;
    if (delivery && delivery.source_thread_id !== threadId) {
      setError("无法核对这版成片所在的项目对话，请重新选择。");
      return;
    }
    if (excerptPreview && (action || delivery || continuing)) {
      setError("原文选段只用于本轮独立研究，请直接发送问题。");
      return;
    }
    const naturalDirector =
      !continuing &&
      !delivery &&
      !action &&
      !excerptPreview &&
      !knowledge &&
      !memoryScope &&
      !deliveredRevision &&
      !preparedTarget &&
      !selectedReview &&
      !selectedPart &&
      !attached &&
      !scopedShot;
    const intent =
      (excerptPreview ? "conversation" : action) ??
      (naturalDirector
        ? "director"
        : delivery
          ? "create_goal"
          : currentGoalId
            ? "continue_goal"
            : continuing && !knowledge
              ? "create_goal"
              : "conversation");
    if (intent === "revise_goal" && !canReviseGoal) return;
    if (
      (intent === "continue_goal" || (intent === "director" && currentGoalId && !goalFinished)) &&
      (!currentGoal || !currentGoalReady)
    ) {
      setError("此目标目前无法继续讨论，请查看目标状态。");
      return;
    }
    if (intent === "continue_goal" && (research || knowledge)) {
      setError("继续讨论目标前，请退出当前研究或知识讨论。");
      return;
    }
    const input: ConversationInput = {
      resume_policy: "manual",
      content: text,
      intent,
      ...userClock(),
      ...(delivery && { delivered_film_base: delivery.base }),
      ...(intent === "continue_goal" &&
        currentGoal && {
          master_run_id: currentGoal.id,
          purpose: "discussion" as const,
        }),
      ...(intent === "director" &&
        currentGoalReady &&
        currentGoal && {
          master_run_id: currentGoal.id,
          expected_run_revision: currentGoal.revision,
        }),
      ...(intent === "revise_goal" &&
        currentGoal && {
          master_run_id: currentGoal.id,
          expected_run_revision: currentGoal.revision,
          ...(predecessorTurnId && { predecessor_turn_id: predecessorTurnId }),
        }),
      ...(research && { research_ref: research.research_ref }),
      ...(knowledge && { knowledge_ref: knowledge.knowledge_ref }),
      ...(selectedPart && { media_parts: [selectedPart] }),
      ...(selectedReview && { frame_review: true, media_parts: selectedReview.parts }),
      ...(attached && {
        media_parts: [
          {
            kind: "artifact",
            artifact_id: attached.id,
            expected_content_hash: attached.hash,
            transform: { max_edge: 1024, frame_time_ms: attached.time },
          },
        ],
      }),
      ...(!delivery && target),
      ...(intent === "conversation" &&
        !excerptPreview &&
        memoryScope &&
        !selectedReview && { memory_scope: memoryScope }),
    };
    submitLock.current = true;
    if (historyOffset !== null) changeHistory(null);
    followLatest.current = true;
    setModelSetup(false);
    setError(null);
    send.mutate({ input });
  }

  function regenerateShotSuggestion() {
    if (
      !shotScope ||
      shotScope.shot.id !== scopedShot ||
      shotScope.dirty ||
      submitLock.current ||
      awaitingReply ||
      !composerReady ||
      scopePending
    )
      return;
    const shot = shotScope.shot;
    const original = [...messages]
      .reverse()
      .find((item) => item.turn_id === activityTurnId && item.role === "user")?.content;
    const prompt = "请根据这条镜头最新保存的内容重新拟定修改建议。";
    const content =
      original && prompt.length + original.length + 1 <= 16000
        ? prompt + "\n" + original
        : (original ?? prompt);
    submitLock.current = true;
    followLatest.current = true;
    setError(null);
    send.mutate({
      input: {
        intent: "conversation",
        resume_policy: "manual",
        content,
        ...userClock(),
        ui_context: { ...subject?.context, selected_refs: [{ kind: "shot", id: shot.id }] },
        expected_versions: { [`shot:${shot.id}`]: shot.version },
      },
    });
  }

  const fillPrompt = useCallback(
    (prompt: string) => {
      setQuestion((current) => {
        const separator = current.endsWith("\n") ? "" : "\n";
        const next = current.trim() ? `${current}${separator}${prompt}` : prompt;
        return current.endsWith(prompt) || next.length > 16000 ? current : next;
      });
      requestAnimationFrame(() => {
        const input = composerInput.current;
        input?.focus();
        input?.setSelectionRange(input.value.length, input.value.length);
      });
    },
    [setQuestion],
  );
  const appliedTemplate = useRef<number | null>(null);
  useEffect(() => {
    if (!templateDraft || !composerReady || appliedTemplate.current === templateDraft.id) return;
    appliedTemplate.current = templateDraft.id;
    fillPrompt(templateDraft.text);
  }, [composerReady, templateDraft, fillPrompt]);

  const compactMediaContext = Boolean(inlineMediaMessage);
  const currentMediaCard = preview && (
    <article
      className={`studio-context-card${compactMediaContext ? " studio-context-compact" : ""}`}
      aria-label="当前讨论的画面"
    >
      {!compactMediaContext && <strong>当前讨论的画面</strong>}
      {attached ? (
        <img
          key={previewUrl}
          src={previewUrl}
          alt="将随消息发送的画面"
          onLoad={() => setLoadedPreview(previewUrl)}
          onError={() => setError("无法准备这张画面，请重新选择。")}
        />
      ) : compactMediaContext ? (
        <StudioMediaThumbnail
          key={preview.id}
          url={preview.url}
          video={preview.video}
          showPlaybackDetails={false}
        />
      ) : preview.video ? (
        <video
          key={preview.id}
          controls
          playsInline
          preload="metadata"
          src={preview.url}
          onPlay={(event) => {
            preview.player.current = event.currentTarget;
          }}
          onSeeking={(event) => {
            preview.player.current = event.currentTarget;
          }}
        />
      ) : (
        <img src={preview.url} alt="当前选中的画面" />
      )}
      <div className="studio-context-controls">
        {compactMediaContext && <strong>{attached ? "本条消息的附件" : "当前讨论的画面"}</strong>}
        {attached ? (
          <Button
            size={compactMediaContext ? "small" : undefined}
            tone="ghost"
            onClick={() => setAttachment(null)}
          >
            移除附件
          </Button>
        ) : (
          preview.contentHash && (
            <Button
              size={compactMediaContext ? "small" : undefined}
              tone="ghost"
              onClick={attachSelected}
            >
              {preview.video ? "附上当前视频帧" : "附上这张图片"}
            </Button>
          )
        )}
      </div>
    </article>
  );

  return (
    <aside
      id="project-chat-rail"
      className="institution-director"
      aria-label="项目导演对话"
      data-testid="creative-direction"
    >
      <header className="studio-chat-header">
        <Sparkle className="studio-chat-emblem" size={24} fill="currentColor" aria-hidden="true" />
        <div>
          <h2>AI 创意助手</h2>
          <p>随时告诉我你的想法，一起修改和完善作品。</p>
        </div>
        {workspaceMatches && (
          <Dropdown
            trigger={["click"]}
            menu={{
              selectedKeys: open ? ["direction"] : [],
              items: [
                {
                  key: "direction",
                  label: "创作方向",
                  onClick: () => setOpen(!open),
                },
                ...(onOpenModelSettings
                  ? [
                      {
                        key: "models",
                        label: "配置项目模型",
                        onClick: onOpenModelSettings,
                      },
                    ]
                  : []),
              ],
            }}
          >
            <Button tone="ghost" size="small" aria-label="创意助手工具" aria-haspopup="menu">
              <MoreHorizontal size={18} aria-hidden="true" />
            </Button>
          </Dropdown>
        )}
      </header>
      {workspaceMatches && (
        <div className="df-section-actions">
          <Button
            aria-expanded={goalsOpen}
            aria-controls="studio-delivery-goals"
            onClick={() => setGoalsOpen(!goalsOpen)}
          >
            持续目标
          </Button>
        </div>
      )}
      <div className="studio-chat-tools">
        {workspaceMatches && (
          <div id="studio-delivery-goals" hidden={!goalsOpen}>
            {goalsOpen && (
              <DeliveryGoals
                key={projectId}
                projectId={projectId}
                onDiscuss={beginGoalDiscussion}
                onReviseDelivery={beginDeliveryRevision}
              />
            )}
          </div>
        )}
        {shotScope && shotScope.shot.id === scopedShot && (
          <Disclosure key={scopedShot} title="过往镜头对话与提案" compact lazy>
            <DirectorAgentPanel
              projectId={projectId}
              {...shotScope}
              draftTarget={
                draftKey
                  ? {
                      hasText: question.length > 0,
                      copy: (text) => {
                        setQuestion((current) => (current.length > 0 ? current : text));
                        document.getElementById("project-director-message")?.focus();
                      },
                    }
                  : undefined
              }
            />
          </Disclosure>
        )}
        {open && workspaceMatches && (
          <div className="direction-editor">
            <Button
              tone="ghost"
              aria-expanded={compareOpen}
              onClick={() => void openComparison().catch(() => setError("无法读取创作方向"))}
            >
              比较故事方向
            </Button>
            {comparison && compareOpen && (
              <Dialog open size="wide" title="比较故事方向" onClose={() => setCompareOpen(false)}>
                <Button
                  tone="ghost"
                  disabled={!!question.trim() && question !== discussion?.prompt}
                  onClick={() => {
                    setQuestion(compareDirectionPrompt);
                    setCompareOpen(false);
                  }}
                >
                  请导演提供备选方向
                </Button>
                <StoryDirectionComparison
                  options={comparison.options}
                  sourceCitations={
                    messages.find(({ id }) => id === comparison.sourceMessageId)?.citations ?? []
                  }
                  selected={comparison.selected}
                  rejectionDrafts={comparison.rejectionDrafts}
                  onRejection={(index, value) => {
                    const rejectionDrafts = { ...comparison.rejectionDrafts };
                    if (value === null) delete rejectionDrafts[index];
                    else rejectionDrafts[index] = value;
                    setComparison({ ...comparison, rejectionDrafts, selected: null });
                    if (edit?.comparison) setEdit(null);
                  }}
                  onChange={(options) => {
                    const rejectionDrafts = Object.fromEntries(
                      Object.entries(comparison.rejectionDrafts).filter(
                        ([index]) => Number(index) < options.length,
                      ),
                    );
                    setComparison({ ...comparison, options, rejectionDrafts, selected: null });
                    if (edit?.comparison) setEdit(null);
                  }}
                  onPick={(index) => {
                    const rejections = directionRejections(comparison.rejectionDrafts);
                    setComparison({ ...comparison, selected: index });
                    setCompareOpen(false);
                    setEdit({
                      text: comparison.options[index].direction,
                      baseVersion: comparison.baseVersion,
                      comparison: {
                        options: comparison.options,
                        selected_index: index,
                        ...(rejections.length > 0 && { rejections }),
                        ...(comparison.sourceMessageId && {
                          source_message_id: comparison.sourceMessageId,
                        }),
                      },
                    });
                  }}
                />
                {comparison.sourceMessageId && threadId && (
                  <DirectionDiscussionSource
                    key={comparison.sourceMessageId}
                    projectId={projectId}
                    threadId={threadId}
                    messageId={comparison.sourceMessageId}
                  />
                )}
              </Dialog>
            )}
            <Field>
              <span>方向说明</span>
              <Textarea
                aria-label="创作方向"
                rows={3}
                value={draft}
                disabled={!direction.data || save.isPending}
                onChange={(event) => setDirectionDraft(event.target.value)}
              />
            </Field>
            {direction.isError && <p role="alert">无法读取方向说明。</p>}
            <Button
              disabled={
                !edit || save.isPending || (!draft.trim() && !direction.data?.direction.trim())
              }
              onClick={() => save.mutate()}
            >
              {edit && !draft.trim() && direction.data?.direction.trim()
                ? "清除创作方向"
                : "保存创作方向"}
            </Button>
          </div>
        )}
        {message && <p role="status">{message}</p>}
      </div>
      <DirectorTranscript
        projectId={projectId}
        transcript={transcript}
        followLatest={followLatest}
        latest={historyOffset === null}
        busy={
          historyOffset !== null ? olderThread.isFetching : Boolean(threadId && thread.isPending)
        }
      >
        {threadPage?.has_previous && (
          <Button onClick={() => changeHistory(Math.max(0, threadPage.offset - threadPage.limit))}>
            查看更早的对话
          </Button>
        )}
        {historyOffset !== null && (
          <>
            {olderThread.isPending && <p role="status">正在读取较早的对话…</p>}
            {olderThread.isError && (
              <Button onClick={() => void olderThread.refetch()}>重新读取较早的对话</Button>
            )}
            {threadPage &&
              threadPage.has_more &&
              threadPage.offset + threadPage.limit < (thread.data?.offset ?? 0) && (
                <Button onClick={() => changeHistory(threadPage.offset + threadPage.limit)}>
                  查看较新的对话
                </Button>
              )}
            <Button onClick={() => changeHistory(null)}>返回最新对话</Button>
          </>
        )}
        {discovery.isError && !threadId && (
          <p role="alert">
            项目对话读取失败。
            <Button onClick={() => void discovery.refetch()}>重新读取项目对话</Button>
          </p>
        )}
        {thread.isError && (
          <p role="alert">
            读取对话失败。
            <Button onClick={() => void thread.refetch()}>重试</Button>
          </p>
        )}
        {!messages.length &&
          !discovery.isError &&
          !thread.isError &&
          workspaceMatches &&
          (goal ? (
            <div className="studio-chat-project-goal">
              <strong>项目目标</strong>
              <p>{goal}</p>
            </div>
          ) : (
            !discovery.isPending &&
            (!threadId || !thread.isPending) && (
              <p className="studio-chat-empty">从一个想法或一条修改意见开始。</p>
            )
          ))}
        {visibleMessages.map((item) => (
          <article key={item.id} className="studio-chat-row" data-role={item.role}>
            <span className="studio-chat-avatar" aria-hidden="true">
              {item.role === "assistant" ? (
                <Sparkle size={15} fill="currentColor" />
              ) : (
                <UserRound size={15} />
              )}
            </span>
            <div className="studio-chat-bubble">
              <span className="sr-only">{item.role === "assistant" ? "导演" : "你"}</span>
              <p>{item.content}</p>
              {item.advisory && <small>{agentAdvisoryLabel(item.advisory)}</small>}
              {item.interjection_status && (
                <small>{agentInterjectionLabel(item.interjection_status)}</small>
              )}
              {item.role === "assistant" && (
                <CitationLinks citations={item.citations} projectId={projectId} />
              )}
              {item.question &&
                item.role === "assistant" &&
                item === last &&
                historyOffset === null &&
                item.id !== answeredId &&
                (replyTarget ? (
                  <DirectorQuestionChoices
                    options={item.question.options}
                    disabled={!canAnswer}
                    onPick={(option) => answerQuestion(item.id, option)}
                  />
                ) : (
                  !awaitingReply &&
                  !previous.isPending &&
                  !scopePending && <small>请在原讨论对象和版本下回答，或发送新的想法。</small>
                ))}
              {item.role === "user" && "knowledge_ref" in item && !!item.knowledge_ref && (
                <small>已引用项目固定知识版本</small>
              )}
              {item.role === "user" && "research_ref" in item && !!item.research_ref && (
                <small>已引用固定研究版本</small>
              )}
              {item.role === "user" &&
                item.media_parts?.map((part, index) => (
                  <img
                    key={index}
                    className="studio-chat-attachment"
                    alt="发送给导演的画面"
                    loading="lazy"
                    src={
                      part.kind === "public_asset"
                        ? publicVisionPreviewUrl(projectId, part)
                        : part.kind === "file"
                          ? fileVisionPreviewUrl(
                              projectId,
                              part.file_revision_id,
                              part.source_fragment_id,
                              part.expected_content_hash,
                              part.transform,
                            )
                          : artifactVisionPreviewUrl(
                              projectId,
                              part.artifact_id,
                              part.expected_content_hash,
                              part.transform?.frame_time_ms ?? null,
                              part.transform?.max_edge,
                              part.transform?.crop,
                            )
                    }
                  />
                ))}
              {item.frame_review &&
                item.role === "assistant" &&
                item.media_parts?.map((part, index) => {
                  const shotId = item.context?.selected_refs?.find(
                    (ref) => ref.kind === "shot",
                  )?.id;
                  if (!shotId || part.kind !== "artifact") return null;
                  const time = part.transform?.frame_time_ms;
                  const video = time !== null && time !== undefined;
                  return (
                    <a
                      key={index}
                      href={reviewTargetHref(projectId, {
                        shotId,
                        artifactId: part.artifact_id,
                        stage: video ? "formal_video" : "formal_keyframe",
                        reviewKind: video ? "video_drift" : "identity",
                        ...(video ? { frameTimeMs: String(time) } : {}),
                      })}
                    >
                      查看证据 {index + 1} · {video ? `${(time / 1000).toFixed(3)} 秒` : "静帧"}
                    </a>
                  );
                })}
              {!item.frame_review &&
                item.context?.selected_refs
                  ?.filter((ref) => ref.kind === "artifact")
                  .map((ref) => (
                    <ActionLink
                      key={ref.id}
                      tone="ghost"
                      to="/projects/$projectId"
                      params={{ projectId }}
                      search={{
                        shotId: item.context?.selected_refs?.find((r) => r.kind === "shot")?.id,
                        artifactId: ref.id,
                      }}
                      className={
                        item === inlineMediaMessage && preview?.id === ref.id
                          ? "studio-thread-media"
                          : undefined
                      }
                    >
                      {item === inlineMediaMessage && preview?.id === ref.id && (
                        <StudioMediaThumbnail
                          key={preview.id}
                          url={preview.url}
                          video={preview.video}
                        />
                      )}
                      查看本条讨论的画面
                    </ActionLink>
                  ))}
              {item.role === "assistant" && !item.frame_review && !item.research_ref?.excerpts && (
                <>
                  <DirectionReplyActions
                    text={item.content}
                    onCompare={(options) => {
                      void openComparison(options, item.id).catch(() =>
                        setError("无法读取创作方向"),
                      );
                    }}
                  />
                  <Disclosure title="回复操作" compact lazy>
                    <Button
                      tone="ghost"
                      onClick={() => {
                        setOpen(true);
                        setComparison(null);
                        queryClient
                          .fetchQuery({
                            queryKey: ["creative-direction", projectId],
                            queryFn: () => fetchCreativeDirection(projectId),
                          })
                          .then((row) =>
                            setEdit({
                              text: item.content,
                              baseVersion: row.profile_version,
                            }),
                          )
                          .catch(() => setError("无法读取创作方向"));
                      }}
                    >
                      采用为方向草稿
                    </Button>
                  </Disclosure>
                </>
              )}
            </div>
          </article>
        ))}
        {historyOffset === null &&
          awaitingReply &&
          !hasSavedReply &&
          (live?.text ||
            (!live?.finished &&
              Boolean(
                live?.message ||
                live?.toolSteps ||
                live?.modelSteps ||
                turnSummary?.model_calls ||
                turnSummary?.tool_calls ||
                workStartedAt,
              ))) && (
            <article className="studio-chat-row" data-role="assistant" aria-label="导演正在回复">
              <span className="studio-chat-avatar" aria-hidden="true">
                <Sparkle size={15} />
              </span>
              <div className="studio-chat-bubble">
                {live?.message && !live.finished && <small role="status">{live.message}</small>}
                {!live?.finished && (
                  <DirectorWorkTrace
                    key={streamTurnId}
                    rows={live?.rows ?? []}
                    toolSteps={Math.max(live?.toolSteps ?? 0, turnSummary?.tool_calls ?? 0)}
                    modelSteps={Math.max(live?.modelSteps ?? 0, turnSummary?.model_calls ?? 0)}
                    startedAt={workStartedAt}
                    running={awaitingReply}
                    answerLength={live?.text.length ?? 0}
                    usageAdvisory={usageAdvisory}
                  />
                )}
                {!live?.finished && contextUtilization !== null && (
                  <small data-testid="director-live-context-use">
                    最近一次实报的上下文窗口已用 {contextUtilization}%
                  </small>
                )}
                {live?.text && <p>{live.text}</p>}
              </div>
            </article>
          )}
        {visibleGoalId && threadId && !goalsOpen && (
          <ConversationGoalCard
            key={`${projectId}:${threadId}:${visibleGoalId}`}
            projectId={projectId}
            threadId={threadId}
            goalId={visibleGoalId}
            focusRequest={focusedGoal}
            canFocus={canFocusGoal}
            onDiscuss={beginGoalDiscussion}
            onReviseDelivery={beginDeliveryRevision}
            onReadyPlanChange={setReadyPlanGoalId}
          />
        )}
        {discussion && (
          <article
            className="studio-context-card"
            aria-label={
              excerptPreview
                ? "将随消息发送的原文"
                : knowledge
                  ? "将随消息发送的知识正文"
                  : "将随消息发送的研究正文"
            }
          >
            <strong>{discussion.label}</strong>
            {excerptPreview ? (
              <Disclosure title="核对原文和接收方" compact lazy>
                <ResearchExcerptPreviewCard preview={excerptPreview} />
              </Disclosure>
            ) : (
              <ContentFields value={discussion.body} />
            )}
            <Button tone="ghost" onClick={() => studio?.showAttachment(null)}>
              {knowledge ? "移除知识附件" : "移除研究附件"}
            </Button>
          </article>
        )}
        {selection && selectedPart && (
          <article className="studio-context-card">
            <strong>{selection.label}</strong>
            <img
              key={previewUrl}
              src={previewUrl}
              alt={
                selectedPart?.kind === "public_asset"
                  ? "将随消息发送的公共画面"
                  : "将随消息发送的资料片段"
              }
              onLoad={() => setLoadedPreview(previewUrl)}
              onError={() => {
                setLoadedPreview("");
                setError("素材已变更或无法预览，请重新选择。");
              }}
            />
            <Button tone="ghost" onClick={() => studio?.showAttachment(null)}>
              移除附件
            </Button>
          </article>
        )}
        {selection && selectedReview && (
          <article className="studio-context-card" aria-label="将随消息发送的审片画面">
            <strong>
              {selection.label} · {selectedReview.parts.length} 张
            </strong>
            <p>只发送这些画面供导演提出建议。不会发送或检查音频、字幕，也不会替你通过审片。</p>
            {selectedReview.parts.map((part, index) => (
              <img
                key={index}
                src={artifactVisionPreviewUrl(
                  projectId,
                  part.artifact_id,
                  part.expected_content_hash,
                  part.transform?.frame_time_ms ?? null,
                  part.transform?.max_edge,
                )}
                alt={`审片画面 ${index + 1}`}
              />
            ))}
            <Button tone="ghost" onClick={() => studio?.showAttachment(null)}>
              移除审片附件
            </Button>
          </article>
        )}
        {!compactMediaContext && currentMediaCard}
        {!pendingRequest &&
          !error &&
          (observed?.status === "failed" || staleContext) &&
          !indeterminate && <p role="alert">{agentTurnFailureMessage(observedStopReason)}</p>}
        {indeterminate && (
          <section className="studio-context-card director-action-card" aria-label="请求结果待核对">
            <p role="status">
              {turnSummary?.submission_check === "verified"
                ? "已找到原请求的处理回执。这条对话已经结束。"
                : turnSummary?.submission_check === "unverifiable"
                  ? "模型暂未提供可查询的结果。你可以继续讨论，也可以重新发起这条要求。"
                  : "模型还没有返回确定结果，正在核对原请求。你可以继续讨论。"}
            </p>
            <div className="df-section-actions">
              <Button
                onClick={() => {
                  void observedReceipt.refetch();
                  void previous.refetch();
                }}
              >
                查看状态
              </Button>
              {turnSummary?.retry_candidate && confirmNewFor !== observed.id && (
                <Button onClick={() => setConfirmNewFor(observed.id)}>重新发起</Button>
              )}
            </div>
            {turnSummary?.retry_candidate && confirmNewFor === observed.id && (
              <div>
                <p>上一次请求可能已被模型处理。确认后会单独发送一次，产生新的模型调用。</p>
                <Button disabled={retryTurn.isPending} onClick={() => startRetry(true)}>
                  确认重新发起
                </Button>
                <Button tone="ghost" onClick={() => setConfirmNewFor(null)}>
                  取消
                </Button>
              </div>
            )}
          </section>
        )}
        {!awaitingReply && !indeterminate && turnSummary?.retry_candidate && (
          <Button disabled={retryTurn.isPending} onClick={() => startRetry(false)}>
            {isDirectorTargetChanged(observed?.status)
              ? "基于最新版本重新生成"
              : turnSummary.halt_receipt?.can_resume
                ? "从已核对的结果继续"
                : "按原要求重试这一轮"}
          </Button>
        )}
        {retryTurn.isError && <p role="alert">{agentErrorMessage(retryTurn.error)}</p>}
        {!awaitingReply && nextStep && (
          <Button onClick={() => fillPrompt(nextStep)}>{nextStep}</Button>
        )}
        {turnSummary && (
          <DirectorTurnUsage
            turnSummary={turnSummary}
            modelUsage={modelUsage}
            contextUtilization={contextUtilization}
            usageAdvisory={usageAdvisory}
          />
        )}
        {turnSummary?.status === "completed" &&
          !indeterminateTransport(turnSummary.transport_status) && (
            <DirectorMemoryOutcome turn={turnSummary} messages={messages} />
          )}
        {((memory && (memory.items.length > 0 || memory.forgotten_in_last_update > 0)) ||
          (personalSkill && personalSkill.status !== "removed")) && (
          <Disclosure title="对话记忆">
            {personalSkill && personalSkill.status !== "removed" && (
              <section aria-label="项目个人创作技能">
                <p>
                  个人创作技能 · 第 {personalSkill.version} 版
                  {personalSkill.status === "active"
                    ? ` · ${personalSkill.quotes?.join(" / ")}`
                    : " · 来源已失效"}
                </p>
                <button
                  type="button"
                  disabled={updatePersonalSkill.isPending}
                  onClick={() => updatePersonalSkill.mutate(null)}
                >
                  移除个人创作技能
                </button>
              </section>
            )}
            {updatePersonalSkill.error && <p role="alert">{updatePersonalSkill.error.message}</p>}
            {updateMemoryPromotion.error && (
              <p role="alert">{agentErrorMessage(updateMemoryPromotion.error)}</p>
            )}
            {!!memory?.forgotten_in_last_update && (
              <p>上次更新已忘记 {memory.forgotten_in_last_update} 条记忆。</p>
            )}
            {!!memory?.items.length && threadId && (
              <DirectorMemoryNotes
                projectId={projectId}
                context={target.ui_context}
                items={memory.items}
                threadId={threadId}
                skillId={personalSkill?.source_preference_id}
                replacing={personalSkill?.status === "active"}
                saving={updatePersonalSkill.isPending}
                onSave={(id) => updatePersonalSkill.mutate(id)}
                promotingId={
                  updateMemoryPromotion.isPending ? updateMemoryPromotion.variables?.itemId : null
                }
                onPromote={(id) => updateMemoryPromotion.mutate({ action: "promote", itemId: id })}
                onWithdraw={(id) =>
                  updateMemoryPromotion.mutate({ action: "withdraw", itemId: id })
                }
                canPrepare={Boolean(
                  composerReady &&
                  !question.trim() &&
                  !currentGoalId &&
                  !deliveredRevision &&
                  !awaitingReply &&
                  !send.isPending &&
                  !scopePending &&
                  !shotDirty &&
                  !selection &&
                  !attached,
                )}
                onPrepare={(prompt) => {
                  setMemoryChoice(null);
                  setPreparedFor(scopeKey);
                  if (preparedKey) sessionStorage.setItem(preparedKey, scopeKey);
                  fillPrompt(prompt);
                }}
              />
            )}
          </Disclosure>
        )}
        {typeof activityTurnId === "string" && activityTurnId && (
          <ProjectAgentActivity
            key={activityTurnId}
            projectId={projectId}
            turnId={activityTurnId}
          />
        )}
        {awaitingReply && !live?.finished && !live?.text && !live?.message && (
          <p role="status">
            {receipt.isError || receiptMismatch
              ? "暂未确认本次消息的处理状态。请重新读取原回执。"
              : receipt.data === null && !(pendingAnswer && acceptedPending)
                ? pendingAnswer
                  ? "暂未查到回答回执。草稿和附件已保留。"
                  : "暂未找到这条消息。可以再查一次，也可以继续发送原消息。"
                : turnSummary?.queued_reason === "waiting_predecessor"
                  ? "补充要求已接收，将在前一轮结束后按最新项目内容处理。"
                  : activeTurn?.status === "awaiting_execution"
                    ? "正在等待制作结果，已有进度可在目标中查看。"
                    : activeTurn?.status === "queued"
                      ? "导演已收到消息，正在排队。"
                      : "正在等待导演回复…"}
          </p>
        )}
        {!scopedShot &&
          threadId &&
          visibleProposalIds.map((proposalId) => (
            <StoryCastProposalCard
              key={`story-cast:${proposalId}`}
              projectId={projectId}
              threadId={threadId}
              proposalId={proposalId}
              onContinue={() => fillPrompt("根据已确认的人物和故事，继续制定完整制作方案。")}
            />
          ))}
        {threadId &&
          visibleProposalIds.map((proposalId) => (
            <AgentProposalCard
              key={proposalId}
              proposalId={proposalId}
              projectId={projectId}
              shot={shotScope?.shot.id === scopedShot ? shotScope?.shot : undefined}
              dirty={shotScope?.dirty ?? false}
              threadId={threadId}
              queryPrefix={["direction-thread", projectId, threadId, "shot-proposal"]}
              enabled
              hideOtherScopes
              promptOnly={!scopedShot}
              onRegenerate={
                !awaitingReply && !scopePending && composerReady
                  ? regenerateShotSuggestion
                  : undefined
              }
              onApplied={() => shotScope?.onApplied()}
              onReadRefresh={async () => {
                await Promise.all([
                  queryClient.invalidateQueries({
                    queryKey: queryKeys.scene.workspaceRoot(projectId),
                  }),
                  queryClient.invalidateQueries({ queryKey: queryKeys.shot.list(projectId) }),
                  queryClient.invalidateQueries({
                    queryKey: ["direction-thread", projectId, threadId],
                    exact: true,
                  }),
                ]);
              }}
            />
          ))}
      </DirectorTranscript>
      <div className="studio-chat-composer">
        {compactMediaContext && currentMediaCard}
        <div className="studio-chat-feedback">
          {pendingRequest &&
            !submitting &&
            (receipt.isError || receiptMismatch || receipt.data === null) && (
              <Button tone="ghost" onClick={() => void receipt.refetch()}>
                重新读取本次回执
              </Button>
            )}
          {canResendAnswer && (
            <Button tone="ghost" onClick={resendAnswer}>
              重试原回答
            </Button>
          )}
          {pendingRequest &&
            !pendingAnswer &&
            receipt.data === null &&
            !receipt.isFetching &&
            !submitting && (
              <Button
                tone="ghost"
                disabled={
                  !pendingRetry &&
                  (!question.trim() || (!!previewUrl && loadedPreview !== previewUrl))
                }
                onClick={() =>
                  pendingRetry
                    ? startRetry(pendingRetry.confirmUnknown, pendingRetry)
                    : submitMessage(pendingRequest)
                }
              >
                {pendingRetry ? "继续提交这次已确认的请求" : "继续发送原消息"}
              </Button>
            )}
          {error && !indeterminate && (
            <p role="alert">
              {error}
              {modelSetup && (
                <ExternalLink
                  type="link"
                  href={modelSettingsHref}
                  onClick={
                    onOpenModelSettings &&
                    ((event) => {
                      event.preventDefault();
                      onOpenModelSettings();
                    })
                  }
                >
                  配置项目模型
                </ExternalLink>
              )}
            </p>
          )}
          {subject && (
            <p data-testid="director-current-scope" className="muted">
              当前讨论 · {subject.label}
            </p>
          )}
          {currentGoalId && (
            <div className="df-section-actions">
              <span>{currentGoal ? "继续讨论 · " + currentGoal.goal : "上次选择的制作目标"}</span>
              <span role="status">
                {goalReadError
                  ? "暂时无法读取原目标，草稿已保留。"
                  : goalReadPending
                    ? "正在核对原目标，草稿已保留。"
                    : !currentGoal
                      ? "无法核对原目标所在的项目对话，草稿已保留。"
                      : goalFinished
                        ? "这项制作目标已结束。草稿已保留，退出目标讨论后可以继续。"
                        : !currentGoalReady
                          ? "此目标当前无法续聊，草稿已保留。"
                          : goalTurnMismatch
                            ? "导演正在处理另一轮消息，结束后可继续发送这份目标草稿。"
                            : currentGoal.status === "paused"
                              ? "制作已暂停，继续讨论不会恢复执行。"
                              : null}
              </span>
              {goalReadError && (
                <Button
                  type="button"
                  onClick={() => {
                    if (goalIdForRead) void currentGoalRead.refetch();
                    if (!threadId) void discovery.refetch();
                  }}
                >
                  重新读取目标
                </Button>
              )}
              <Button
                onClick={() => {
                  selectGoalDiscussion(null);
                  setError(null);
                  composerInput.current?.focus();
                }}
              >
                退出目标讨论
              </Button>
            </div>
          )}
          {deliveredRevision && (
            <div className="df-section-actions" aria-label="已交付修改依据" role="group">
              <span>
                从已交付版本修改 · {deliveredRevision.goal} · v
                {deliveredRevision.base.plan_revision}
                。普通发送只讨论，点击“按这版制定新方案”才会创建新目标。
              </span>
              <Button
                disabled={awaitingReply || send.isPending}
                onClick={() => setDeliveredRevision(null)}
              >
                取消使用这版成片
              </Button>
            </div>
          )}
          {movedReference && (
            <p role="status">
              创作参考的讨论对象或附件已变化。请返回原对象并移除新附件，或清空草稿后重新起草。
            </p>
          )}
          {!currentGoalId &&
            !deliveredRevision &&
            !selectedReview &&
            !excerptPreview &&
            !preparedTarget &&
            composerReady && (
              <DirectorMemoryScope
                projectId={projectId}
                context={target.ui_context}
                selected={memoryScope}
                disabled={scopePending || shotDirty || awaitingReply || send.isPending}
                onChange={(scope) => setMemoryChoice(scope ? { key: scopeKey, scope } : null)}
              />
            )}
          {shotDirty && (
            <p role="status" data-testid="director-agent-dirty-guard">
              镜头有未保存修改，请先保存后发送或采纳。
            </p>
          )}
          {composer?.setActionHost && (
            <div ref={composer.setActionHost} className="df-section-actions" />
          )}
          {!excerptPreview &&
            (!knowledge || deliveredRevision) &&
            !currentGoalId &&
            !selectedReview &&
            !preparedTarget && (
              <Button
                disabled={
                  !composerReady ||
                  !question.trim() ||
                  send.isPending ||
                  awaitingReply ||
                  !!pendingRequest ||
                  shotDirty ||
                  scopePending
                }
                onClick={() => submitMessage(undefined, true)}
              >
                {deliveredRevision
                  ? "按这版制定新方案"
                  : research
                    ? "根据这份研究制定制作方案"
                    : "制定完整制作方案"}
              </Button>
            )}
          {canInterject && !excerptPreview && !selectedReview && !preparedTarget && (
            <Button
              disabled={
                !question.trim() ||
                question.trim() === sentText.current?.trim() ||
                interject.isPending ||
                shotDirty ||
                scopePending
              }
              onClick={submitInterjection}
            >
              {interject.isPending ? "正在发送插话…" : "在本轮插话"}
            </Button>
          )}
          {activeTurn &&
            ["queued", "thinking", "awaiting_execution"].includes(activeTurn.status) && (
              <Button disabled={stopTurn.isPending} onClick={() => stopTurn.mutate()}>
                {turnSummary?.queued_reason === "waiting_predecessor"
                  ? "取消这条排队补充"
                  : "停止当前回复"}
              </Button>
            )}
          {stopTurn.isError && <p role="alert">{stopTurn.error.message}</p>}
          {canReviseGoal && !excerptPreview && !preparedTarget && (
            <Button
              disabled={!question.trim() || send.isPending || shotDirty || scopePending}
              onClick={() => submitMessage(undefined, false, "revise_goal")}
            >
              {currentGoal?.current_plan_id ? "按这条要求调整制作方案" : "按这条要求继续制定方案"}
            </Button>
          )}
        </div>
        {composerReady && shotScope && shotScope.shot.id === scopedShot && !currentGoal && (
          <ShotSpeakerChooser
            projectId={projectId}
            shot={shotScope.shot}
            disabled={!canChooseSpeaker}
            onChoose={submitSpeakerChoice}
          />
        )}
        {composerReady && (
          <div className="studio-chat-shortcuts" role="group" aria-label="快捷创作建议">
            {(preview ? MEDIA_PROMPTS : STORY_PROMPTS).map(({ label, text }) => (
              <Button
                key={label}
                className="studio-chat-shortcut"
                size="small"
                onClick={() => fillPrompt(text)}
              >
                <Sparkle size={12} fill="currentColor" aria-hidden="true" />
                {label}
              </Button>
            ))}
          </div>
        )}
        <form
          className="studio-chat-input"
          onSubmit={(event) => {
            event.preventDefault();
            submitMessage();
          }}
        >
          <Textarea
            ref={composerInput}
            id="project-director-message"
            aria-label="给导演的想法"
            placeholder="输入你想修改或完善的地方…"
            onKeyDown={(event) => {
              if (
                event.key !== "Enter" ||
                event.shiftKey ||
                event.nativeEvent.isComposing ||
                event.nativeEvent.keyCode === 229
              )
                return;
              event.preventDefault();
              if (!event.repeat) submitMessage();
            }}
            rows={2}
            maxLength={16000}
            disabled={!composerReady}
            value={question}
            onChange={(event) => setQuestion(event.target.value)}
          />
          <Button
            aria-label="发送给导演"
            data-testid="director-agent-send"
            type="submit"
            tone="primary"
            disabled={
              (!!previewUrl && loadedPreview !== previewUrl) ||
              !composerReady ||
              !question.trim() ||
              send.isPending ||
              shotDirty ||
              scopePending ||
              movedReference ||
              (currentGoalId != null && !currentGoalReady) ||
              awaitingReply
            }
          >
            <Send size={17} />
          </Button>
        </form>
      </div>
    </aside>
  );
}
