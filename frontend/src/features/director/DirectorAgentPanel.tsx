import { DirectorMemoryOutcome } from "./DirectorMemory";
import { ShotSpeakerProposalDetail } from "./ShotSpeakerProposalDetail";
import { savedSpeakerChange } from "./savedDialogueSpeaker";
import { CitationLinks } from "../knowledge/SourceExcerptDrawer";
import { useDirectorTurnStream } from "./useDirectorTurnStream";
import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  Button,
  Disclosure,
  MetadataList,
  RecordItem,
  RecordList,
  SectionHeader,
} from "../../components/ui";
import {
  getSelectedWorkspaceId,
  subscribeSelectedWorkspaceId,
} from "../../lib/navigationPreferences";
import { queryKeys } from "../../lib/queryKeys";
import { fetchCurrentUser, type UserRead } from "../access/api";
import type { ShotLite } from "../shots/api";
import {
  type AgentProposalRead,
  applyDirectorAgentProposal,
  getDirectorAgentProposal,
  getDirectorAgentRequest,
  listDirectorAgentActivity,
  listDirectorTurns,
  readDirectorAgentThread,
  stopDirectorAgentTurn,
} from "./api";
import {
  agentErrorMessage,
  agentProposalResultLabel,
  agentStatusLabel,
  agentTurnFailureMessage,
  agentAdvisoryLabel,
  agentInterjectionLabel,
} from "./agentPanelLabels";
import {
  agentPanelStorageKey,
  readAgentPanelRecovery,
  settleAgentPanelRecovery,
} from "./agentPanelStorage";

type Props = {
  projectId: string;
  shot: ShotLite;
  dirty: boolean;
  onApplied: () => void;
  draftTarget?: { hasText: boolean; copy: (text: string) => void };
};

const ACTIVE = new Set(["queued", "thinking", "awaiting_execution"]);
const TERMINAL = new Set([
  "completed",
  "failed",
  "cancelled",
  "stale",
  "awaiting_user",
  "rejected",
]);
/** A submission whose outcome the transport cannot resolve may still have been billed. */
const INDETERMINATE_TRANSPORT = new Set(["unknown_submission", "submission_started"]);
const message = (error: unknown) =>
  error instanceof Error
    ? error.message
    : typeof error === "string"
      ? error
      : "操作未完成，请核对状态。";
const record = (value: unknown): Record<string, unknown> | null =>
  value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
const ids = (value: unknown): string[] =>
  Array.isArray(value) ? value.filter((id): id is string => typeof id === "string") : [];

type ProposalItem = AgentProposalRead["items"][number];

/** Every command the backend proposal whitelist accepts, labelled for the card title. */
const COMMAND_LABELS = new Map<string, string>([
  ["story.set_script_document", "设定当前剧本"],
  ["story.upsert_episode", "新建或更新分集"],
  ["story.upsert_scene", "新建或更新场景"],
  ["story.upsert_shot", "新建或更新镜头"],
  ["story.delete_shot", "删除镜头"],
  ["story.delete_scene", "删除场景"],
  ["story.delete_episode", "删除分集"],
  ["shot.update_director_state", "更新镜头导演状态"],
  ["shot.update_image_prompt", "更新画面提示词"],
  ["shot.update_video_prompt", "更新视频提示词"],
  ["shot_reference.add", "添加镜头参考"],
  ["shot_reference.remove", "移除镜头参考"],
  ["asset_version.promote", "提升素材版本"],
  ["scene.update_design", "更新场景设计"],
  ["edit_session.apply_timeline_plan", "应用剪辑时间线方案"],
  ["editing.repair_proposal", "采纳剪辑修复建议"],
  ["director.master_run_plan_apply", "应用导演主运行方案"],
]);
/** Prompt commands keep their before/after rendering instead of the generic summary. */
const PROMPT_FIELDS = new Map<string, "image_prompt" | "video_prompt">([
  ["shot.update_image_prompt", "image_prompt"],
  ["shot.update_video_prompt", "video_prompt"],
]);
/** Commands that mutate this shot, so the local dirty and shot-version guard applies. */
const SHOT_TARGETED_COMMANDS = new Set([
  "shot.update_director_state",
  "shot.update_image_prompt",
  "shot.update_video_prompt",
  "shot_reference.add",
  "shot_reference.remove",
  "story.upsert_shot",
  "story.delete_shot",
]);
const PAYLOAD_FIELD_LABELS = new Map<string, string>([
  ["episode_number", "分集序号"],
  ["scene_number", "场景序号"],
  ["shot_number", "镜头序号"],
  ["title", "标题"],
  ["synopsis", "梗概"],
  ["location_name", "地点"],
  ["time_of_day", "时段"],
  ["shot_type", "景别"],
  ["camera_move", "运镜"],
  ["duration_seconds", "时长（秒）"],
  ["dialogue", "台词"],
  ["visual_description", "画面描述"],
  ["purpose", "用途"],
  ["resolution_mode", "解析方式"],
  ["sort_order", "排序"],
  ["format", "格式"],
  ["filename", "文件名"],
  ["action", "动作"],
  ["asset_id", "素材"],
  ["asset_version_id", "素材版本"],
  ["binding_id", "参考绑定"],
  ["shot_id", "镜头"],
  ["scene_id", "场景"],
  ["episode_id", "分集"],
]);
/** Blobs and internal bookkeeping never enter the preview, even when they are scalars. */
const SKIPPED_PAYLOAD_KEYS = new Set([
  "raw_text",
  "content_hash",
  "image_prompt",
  "video_prompt",
  "idempotency_key",
  "key",
]);
const PREVIEW_FIELD_LIMIT = 6;
const PREVIEW_VALUE_LIMIT = 60;
const PREVIEW_TEXT_LIMIT = 300;
const UUID = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

function boundedText(value: string, limit = PREVIEW_TEXT_LIMIT): string {
  const text = value.trim();
  return text.length > limit ? `${text.slice(0, limit)}…` : text;
}

function previewValue(value: unknown): string | null {
  if (typeof value === "number") return Number.isFinite(value) ? String(value) : null;
  if (typeof value === "boolean") return value ? "是" : "否";
  // Nested objects, arrays and other structures are never dumped into the card.
  if (typeof value !== "string") return null;
  const text = value.trim();
  if (!text) return null;
  if (UUID.test(text)) return `${text.slice(0, 8)}…`;
  return text.length > PREVIEW_VALUE_LIMIT ? `${text.slice(0, PREVIEW_VALUE_LIMIT)}…` : text;
}

/** A handful of scalar payload fields, so any command stays previewable and bounded. */
function payloadPreview(payload: Record<string, unknown>): { label: string; value: string }[] {
  const rows: { label: string; value: string }[] = [];
  for (const [key, raw] of Object.entries(payload)) {
    if (rows.length >= PREVIEW_FIELD_LIMIT) break;
    if (key.startsWith("_") || SKIPPED_PAYLOAD_KEYS.has(key)) continue;
    const value = previewValue(raw);
    if (value) rows.push({ label: PAYLOAD_FIELD_LABELS.get(key) ?? key, value });
  }
  return rows;
}

function impactPreview(item: ProposalItem): string {
  const parts = [
    item.impact.trim(),
    item.benefit.trim() && `收益：${item.benefit.trim()}`,
    item.cost.trim() && `代价：${item.cost.trim()}`,
    item.risk.trim() && `风险：${item.risk.trim()}`,
  ].filter((part) => part !== "");
  return parts.length ? boundedText(parts.join("；")) : "";
}

/** The backend revalidates target versions; its per-item reason is what the user needs. */
function failureNotice(failed: Record<string, unknown>[] | undefined): string | null {
  const reasons = (failed ?? [])
    .map((entry) => (typeof entry.error === "string" ? boundedText(entry.error, 120) : ""))
    .filter((text) => text !== "");
  return reasons.length ? `部分建议未能处理：${reasons.join("；")}` : null;
}

function subscribeVisibility(listener: () => void) {
  document.addEventListener("visibilitychange", listener);
  return () => document.removeEventListener("visibilitychange", listener);
}

export function DirectorAgentPanel(props: Props) {
  const user = useQuery({
    queryKey: queryKeys.auth.currentUser(),
    queryFn: fetchCurrentUser,
    staleTime: 0,
    refetchOnMount: "always",
    retry: false,
  });
  const workspaceId = useSyncExternalStore(subscribeSelectedWorkspaceId, getSelectedWorkspaceId);
  if (!user.isFetchedAfterMount || user.isFetching || user.isError || !user.data || !workspaceId)
    return (
      <p role="status">
        {user.isError ? "身份读取失败，请重新登录后恢复协作。" : "正在确认协作身份与工作空间…"}
      </p>
    );
  return (
    <AgentPanelScope
      key={`${user.data.id}:${workspaceId}:${props.projectId}:${props.shot.id}`}
      {...props}
      userId={user.data.id}
      workspaceId={workspaceId}
    />
  );
}

function AgentPanelScope({
  projectId,
  shot,
  dirty,
  onApplied,
  draftTarget,
  userId,
  workspaceId,
}: Props & { userId: string; workspaceId: string }) {
  const client = useQueryClient();
  const mounted = useRef(true);
  const latestDirty = useRef(dirty);
  latestDirty.current = dirty;
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const key = agentPanelStorageKey(userId, workspaceId, projectId, shot.id);
  const [recovery, setRecovery] = useState(() => readAgentPanelRecovery(key));
  const [lastRequest] = useState(recovery.pending);
  const [offset, setOffset] = useState<number | undefined>();
  const [toolsOpen, setToolsOpen] = useState(false);
  const [activityOffset, setActivityOffset] = useState(0);
  const [error, setError] = useState<unknown>(null);
  const [copyStatus, setCopyStatus] = useState("");
  const enabled = useSyncExternalStore(
    subscribeVisibility,
    () => document.visibilityState !== "hidden",
  );
  const base = useMemo(
    () => [...queryKeys.director.turns(projectId, "shot", shot.id), userId, workspaceId, "agent"],
    [projectId, shot.id, userId, workspaceId],
  );
  const receiptKey = [...base, "receipt", lastRequest?.threadId, lastRequest?.requestKey];
  const current = () =>
    mounted.current &&
    getSelectedWorkspaceId() === workspaceId &&
    client.getQueryData<UserRead>(queryKeys.auth.currentUser())?.id === userId &&
    client.getQueryState(queryKeys.auth.currentUser())?.fetchStatus === "idle";
  const turns = useQuery({
    queryKey: [...base, "turns"],
    queryFn: ({ signal }) => listDirectorTurns(projectId, "shot", shot.id, 10, signal),
    enabled,
    retry: false,
  });
  const agentTurns = (turns.data ?? []).filter(
    (turn) => turn.turn_kind === "agent" && turn.thread_id,
  );
  const latest = agentTurns[0];
  const selected = lastRequest
    ? agentTurns.find((turn) => turn.request_key === lastRequest.requestKey)
    : latest;
  const threadId = lastRequest?.threadId ?? latest?.thread_id ?? null;
  const receipt = useQuery({
    queryKey: receiptKey,
    queryFn: ({ signal }) =>
      getDirectorAgentRequest(projectId, lastRequest!.threadId, lastRequest!.requestKey, signal),
    enabled: enabled && Boolean(lastRequest),
    retry: false,
  });
  const thread = useQuery({
    queryKey: [...base, "thread", threadId, offset ?? "latest"],
    queryFn: ({ signal }) => readDirectorAgentThread(projectId, threadId!, offset, signal),
    enabled: enabled && Boolean(threadId),
    retry: false,
  });
  const threadVerified =
    !thread.isError &&
    (thread.data
      ? thread.data.id === threadId &&
        thread.data.scope_type === "shot" &&
        thread.data.scope_entity_id === shot.id
      : false);
  const receiptMismatch = Boolean(receipt.data && receipt.data.acceptance.thread_id !== threadId);
  const scopeVerified = threadVerified && !receiptMismatch;
  const scopedReceipt = scopeVerified ? receipt.data : undefined;
  const receiptTurn = scopedReceipt?.turn;
  const scopedTurn = scopeVerified && selected?.thread_id === threadId ? selected : undefined;
  const status = receiptTurn?.status ?? scopedTurn?.status;
  const turnId = receiptTurn?.turn_id ?? scopedTurn?.id;
  const revision = receiptTurn?.version ?? scopedTurn?.revision;
  const stopReason = receiptTurn?.stop_reason ?? scopedTurn?.wait_reason;
  const transportStatus = receiptTurn?.transport_status ?? scopedTurn?.transport_status;
  const submissionUnknown =
    (typeof transportStatus === "string" && INDETERMINATE_TRANSPORT.has(transportStatus)) ||
    stopReason === "unknown_submission";
  const active = Boolean(status && ACTIVE.has(status));
  const activity = useQuery({
    queryKey: [...base, "activity", turnId, activityOffset],
    queryFn: ({ signal }) => listDirectorAgentActivity(projectId, turnId!, activityOffset, signal),
    enabled: enabled && scopeVerified && toolsOpen && Boolean(turnId),
    retry: false,
  });
  const live = useDirectorTurnStream({
    projectId,
    workspaceId,
    userId,
    turnId,
    active: enabled && ((active && scopeVerified) || Boolean(recovery.pending && !turnId)),
    read(reason) {
      if (reason !== "activity") {
        void turns.refetch();
        if (lastRequest) void receipt.refetch();
        if (threadId) void thread.refetch();
      }
      if (toolsOpen) void activity.refetch();
    },
  });
  const proposalIds = scopeVerified
    ? [
        ...new Set([
          ...(live?.proposalIds ?? []),
          ...ids(receiptTurn?.proposal_ids),
          ...agentTurns
            .filter((turn) => turn.thread_id === threadId)
            .flatMap((turn) => ids(turn.output_snapshot.proposal_ids)),
        ]),
      ]
    : [];
  const refresh = async () => {
    await Promise.allSettled([
      turns.refetch(),
      ...(lastRequest ? [receipt.refetch()] : []),
      ...(threadId ? [thread.refetch()] : []),
      ...(scopeVerified && toolsOpen && turnId ? [activity.refetch()] : []),
      client.invalidateQueries({ queryKey: [...base, "proposal"] }),
      refreshFacts(),
    ]);
  };
  const refreshFacts = async () => {
    await Promise.allSettled([
      client.invalidateQueries({ queryKey: queryKeys.shot.workbench(projectId, shot.id) }),
      client.invalidateQueries({ queryKey: queryKeys.scene.workspace(projectId, shot.scene_id) }),
      client.invalidateQueries({ queryKey: queryKeys.shot.list(projectId) }),
      client.invalidateQueries({ queryKey: queryKeys.director.turns(projectId, "shot", shot.id) }),
    ]);
  };
  useEffect(() => {
    const result = receiptTurn;
    if (
      !result ||
      !TERMINAL.has(result.status) ||
      submissionUnknown ||
      (result.status === "completed" && result.transport_status !== "succeeded")
    )
      return;
    if (recovery.pending) {
      const next = settleAgentPanelRecovery(
        key,
        recovery.pending,
        result.status === "completed" && result.transport_status === "succeeded",
      );
      if (!next) return;
      setRecovery(next);
      void client.invalidateQueries({ queryKey: [...base, "thread"] });
      void client.invalidateQueries({ queryKey: [...base, "turns"] });
    }
  }, [receiptTurn, submissionUnknown, recovery, key, client, base]);

  const stop = useMutation({
    retry: false,
    mutationFn: async () => {
      if (!current() || !scopeVerified || !turnId || revision === undefined)
        throw new Error("请先核对本轮与镜头范围。");
      return stopDirectorAgentTurn(projectId, turnId, {
        expected_revision: revision,
        request_key: `stop:${crypto.randomUUID()}`,
      });
    },
    onSuccess: () => {
      if (!current()) return;
      void refresh();
    },
    onError: (failure) => {
      if (current()) setError(failure);
    },
  });
  const activityRows =
    scopeVerified && Array.isArray(activity.data?.tools) ? activity.data.tools : [];
  const unsentDraft = recovery.pending || !recovery.draft.trim() ? "" : recovery.draft;
  return (
    <section data-testid="director-agent-panel" data-shot-id={shot.id} aria-label="过往镜头对话">
      {unsentDraft && (
        <section aria-label="旧镜头未发草稿">
          <h4>旧镜头未发草稿</h4>
          <p style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{unsentDraft}</p>
          {draftTarget && (
            <div className="df-section-actions">
              <Button
                disabled={!enabled || draftTarget.hasText}
                onClick={() => {
                  if (!current() || draftTarget.hasText) return;
                  setCopyStatus("");
                  draftTarget.copy(unsentDraft);
                }}
              >
                复制到项目导演
              </Button>
              {draftTarget.hasText && (
                <Button
                  disabled={!enabled}
                  onClick={async () => {
                    if (!current()) return;
                    try {
                      await navigator.clipboard.writeText(unsentDraft);
                      if (current()) setCopyStatus("已复制旧草稿，项目草稿保留。");
                    } catch {
                      if (current()) setCopyStatus("可选取上方文字手动复制。");
                    }
                  }}
                >
                  复制旧草稿到剪贴板
                </Button>
              )}
            </div>
          )}
          {copyStatus && <p role="status">{copyStatus}</p>}
        </section>
      )}
      {dirty && (
        <p role="status" data-testid="director-agent-history-dirty-guard">
          镜头有未保存修改，请先保存后采纳。
        </p>
      )}
      <div className="df-section-actions">
        <Button
          data-testid="director-agent-refresh"
          onClick={() => void refresh()}
          disabled={!enabled}
        >
          核对状态
        </Button>
        {active && (
          <Button
            data-testid="director-agent-stop"
            disabled={stop.isPending}
            onClick={() => stop.mutate()}
          >
            {stop.isPending ? "正在停止…" : "停止本轮"}
          </Button>
        )}
      </div>
      <p role="status" data-testid="director-agent-status">
        {threadId && !scopeVerified
          ? "会话范围待核对，已暂停显示与操作。"
          : recovery.pending && !scopedReceipt
            ? "提交结果待核对；只查询已有回执，不会重新发送。"
            : agentStatusLabel(status)}
        {Boolean(status && TERMINAL.has(status) && submissionUnknown) &&
          " 提交状态待核实，请勿重复发送。"}
      </p>
      {scopeVerified &&
        live?.text &&
        !thread.data?.messages.some(
          (row) => row.role === "assistant" && row.turn_id === turnId,
        ) && <p className="studio-chat-bubble">{live.text}</p>}
      {status === "completed" && !submissionUnknown && receiptTurn && (
        <DirectorMemoryOutcome turn={receiptTurn} messages={thread.data?.messages ?? []} />
      )}
      {(status === "failed" || (status === "stale" && stopReason === "context_stale")) &&
        !submissionUnknown && <p role="alert">{agentTurnFailureMessage(stopReason)}</p>}
      {Boolean(error || receipt.isError || turns.isError) && (
        <p role="alert">{agentErrorMessage(error ?? receipt.error ?? turns.error)}</p>
      )}
      {thread.isError && <p role="alert">会话读取失败，请核对状态；这不表示没有消息。</p>}
      {((thread.data && !threadVerified) || receiptMismatch) && (
        <p role="alert">会话范围与当前镜头不一致，已隐藏内容并阻止操作。</p>
      )}
      {thread.data && scopeVerified && (
        <section aria-label="导演会话">
          <RecordList>
            {thread.data.messages.map((row) => (
              <RecordItem key={row.id} title={row.role === "user" ? "你" : "导演"}>
                <p style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{row.content}</p>
                {row.advisory && <small>{agentAdvisoryLabel(row.advisory)}</small>}
                {row.interjection_status && (
                  <small>{agentInterjectionLabel(row.interjection_status)}</small>
                )}
              </RecordItem>
            ))}
          </RecordList>
          <div className="df-section-actions">
            <Button
              disabled={!thread.data.has_previous}
              onClick={() => setOffset(Math.max(0, thread.data!.offset - thread.data!.limit))}
            >
              更早消息
            </Button>
            <Button
              disabled={!thread.data.has_more}
              onClick={() => setOffset(thread.data!.offset + thread.data!.limit)}
            >
              较新消息
            </Button>
            <Button onClick={() => setOffset(undefined)}>最新消息</Button>
          </div>
        </section>
      )}
      {proposalIds.map((id) => (
        <AgentProposalCard
          key={id}
          proposalId={id}
          projectId={projectId}
          shot={shot}
          dirty={dirty}
          threadId={threadId}
          queryPrefix={base}
          enabled={enabled}
          onReadRefresh={refreshFacts}
          onApplied={() => {
            if (current()) {
              void refreshFacts();
              if (!latestDirty.current) onApplied();
            }
          }}
        />
      ))}
      <Disclosure
        title="工具活动与诊断"
        testId="director-agent-tools"
        open={toolsOpen}
        onOpenChange={setToolsOpen}
        lazy
      >
        {error != null && <p>{message(error)}</p>}
        {activity.isError && <p role="alert">工具活动读取失败，请核对状态。</p>}
        <RecordList>
          {activityRows.map((raw, index) => {
            const row = record(raw);
            return (
              <RecordItem
                key={String(row?.call_id ?? index)}
                title={`步骤 ${String(row?.step ?? index + 1)}`}
                status={agentStatusLabel(typeof row?.status === "string" ? row.status : null)}
              >
                <p>{typeof row?.name === "string" ? row.name : "工具信息待核对"}</p>
              </RecordItem>
            );
          })}
        </RecordList>
        <Button
          disabled={activityOffset === 0}
          onClick={() => setActivityOffset(Math.max(0, activityOffset - 20))}
        >
          上一页活动
        </Button>
        <Button
          disabled={activityRows.length < 20}
          onClick={() => setActivityOffset(activityOffset + 20)}
        >
          下一页活动
        </Button>
      </Disclosure>
    </section>
  );
}

export function AgentProposalCard({
  proposalId,
  projectId,
  shot,
  dirty,
  threadId,
  queryPrefix,
  enabled,
  onApplied,
  onReadRefresh,
  onRegenerate,
  hideOtherScopes = false,
  promptOnly = false,
}: {
  proposalId: string;
  projectId: string;
  shot?: ShotLite;
  dirty: boolean;
  threadId: string | null;
  queryPrefix: unknown[];
  enabled: boolean;
  onApplied: () => void;
  onReadRefresh: () => Promise<void>;
  onRegenerate?: () => void;
  hideOtherScopes?: boolean;
  promptOnly?: boolean;
}) {
  const client = useQueryClient();
  const [error, setError] = useState<string | null>(null);
  const [choices, setChoices] = useState<Record<string, "accepted" | "rejected">>({});
  const key = [...queryPrefix, "proposal", proposalId];
  const proposal = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => getDirectorAgentProposal(projectId, proposalId, signal),
    enabled,
    retry: false,
  });
  const value = proposal.data;
  const itemShotId = (item: ProposalItem) =>
    typeof item.payload.shot_id === "string" ? item.payload.shot_id : null;
  const basis = (item: ProposalItem) => record(item.payload.prompt_basis);
  const promptProposal =
    Boolean(value?.items.length) &&
    value?.items.every((item) => {
      const observed = basis(item);
      return (
        PROMPT_FIELDS.has(item.command) &&
        typeof itemShotId(item) === "string" &&
        typeof item.expected_target_version === "number" &&
        typeof observed?.before === "string" &&
        typeof observed?.shot_number === "number" &&
        (value.scope_type === "shot"
          ? itemShotId(item) === value.scope_entity_id
          : value.scope_type === "scene"
            ? observed.scene_id === value.scope_entity_id
            : value.scope_type === "project" && value.scope_entity_id === projectId)
      );
    }) === true;
  const sameThread =
    value?.project_id === projectId && value.thread_id === threadId && threadId !== null;
  const owned =
    sameThread &&
    (promptProposal ||
      (!promptOnly && shot && value.scope_type === "shot" && value.scope_entity_id === shot.id));
  const items = owned ? value.items : [];
  const pending = items.filter((item) => item.status === "pending");
  const keptShots = value?.kept_shots ?? [];
  const batch = promptProposal && items.length + keptShots.length > 1;
  // Prompt items carry exact shot IDs; legacy shot-scoped operations use the proposal target.
  const targetsCurrentShot = (item: ProposalItem) => {
    const id = itemShotId(item);
    if (!shot) return false;
    if (id) return id === shot.id;
    return (
      SHOT_TARGETED_COMMANDS.has(item.command) &&
      value?.scope_type === "shot" &&
      value.scope_entity_id === shot.id
    );
  };
  const isSupported = (item: ProposalItem) => {
    const promptField = PROMPT_FIELDS.get(item.command);
    if (!COMMAND_LABELS.has(item.command)) return false;
    if ("dialogue_speaker_change" in item.payload)
      return (
        itemShotId(item) === shot?.id &&
        typeof item.expected_target_version === "number" &&
        savedSpeakerChange(item.command, item.payload) !== null
      );
    if (!promptField) return true;
    return (
      (promptProposal || itemShotId(item) === shot?.id) &&
      typeof item.payload[promptField] === "string"
    );
  };
  const staleForItem = (item: ProposalItem) => {
    return (
      shot &&
      targetsCurrentShot(item) &&
      typeof item.expected_target_version === "number" &&
      item.expected_target_version !== shot.version
    );
  };
  const acceptBlocked = (item: ProposalItem) =>
    !isSupported(item) || (targetsCurrentShot(item) && dirty) || staleForItem(item);
  const stale = pending.some(staleForItem);
  const staleForCurrentShot = pending.some(
    (item) => targetsCurrentShot(item) && staleForItem(item),
  );
  const staleSpeaker = pending.some(
    (item) =>
      targetsCurrentShot(item) && staleForItem(item) && "dialogue_speaker_change" in item.payload,
  );
  const unverified = pending.some(
    (item) => typeof item.expected_target_version === "number" && !targetsCurrentShot(item),
  );
  type Decision = { item_id: string; decision: "accepted" | "rejected" };
  const selected = pending.flatMap((item): Decision[] => {
    const decision = choices[item.id];
    return decision ? [{ item_id: item.id, decision }] : [];
  });
  const validDecision = ({ item_id, decision }: Decision) => {
    const item = pending.find((candidate) => candidate.id === item_id);
    return item && (decision !== "accepted" || !acceptBlocked(item));
  };
  function choose(item: ProposalItem, decision: Decision["decision"]) {
    if (batch) {
      setChoices((current) => {
        const next = { ...current };
        if (next[item.id] === decision) delete next[item.id];
        else next[item.id] = decision;
        return next;
      });
    } else {
      decide.mutate([{ item_id: item.id, decision }]);
    }
  }
  const decide = useMutation({
    retry: false,
    mutationFn: async (decisions: Decision[]) => {
      if (!owned || !decisions.length || !decisions.every(validDecision))
        throw new Error("请先保存修改或按最新镜头版本重新核对提案。");
      return applyDirectorAgentProposal(projectId, proposalId, {
        decisions,
        continue_after_apply: false,
      });
    },
    onSuccess: async (result, decisions) => {
      if (
        decisions.some(
          (entry) =>
            result.accepted?.includes(entry.item_id) &&
            pending.some((item) => item.id === entry.item_id && targetsCurrentShot(item)),
        ) ||
        (!promptProposal && (result.accepted?.length ?? 0) > 0)
      )
        onApplied();
      if ((result.accepted?.length ?? 0) > 0 || result.failed?.length) void onReadRefresh();
      setChoices({});
      setError(failureNotice(result.failed));
      await client.invalidateQueries({ queryKey: key });
    },
    onError: (failure) => {
      setError(`${agentErrorMessage(failure)} 未覆盖你的输入，请重新核对目标镜头版本。`);
      void client.invalidateQueries({ queryKey: key });
      void onReadRefresh();
    },
  });
  if (proposal.isError) return <p role="alert">提案读取失败，不能据此判断已采纳。{error}</p>;
  if (!value) return <p role="status">正在读取待采纳建议…</p>;
  if (!owned)
    return hideOtherScopes ? null : (
      <p role="alert">提案不属于当前项目对话或目标范围，已阻止操作。</p>
    );
  if (!pending.length && !batch)
    return (
      <section data-testid="director-agent-proposal-result" aria-label="建议处理结果">
        <RecordList>
          <RecordItem
            title={agentProposalResultLabel(
              value.status,
              value.items.map((item) => item.status),
            )}
          >
            {error && <p role="alert">{error}</p>}
          </RecordItem>
        </RecordList>
      </section>
    );
  return (
    <section
      className="director-action-card"
      data-testid="director-agent-proposal"
      aria-label="待采纳建议"
    >
      <SectionHeader title={pending.length ? "待采纳建议" : "改稿处理结果"} />
      <p>
        {batch
          ? `已核对 ${items.length + keptShots.length} 个镜头 · ${items.length} 项修改 · ${keptShots.length} 项建议保留 · 新增媒体生成 0 次。`
          : `${shot ? `第 ${shot.shot_number} 镜 · ` : ""}请逐项核对。待选建议尚未采纳，也没有据此生成或导出。`}
      </p>
      <CitationLinks citations={value.citations} projectId={projectId} />
      <RecordList>
        {(batch ? items : pending).map((item) => {
          const change = savedSpeakerChange(item.command, item.payload);
          const promptField = PROMPT_FIELDS.get(item.command);
          const before = basis(item)?.before;
          const number = basis(item)?.shot_number;
          const command = change
            ? "安排对白说话人"
            : (COMMAND_LABELS.get(item.command) ?? item.command);
          const label = typeof number === "number" ? `第 ${number} 镜 · ${command}` : command;
          const preview = promptField || change ? [] : payloadPreview(item.payload);
          const impact = impactPreview(item);
          const status =
            item.status === "accepted"
              ? "已采纳"
              : item.status === "rejected"
                ? "已拒绝"
                : item.status === "stale" || staleForItem(item)
                  ? "版本已变化，手改未覆盖"
                  : batch
                    ? "待决定"
                    : null;
          return (
            <RecordItem
              key={item.id}
              title={label}
              data-testid="director-agent-proposal-item"
              status={
                status ? (
                  <span>{status}</span>
                ) : (
                  !isSupported(item) && <span>当前界面不支持此建议</span>
                )
              }
            >
              <p data-testid="director-agent-rationale">{boundedText(item.rationale)}</p>
              {impact && <p data-testid="director-agent-impact">{impact}</p>}
              {change ? (
                <ShotSpeakerProposalDetail change={change} />
              ) : promptField ? (
                <>
                  <p>修改前 · 版本 {item.expected_target_version ?? "未知"}</p>
                  <p data-testid="director-agent-before" style={{ overflowWrap: "anywhere" }}>
                    {(typeof before === "string" ? before : shot?.[promptField]) || "（空）"}
                  </p>
                  {item.status !== "accepted" && shot && staleForItem(item) && (
                    <p>
                      最新内容 · 版本 {shot.version}：{shot[promptField] || "（空）"}
                    </p>
                  )}
                  <p>建议内容</p>
                  <p data-testid="director-agent-after" style={{ overflowWrap: "anywhere" }}>
                    {typeof item.payload[promptField] === "string"
                      ? item.payload[promptField]
                      : "建议内容待核对"}
                  </p>
                </>
              ) : (
                preview.length > 0 && (
                  <div data-testid="director-agent-payload">
                    <p>建议参数</p>
                    <MetadataList items={preview} />
                  </div>
                )
              )}
              {item.status === "pending" && (
                <div className="df-section-actions">
                  <Button
                    tone="accent"
                    data-testid="director-agent-apply"
                    aria-pressed={batch ? choices[item.id] === "accepted" : undefined}
                    disabled={acceptBlocked(item) || decide.isPending || !enabled}
                    onClick={() => choose(item, "accepted")}
                  >
                    {batch && typeof number === "number"
                      ? `采纳第 ${number} 镜`
                      : pending.length > 1
                        ? `采纳${label}`
                        : "采纳建议"}
                  </Button>
                  <Button
                    data-testid="director-agent-reject"
                    aria-pressed={batch ? choices[item.id] === "rejected" : undefined}
                    disabled={decide.isPending || !enabled}
                    onClick={() => choose(item, "rejected")}
                  >
                    {batch && typeof number === "number"
                      ? `拒绝第 ${number} 镜`
                      : pending.length > 1
                        ? `拒绝${label}`
                        : "拒绝建议"}
                  </Button>
                  {batch && choices[item.id] && (
                    <Button
                      disabled={decide.isPending || !enabled}
                      onClick={() => choose(item, choices[item.id])}
                    >
                      暂缓
                    </Button>
                  )}
                </div>
              )}
            </RecordItem>
          );
        })}
        {batch &&
          keptShots.map((keep) => (
            <RecordItem key={keep.shot_id} title={`第 ${keep.shot_number} 镜 · 建议保留`}>
              <p>
                核对版本 {keep.expected_version}：{keep.rationale}
              </p>
            </RecordItem>
          ))}
      </RecordList>
      {batch && pending.length > 0 && (
        <>
          <p>未作选择的项目暂缓处理。确认后只保存已选的改稿决定。</p>
          <Button
            tone="accent"
            disabled={
              !enabled || decide.isPending || !selected.length || !selected.every(validDecision)
            }
            onClick={() => decide.mutate(selected)}
          >
            确认所选决定（{selected.length}）
          </Button>
        </>
      )}
      {stale && (
        <p role="status" data-testid="director-agent-stale">
          {staleSpeaker
            ? "镜头版本已变化，请在当前镜头重新选择说话人。"
            : "一个或多个镜头版本已变化，请切换到对应镜头重新核对建议。"}
          {staleForCurrentShot && !batch && !staleSpeaker && onRegenerate && (
            <Button disabled={!enabled || dirty || decide.isPending} onClick={onRegenerate}>
              基于最新版本重新生成
            </Button>
          )}
        </p>
      )}
      {unverified && (
        <p role="status" data-testid="director-agent-unverified">
          非当前镜头的目标版本在确认时由后端核对；冲突不会覆盖已有修改。
        </p>
      )}
      {error && <p role="alert">{error}</p>}
    </section>
  );
}
