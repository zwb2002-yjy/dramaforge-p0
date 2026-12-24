import { AgentProposalCard } from "./AgentProposalCard";
import { DirectorMemoryOutcome } from "./DirectorMemory";
import { useDirectorTurnStream } from "./useDirectorTurnStream";
import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { Button, Disclosure, RecordItem, RecordList } from "../../components/ui";
import {
  getSelectedWorkspaceId,
  subscribeSelectedWorkspaceId,
} from "../../lib/navigationPreferences";
import { queryKeys } from "../../lib/queryKeys";
import { fetchCurrentUser, type UserRead } from "../access/api";
import type { ShotLite } from "../shots/api";
import {
  getDirectorAgentRequest,
  listDirectorAgentActivity,
  listDirectorTurns,
  readDirectorAgentThread,
  stopDirectorAgentTurn,
} from "./api";
import {
  agentErrorMessage,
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
