import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Button, Disclosure } from "../../components/ui";
import { listDirectorAgentActivity } from "./api";

import { directorToolLabel } from "./agentPanelLabels";

const states: Record<string, string> = {
  requested: "已请求",
  running: "进行中",
  completed: "已完成",
  failed: "失败",
  rejected: "未受理",
  cancelled: "已取消",
  unknown_submission: "结果待核对",
};

function latencyLabel(value: unknown): string | null {
  return typeof value === "number" && Number.isFinite(value) && value >= 0
    ? `${Math.round(value)} ms`
    : null;
}

function failureCode(
  row: Record<string, unknown>,
): { code: string; message: string | null } | null {
  if (row.ok !== false) return null;
  const error = row.error;
  if (error === null || typeof error !== "object" || Array.isArray(error)) return null;
  const code = "code" in error && typeof error.code === "string" && error.code ? error.code : null;
  if (!code) return null;
  return {
    code,
    message: "message" in error && typeof error.message === "string" ? error.message : null,
  };
}

function versionCount(value: unknown): number | null {
  if (value === null || typeof value !== "object" || Array.isArray(value)) return null;
  const count = Object.keys(value).length;
  return count > 0 ? count : null;
}

function shortResultHash(value: unknown): string | null {
  return typeof value === "string" && value.length >= 8 ? value.slice(0, 8) : null;
}

export function ProjectAgentActivity({ projectId, turnId }: { projectId: string; turnId: string }) {
  const [open, setOpen] = useState(false);
  const [offset, setOffset] = useState(0);
  const activity = useQuery({
    queryKey: ["project-director-activity", projectId, turnId, offset],
    queryFn: ({ signal }) => listDirectorAgentActivity(projectId, turnId, offset, signal),
    enabled: open && Boolean(turnId),
    retry: false,
  });
  const received = activity.data && activity.data.turn_id === turnId ? activity.data.tools : null;
  const rows = Array.isArray(received)
    ? received.filter(
        (row): row is Record<string, unknown> =>
          row !== null && typeof row === "object" && !Array.isArray(row),
      )
    : [];
  const nextOffset = activity.data?.next_offset;
  return (
    <Disclosure title="本轮工作记录" open={open} onOpenChange={setOpen} lazy>
      {activity.isPending && <p role="status">正在读取实际操作记录…</p>}
      {activity.isError && (
        <p role="alert">
          操作记录读取失败。<Button onClick={() => void activity.refetch()}>重新读取</Button>
        </p>
      )}
      <ol>
        {rows.map((row, index) => {
          const latency = latencyLabel(row.latency_ms);
          const failure = failureCode(row);
          const versions = versionCount(row.observed_versions);
          const hash = shortResultHash(row.result_hash);
          return (
            <li key={typeof row.call_id === "string" ? row.call_id : index}>
              {typeof row.name === "string" ? directorToolLabel(row.name) : "待核对操作"}
              {" · "}
              {row.status === "completed" && row.ok === false
                ? "操作未完成"
                : typeof row.status === "string"
                  ? (states[row.status] ?? "待核对状态")
                  : "待核对状态"}
              {latency && <> · {latency}</>}
              {failure && (
                <>
                  {" · "}
                  <span title={failure.message ?? undefined}>{failure.code}</span>
                </>
              )}
              {versions !== null && <> · {versions} 个对象版本</>}
              {hash && <> · 回执 {hash}</>}
            </li>
          );
        })}
      </ol>
      {offset > 0 && (
        <Button onClick={() => setOffset(Math.max(0, offset - 20))}>上一页记录</Button>
      )}
      {typeof nextOffset === "number" && Number.isInteger(nextOffset) && nextOffset > offset && (
        <Button onClick={() => setOffset(nextOffset)}>下一页记录</Button>
      )}
    </Disclosure>
  );
}
