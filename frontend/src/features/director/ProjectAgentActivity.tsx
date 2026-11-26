import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Button, Disclosure } from "../../components/ui";
import { listDirectorAgentActivity } from "./api";

const names: Record<string, string> = {
  project_get: "读取项目",
  project_intent_get: "理解创作要求",
  goal_state_get: "读取制作目标",
  director_ledger_get: "核对已作决定",
  director_history_read: "回读之前的对话",
  scenes_list: "查看场景",
  scene_get: "读取场景",
  shots_list: "查看镜头",
  shot_get: "读取镜头",
  assets_list: "查看项目素材",
  asset_get: "读取素材",
  film_materials_list: "核对可用素材",
  creative_skill_list: "发现可用工作方法",
  creative_skill_prepare: "准备创作方法",
  creative_skill_run: "组合工作方法",
  shot_prompt_propose: "提出镜头修改",
  project_delivery_plan_propose: "制定制作方案",
};
const states: Record<string, string> = {
  requested: "已请求",
  running: "进行中",
  completed: "已完成",
  failed: "失败",
  rejected: "未受理",
  cancelled: "已取消",
  unknown_submission: "结果待核对",
};

export function ProjectAgentActivity({
  projectId,
  turnId,
  active,
}: {
  projectId: string;
  turnId: string;
  active: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [offset, setOffset] = useState(0);
  const activity = useQuery({
    queryKey: ["project-director-activity", projectId, turnId, offset],
    queryFn: ({ signal }) => listDirectorAgentActivity(projectId, turnId, offset, signal),
    enabled: open && Boolean(turnId),
    retry: false,
    refetchInterval: open && active ? 3000 : false,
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
            {typeof row.name === "string" ? (names[row.name] ?? "项目操作") : "待核对操作"}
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
