import { useEffect, useState } from "react";

import type { DirectorTraceRow } from "./useDirectorTurnStream";

const PENDING_LABEL = { running: "进行中", failed: "未完成" } as const;

function elapsedLabel(startedAt: number, now: number) {
  const seconds = Math.max(0, Math.floor((now - startedAt) / 1000));
  if (seconds < 60) return `${seconds} 秒`;
  return `${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒`;
}

/**
 * What the Director has done so far in the running turn.
 *
 * Counts come from the stream and the turn receipt, so they also cover steps a
 * reconnected browser did not watch. The timer is kept out of the live region:
 * it changes every second and would otherwise be announced each time.
 */
export function DirectorWorkTrace({
  rows,
  toolSteps,
  modelSteps,
  startedAt,
  running,
}: {
  rows: DirectorTraceRow[];
  toolSteps: number;
  modelSteps: number;
  startedAt: number | null;
  running: boolean;
}) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!running || startedAt === null) return;
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [running, startedAt]);
  if (!toolSteps && !modelSteps) return null;
  const earlier = Math.max(0, toolSteps - rows.length);
  return (
    <div className="studio-chat-trace" data-testid="director-work-trace">
      <small role="status">
        已思考 {modelSteps} 次{toolSteps > 0 && `，已操作 ${toolSteps} 次`}
      </small>
      {rows.length > 0 && (
        <ol aria-label="最近的操作">
          {rows.map((row) => (
            <li key={row.step} data-status={row.status}>
              {row.label}
              {row.status !== "done" && ` · ${PENDING_LABEL[row.status]}`}
            </li>
          ))}
        </ol>
      )}
      {earlier > 0 && <small>此前还有 {earlier} 次操作</small>}
      {startedAt !== null && (
        <span data-testid="director-work-elapsed">已用时 {elapsedLabel(startedAt, now)}</span>
      )}
    </div>
  );
}
