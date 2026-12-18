import { useEffect, useState } from "react";

import { Disclosure } from "../../components/ui";
import type { components } from "../../shared/api/generated";
import type { DirectorTraceRow } from "./useDirectorTurnStream";

const PENDING_LABEL = { running: "进行中", failed: "未完成" } as const;
type UsageAdvisory = components["schemas"]["UsageAdvisory"];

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
  answerLength,
  usageAdvisory,
}: {
  rows: DirectorTraceRow[];
  toolSteps: number;
  modelSteps: number;
  startedAt: number | null;
  running: boolean;
  answerLength: number;
  usageAdvisory?: UsageAdvisory | null;
}) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!running || startedAt === null) return;
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [running, startedAt]);
  const [waiting, setWaiting] = useState(false);
  const progress = rows.map((row) => row.step + row.status).join(",");
  useEffect(() => {
    setWaiting(false);
    if (!running) return;
    const reminder = setTimeout(() => setWaiting(true), 60_000);
    return () => clearTimeout(reminder);
  }, [running, modelSteps, toolSteps, progress, answerLength]);
  if (!toolSteps && !modelSteps && startedAt === null) return null;
  const earlier = Math.max(0, toolSteps - rows.length);
  return (
    <div className="studio-chat-trace" data-testid="director-work-trace">
      {(modelSteps > 0 || toolSteps > 0) && (
        <small role="status">
          {modelSteps > 0 && `已思考 ${modelSteps} 次`}
          {modelSteps > 0 && toolSteps > 0 && "，"}
          {toolSteps > 0 && `已操作 ${toolSteps} 次`}
        </small>
      )}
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
      {waiting && (
        <small role="status">
          一分钟内没有新进度。可展开“本轮工作记录”核对已完成的操作，重新打开项目后可继续查看本轮，请勿重复发送。
        </small>
      )}
      {usageAdvisory && <small role="status">{usageAdvisory.message}</small>}
      {startedAt !== null && (
        <span data-testid="director-work-elapsed">已用时 {elapsedLabel(startedAt, now)}</span>
      )}
    </div>
  );
}

export function DirectorTurnUsage({
  turnSummary,
  modelUsage,
  contextUtilization,
  usageAdvisory,
}: {
  turnSummary: components["schemas"]["AgentTurnResult"];
  modelUsage: components["schemas"]["AgentTurnResult"]["model_usage"];
  contextUtilization: number | null;
  usageAdvisory?: UsageAdvisory | null;
}) {
  return (
    <Disclosure title="本轮上下文与用量">
      <p>
        模型调用 {turnSummary.model_calls} 次，工具调用 {turnSummary.tool_calls} 次。
      </p>
      {usageAdvisory && <p role="status">{usageAdvisory.message}</p>}
      {turnSummary.queue_wait_seconds != null && (
        <p>排队 {Math.round(turnSummary.queue_wait_seconds)} 秒。</p>
      )}
      {modelUsage && (modelUsage.prompt_tokens != null || modelUsage.completion_tokens != null) ? (
        <p>
          服务商实报用量 · 输入 {modelUsage.prompt_tokens ?? "未知"} token，输出{" "}
          {modelUsage.completion_tokens ?? "未知"} token。
        </p>
      ) : (
        <p>服务商实报用量未知。</p>
      )}
      {modelUsage?.reported_cost != null && (
        <p>
          服务商报告费用 {modelUsage.reported_cost} {modelUsage.currency}。
        </p>
      )}
      {turnSummary.context_usage && (
        <>
          {turnSummary.context_usage.retained_history_groups != null && (
            <p>
              已使用 {turnSummary.context_usage.retained_history_groups} 轮完整历史。
              {turnSummary.context_usage.window_omitted_groups} 轮较早记录可按需回读。
            </p>
          )}
          {contextUtilization !== null ? (
            <p data-testid="director-context-use">
              最近一次实报的上下文窗口已用 {contextUtilization}%。
            </p>
          ) : (
            <p>上下文窗口占用未知。</p>
          )}
          {turnSummary.context_usage.calibration_samples != null && (
            <p>
              本轮按同一模型最近 {turnSummary.context_usage.calibration_samples}{" "}
              次文本调用校准输入估算。
            </p>
          )}
        </>
      )}
    </Disclosure>
  );
}
