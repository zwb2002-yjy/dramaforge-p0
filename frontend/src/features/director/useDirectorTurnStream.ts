import { useEffect, useRef, useState } from "react";
import { subscribeWorkspaceEvents } from "../../lib/workspaceEvents";
import type { components } from "../../shared/api/generated";
import { directorToolLabel } from "./agentPanelLabels";
import { getDirectorTurnLive } from "./api";

type ReadReason = "fallback" | "proposal" | "activity" | "state" | "terminal";
type ModelUsage = components["schemas"]["DirectorUsageRead"];
type TranscriptUpdate = {
  scope: string;
  text: string;
  message: string;
  proposalIds: string[];
  finished: boolean;
  modelUsage: ModelUsage | null;
};

function modelUsageFromEvent(context: unknown): ModelUsage | null {
  if (!context || typeof context !== "object" || !("usage" in context)) return null;
  const usage = context.usage;
  if (!usage || typeof usage !== "object" || !("currency" in usage)) return null;
  if (typeof usage.currency !== "string") return null;
  return {
    currency: usage.currency,
    prompt_tokens:
      "prompt_tokens" in usage && typeof usage.prompt_tokens === "number"
        ? usage.prompt_tokens
        : null,
    completion_tokens:
      "completion_tokens" in usage && typeof usage.completion_tokens === "number"
        ? usage.completion_tokens
        : null,
    reported_cost:
      "reported_cost" in usage && typeof usage.reported_cost === "string"
        ? usage.reported_cost
        : null,
  };
}

const terminalStatuses = new Set([
  "completed",
  "cancelled",
  "failed",
  "stale",
  "awaiting_user",
  "rejected",
]);

export function useDirectorTurnStream({
  projectId,
  workspaceId,
  userId,
  turnId,
  active,
  read,
}: {
  projectId: string;
  workspaceId: string | null | undefined;
  userId: string | null | undefined;
  turnId: string | null | undefined;
  active: boolean;
  read: (reason: ReadReason) => void;
}) {
  const [update, setUpdate] = useState<TranscriptUpdate | null>(null);
  const notify = useRef(read);
  useEffect(() => {
    notify.current = read;
  }, [read]);
  const scope = JSON.stringify([userId, workspaceId, projectId, turnId]);

  useEffect(() => {
    if (!active || !userId || !workspaceId) return;
    const abort = new AbortController();
    let cursor = 0;
    let finished = false;
    let refreshing = false;
    let refreshAgain = false;
    const pending = new Map<number, Record<string, unknown>>();

    function apply(data: Record<string, unknown>) {
      const kind = data.kind;
      let message = typeof data.message === "string" ? data.message : undefined;
      if (kind === "tool_call" || kind === "tool_result") {
        const label = directorToolLabel(typeof data.tool_name === "string" ? data.tool_name : "");
        message =
          kind === "tool_call"
            ? `正在${label}`
            : `${label}，${data.status === "failed" ? "未完成" : "已返回结果"}`;
      }
      setUpdate((old) => {
        const prior = old?.scope === scope ? old : null;
        const text =
          kind === "answer_reset"
            ? ""
            : (prior?.text ?? "") +
              (kind === "token_delta" && typeof data.text === "string" ? data.text : "");
        return {
          scope,
          text,
          finished: false,
          modelUsage:
            (kind === "metrics" ? modelUsageFromEvent(data.context) : null) ??
            prior?.modelUsage ??
            null,
          message: message ?? prior?.message ?? "",
          proposalIds: Array.isArray(data.proposal_ids)
            ? data.proposal_ids.filter((id): id is string => typeof id === "string")
            : (prior?.proposalIds ?? []),
        };
      });
      if (kind === "tool_result") notify.current("activity");
      if (kind === "proposal_ready") notify.current("proposal");
    }

    function drain() {
      for (const sequence of pending.keys()) if (sequence <= cursor) pending.delete(sequence);
      let next = pending.get(cursor + 1);
      while (next) {
        pending.delete(++cursor);
        apply(next);
        next = pending.get(cursor + 1);
      }
    }

    async function refresh() {
      if (!turnId || !workspaceId || finished || abort.signal.aborted || refreshing) return;
      refreshing = true;
      const previousCursor = cursor;
      try {
        const snapshot = await getDirectorTurnLive(projectId, turnId, workspaceId, abort.signal);
        if (abort.signal.aborted || snapshot.turn_id !== turnId) return;
        finished = terminalStatuses.has(snapshot.status);
        const sequence = snapshot.sequence ?? 0;
        if (finished || sequence >= cursor) {
          cursor = sequence;
          setUpdate({
            scope,
            text: snapshot.text ?? "",
            message: snapshot.message ?? "",
            proposalIds: snapshot.proposal_ids,
            finished,
            modelUsage: snapshot.model_usage ?? null,
          });
        }
        if (finished) notify.current("terminal");
      } catch {
        if (!abort.signal.aborted) notify.current("fallback");
      } finally {
        refreshing = false;
      }
      if (abort.signal.aborted || finished) return;
      drain();
      if (refreshAgain || (cursor > previousCursor && pending.size > 0)) {
        // A new event may arrive after the snapshot query but before its response.
        refreshAgain = false;
        void refresh();
      }
    }

    const unsubscribe = subscribeWorkspaceEvents(workspaceId, (event) => {
      if (finished || abort.signal.aborted) return;
      if (event.kind === "open") {
        if (turnId) void refresh();
        else notify.current("fallback");
        return;
      }
      if (event.kind === "fallback") {
        notify.current("fallback");
        if (turnId) void refresh();
        return;
      }
      const { data } = event;
      if (data.project_id !== projectId || data.actor_id !== userId) return;
      if (!turnId) {
        if (data.kind === "state_changed") notify.current("fallback");
        return;
      }
      if (data.turn_id !== turnId) return;
      if (data.kind === "state_changed") {
        notify.current("state");
        if (refreshing) refreshAgain = true;
        else void refresh();
        return;
      }
      if (
        typeof data.sequence !== "number" ||
        !Number.isSafeInteger(data.sequence) ||
        data.sequence <= cursor
      )
        return;
      pending.set(data.sequence, data);
      if (refreshing) return;
      drain();
      if (pending.size > 0) void refresh();
    });
    return () => {
      abort.abort();
      unsubscribe();
    };
  }, [active, projectId, scope, turnId, userId, workspaceId]);

  return update?.scope === scope ? update : null;
}
