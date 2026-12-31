import { useEffect, useRef, useState } from "react";
import { subscribeWorkspaceEvents } from "../../lib/workspaceEvents";
import type { components } from "../../shared/api/generated";
import { directorToolLabel } from "./agentPanelLabels";
import { getDirectorTurnLive } from "./api";

type ReadReason = "fallback" | "proposal" | "activity" | "state" | "terminal";
type ModelUsage = components["schemas"]["DirectorUsageRead"];
type UsageAdvisory = components["schemas"]["UsageAdvisory"];
export type DirectorTraceRow = {
  /** The turn-wide operation number shared by a tool call and its result. */
  step: number;
  label: string;
  status: "running" | "done" | "failed";
};
type WorkTrace = {
  /** The newest operations this browser watched; older ones stay counted. */
  rows: DirectorTraceRow[];
  toolSteps: number;
  modelSteps: number;
};
type TranscriptUpdate = WorkTrace & {
  scope: string;
  text: string;
  message: string;
  proposalIds: string[];
  finished: boolean;
  modelUsage: ModelUsage | null;
  usageAdvisory: UsageAdvisory | null;
};

const TRACE_ROWS = 4;
const emptyTrace: WorkTrace = { rows: [], toolSteps: 0, modelSteps: 0 };
/** A quiet running turn still checks its durable receipt after this long. */
export const DIRECTOR_SILENCE_RECOVERY_MS = 5_000;
export const DIRECTOR_SILENCE_MAX_MS = 30_000;

function stepOf(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0 ? value : null;
}

/** The operations a live snapshot names, or null when it carries none. */
function snapshotRows(
  operations: components["schemas"]["TurnStreamOperation"][] | undefined,
): DirectorTraceRow[] | null {
  if (!operations?.length) return null;
  const rows = operations.flatMap((operation) => {
    const step = stepOf(operation.step);
    if (step === null) return [];
    const row: DirectorTraceRow = {
      step,
      label: directorToolLabel(operation.tool_name),
      status:
        operation.status === "failed"
          ? "failed"
          : operation.status === "running"
            ? "running"
            : "done",
    };
    return [row];
  });
  if (!rows.length) return null;
  const unique = new Map(rows.map((row) => [row.step, row]));
  return [...unique.values()].sort((a, b) => a.step - b.step).slice(-TRACE_ROWS);
}

function traceAfter(kind: unknown, data: Record<string, unknown>, prior: WorkTrace): WorkTrace {
  const rows = [...prior.rows];
  const { modelSteps } = prior;
  let { toolSteps } = prior;
  const step = stepOf(data.step);
  // Only the three trace fields leave this function; the answer keeps its own state.
  const kept = () => ({ rows, toolSteps, modelSteps });
  if (step === null) return kept();
  if (kind === "thinking_step") return { rows, toolSteps, modelSteps: Math.max(modelSteps, step) };
  if (kind !== "tool_call" && kind !== "tool_result") return kept();
  toolSteps = Math.max(toolSteps, step);
  const row: DirectorTraceRow = {
    step,
    label: directorToolLabel(typeof data.tool_name === "string" ? data.tool_name : ""),
    status: kind === "tool_call" ? "running" : data.status === "failed" ? "failed" : "done",
  };
  const index = rows.findIndex((item) => item.step === step);
  if (index === -1) {
    rows.push(row);
    rows.sort((a, b) => a.step - b.step);
  } else rows[index] = row;
  return { rows: rows.slice(-TRACE_ROWS), toolSteps, modelSteps };
}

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

function usageAdvisoryFromEvent(context: unknown): UsageAdvisory | null {
  if (!context || typeof context !== "object" || !("usage_advisory" in context)) return null;
  const raw = context.usage_advisory;
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  if (
    !("code" in raw) ||
    raw.code !== "long_turn_usage" ||
    !("message" in raw) ||
    typeof raw.message !== "string"
  )
    return null;
  return {
    code: "long_turn_usage",
    message: raw.message,
    prompt_tokens:
      "prompt_tokens" in raw && typeof raw.prompt_tokens === "number" ? raw.prompt_tokens : null,
    completion_tokens:
      "completion_tokens" in raw && typeof raw.completion_tokens === "number"
        ? raw.completion_tokens
        : null,
    total_tokens:
      "total_tokens" in raw && typeof raw.total_tokens === "number" ? raw.total_tokens : null,
    model_calls: "model_calls" in raw && typeof raw.model_calls === "number" ? raw.model_calls : 0,
    token_limit:
      "token_limit" in raw && typeof raw.token_limit === "number" ? raw.token_limit : 100_000,
    model_call_limit:
      "model_call_limit" in raw && typeof raw.model_call_limit === "number"
        ? raw.model_call_limit
        : 20,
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
    if (!active || !userId || !workspaceId) {
      setUpdate(null);
      return;
    }
    const abort = new AbortController();
    let cursor = 0;
    let finished = false;
    let refreshing = false;
    let refreshAgain = false;
    const pending = new Map<number, Record<string, unknown>>();
    let silenceTimer: ReturnType<typeof setTimeout> | undefined;
    let silenceDelay = DIRECTOR_SILENCE_RECOVERY_MS;

    function clearSilence() {
      if (silenceTimer !== undefined) {
        clearTimeout(silenceTimer);
        silenceTimer = undefined;
      }
    }

    function armSilence(delay = silenceDelay) {
      clearSilence();
      if (!turnId || finished || abort.signal.aborted) return;
      silenceTimer = setTimeout(() => {
        silenceTimer = undefined;
        if (finished || abort.signal.aborted) return;
        if (refreshing) {
          armSilence();
          return;
        }
        void refresh("silence");
      }, delay);
    }

    function noteActivity() {
      silenceDelay = DIRECTOR_SILENCE_RECOVERY_MS;
      armSilence();
    }

    function apply(data: Record<string, unknown>) {
      const kind = data.kind;
      let message =
        kind === "proposal_ready"
          ? "建议已拟好，正在核对待审内容。"
          : typeof data.message === "string"
            ? data.message
            : undefined;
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
          usageAdvisory:
            (kind === "metrics" ? usageAdvisoryFromEvent(data.context) : null) ??
            prior?.usageAdvisory ??
            null,
          message: message ?? prior?.message ?? "",
          proposalIds: Array.isArray(data.proposal_ids)
            ? [...new Set(data.proposal_ids.filter((id): id is string => typeof id === "string"))]
            : (prior?.proposalIds ?? []),
          ...traceAfter(kind, data, prior ?? emptyTrace),
        };
      });
      if (kind === "tool_result") notify.current("activity");
      if (kind === "proposal_ready") notify.current("proposal");
      noteActivity();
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

    async function refresh(reason: "event" | "silence" | "visibility" = "event") {
      if (!turnId || !workspaceId || finished || abort.signal.aborted || refreshing) return;
      refreshing = true;
      const previousCursor = cursor;
      let advanced = false;
      try {
        const snapshot = await getDirectorTurnLive(projectId, turnId, workspaceId, abort.signal);
        if (abort.signal.aborted) return;
        if (snapshot.turn_id !== turnId) throw new Error("轮次快照不匹配");
        finished = terminalStatuses.has(snapshot.status);
        const sequence = snapshot.sequence ?? 0;
        advanced = sequence > previousCursor;
        // Durable terminal snapshots have no Redis cursor. They supersede all
        // uncommitted deltas, including events queued while this read was in flight.
        const terminal = finished;
        if (terminal) pending.clear();
        if (terminal || (Number.isSafeInteger(sequence) && sequence >= cursor)) {
          cursor = sequence;
          setUpdate((old) => {
            const watched = old?.scope === scope ? old : null;
            // The snapshot names the newest operations of a running turn, so a
            // reloaded or reconnected browser shows them before its next event.
            const rows = terminal ? [] : (snapshotRows(snapshot.operations) ?? watched?.rows ?? []);
            const latest = rows.at(-1);
            return {
              scope,
              text: snapshot.text ?? "",
              message:
                latest?.status === "running" ? `正在${latest.label}` : (snapshot.message ?? ""),
              proposalIds: [...new Set(snapshot.proposal_ids)],
              finished: terminal,
              modelUsage: snapshot.model_usage ?? (terminal ? null : (watched?.modelUsage ?? null)),
              usageAdvisory:
                snapshot.usage_advisory ?? (terminal ? null : (watched?.usageAdvisory ?? null)),
              rows,
              toolSteps: Math.max(watched?.toolSteps ?? 0, ...rows.map((row) => row.step)),
              modelSteps: watched?.modelSteps ?? 0,
            };
          });
        }
        if (finished) notify.current("terminal");
      } catch {
        if (!abort.signal.aborted) {
          notify.current("fallback");
          silenceDelay = Math.min(silenceDelay * 2, DIRECTOR_SILENCE_MAX_MS);
        }
      } finally {
        refreshing = false;
      }
      if (abort.signal.aborted || finished) {
        clearSilence();
        return;
      }
      drain();
      if (refreshAgain || (cursor > previousCursor && pending.size > 0)) {
        // A new event may arrive after the snapshot query but before its response.
        refreshAgain = false;
        void refresh("event");
        return;
      }
      if (advanced || reason === "visibility") {
        silenceDelay = DIRECTOR_SILENCE_RECOVERY_MS;
      } else if (reason === "silence") {
        silenceDelay = Math.min(silenceDelay * 2, DIRECTOR_SILENCE_MAX_MS);
      }
      armSilence();
    }

    const unsubscribe = subscribeWorkspaceEvents(workspaceId, (event) => {
      if (finished || abort.signal.aborted) return;
      if (event.kind === "open") {
        silenceDelay = DIRECTOR_SILENCE_RECOVERY_MS;
        if (refreshing) refreshAgain = true;
        else if (turnId) void refresh("event");
        else notify.current("fallback");
        return;
      }
      if (event.kind === "fallback") {
        notify.current("fallback");
        if (turnId) void refresh("event");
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
        silenceDelay = DIRECTOR_SILENCE_RECOVERY_MS;
        if (refreshing) refreshAgain = true;
        else void refresh("event");
        return;
      }
      if (
        typeof data.sequence !== "number" ||
        !Number.isSafeInteger(data.sequence) ||
        data.sequence <= cursor ||
        pending.has(data.sequence)
      )
        return;
      pending.set(data.sequence, data);
      noteActivity();
      if (refreshing) return;
      drain();
      if (pending.size > 0) void refresh("event");
    });

    function onVisibilityChange() {
      if (document.visibilityState !== "visible" || finished || abort.signal.aborted) return;
      if (refreshing) refreshAgain = true;
      else if (turnId) void refresh("visibility");
    }
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => {
      abort.abort();
      clearSilence();
      document.removeEventListener("visibilitychange", onVisibilityChange);
      unsubscribe();
    };
  }, [active, projectId, scope, turnId, userId, workspaceId]);

  return active && update?.scope === scope ? update : null;
}
