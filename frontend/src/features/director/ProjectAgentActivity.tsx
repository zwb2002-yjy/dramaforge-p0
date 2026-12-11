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
        {rows.map((row, index) => (
          <li key={typeof row.call_id === "string" ? row.call_id : index}>
            {typeof row.name === "string" ? directorToolLabel(row.name) : "待核对操作"}
            {" · "}
            {row.status === "completed" && row.ok === false
              ? "操作未完成"
              : typeof row.status === "string"
                ? (states[row.status] ?? "待核对状态")
                : "待核对状态"}
          </li>
        ))}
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
