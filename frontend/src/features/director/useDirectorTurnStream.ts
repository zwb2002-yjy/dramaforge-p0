import { useEffect, useRef, useState } from "react";
import { directorToolLabel } from "./agentPanelLabels";
import { openDirectorTurnStream } from "./api";

type ReadReason = "fallback" | "proposal" | "activity" | "terminal";
type TranscriptUpdate = {
  scope: string;
  text: string;
  message: string;
  proposalIds: string[];
  finished: boolean;
};

const eventNames = [
  "turn_snapshot",
  "thinking_step",
  "tool_call",
  "tool_result",
  "token_delta",
  "proposal_ready",
  "turn_done",
  "turn_error",
] as const;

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
    if (!active || !turnId) return;
    let closed = false;
    let fallback: ReturnType<typeof setInterval> | undefined;
    let cursor: bigint | null = null;
    let source: EventSource | null = null;
    function startFallback() {
      if (fallback === undefined && !closed)
        fallback = setInterval(() => notify.current("fallback"), 3000);
    }
    function stopFallback() {
      clearInterval(fallback);
      fallback = undefined;
    }
    function close() {
      closed = true;
      source?.close();
      stopFallback();
    }

    // A slow connection or a browser without EventSource still reads durable receipts.
    startFallback();
    if (!userId || !workspaceId) return close;
    try {
      source = openDirectorTurnStream(projectId, turnId, workspaceId);
    } catch {
      return close;
    }
    if (!source) return close;
    source.onopen = stopFallback;
    source.onerror = startFallback;
    for (const name of eventNames) {
      source.addEventListener(name, (event: MessageEvent<string>) => {
        if (closed) return;
        let body: Record<string, unknown>;
        try {
          body = JSON.parse(event.data);
        } catch {
          return;
        }
        if (!body || body.turn_id !== turnId) return;
        const sequence = /^\d+$/.test(event.lastEventId) ? BigInt(event.lastEventId) : null;
        if (name === "turn_snapshot") {
          cursor = sequence;
        } else if (sequence !== null) {
          if (cursor !== null && sequence <= cursor) return;
          cursor = sequence;
        }
        const finished =
          name === "turn_done" ||
          name === "turn_error" ||
          (name === "turn_snapshot" &&
            ["completed", "cancelled", "failed", "stale", "awaiting_user", "rejected"].includes(
              String(body.status),
            ));
        const replace = name === "turn_snapshot" || finished;
        let message = typeof body.message === "string" ? body.message : undefined;
        if (!message && (name === "tool_call" || name === "tool_result")) {
          const label = directorToolLabel(typeof body.tool_name === "string" ? body.tool_name : "");
          message =
            name === "tool_call"
              ? `正在${label}`
              : `${label}，${body.status === "failed" ? "未完成" : "已返回结果"}`;
        }
        setUpdate((old) => {
          const prior = old?.scope === scope ? old : null;
          const text = replace
            ? typeof body.text === "string"
              ? body.text
              : ""
            : (prior?.text ?? "") +
              (name === "token_delta" && typeof body.text === "string" ? body.text : "");
          return {
            scope,
            text,
            finished,
            message: message ?? prior?.message ?? "",
            proposalIds: Array.isArray(body.proposal_ids)
              ? body.proposal_ids.filter((id): id is string => typeof id === "string")
              : (prior?.proposalIds ?? []),
          };
        });
        if (finished) {
          close();
          notify.current("terminal");
        } else if (name === "proposal_ready") {
          notify.current("proposal");
        } else if (name === "tool_result") {
          notify.current("activity");
        }
      });
    }
    return close;
  }, [active, projectId, scope, turnId, userId, workspaceId]);

  return update?.scope === scope ? update : null;
}
