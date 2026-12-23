import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { Button, Disclosure } from "../../components/ui";
import { queryKeys } from "../../lib/queryKeys";
import { applyDirectorAgentProposal, getDirectorAgentProposal } from "./api";

function record(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function showLocation(row: Record<string, unknown>) {
  return `第 ${String(row.episode_number)} 集 · 第 ${String(row.scene_number)} 场 · 第 ${String(row.shot_number)} 镜`;
}

export function StoryCastProposalCard({
  projectId,
  threadId,
  proposalId,
  onContinue,
}: {
  projectId: string;
  threadId: string;
  proposalId: string;
  onContinue: () => void;
}) {
  const client = useQueryClient();
  const key = ["direction-thread", projectId, threadId, "shot-proposal", "proposal", proposalId];
  const read = useQuery({
    queryKey: key,
    retry: false,
    queryFn: ({ signal }) => getDirectorAgentProposal(projectId, proposalId, signal),
  });
  const proposal = read.data;
  const document = proposal?.items.find(
    (item) => item.command === "story.set_script_document" && item.payload.approved_story_cast,
  );
  const setup = record(record(document?.payload.approved_story_cast)?.cast);
  const roles = Array.isArray(setup?.roles) ? setup.roles.map(record) : [];
  const lines = Array.isArray(setup?.lines) ? setup.lines.map(record) : [];
  const owned =
    proposal?.project_id === projectId &&
    proposal.thread_id === threadId &&
    proposal.scope_type === "project" &&
    proposal.scope_entity_id === projectId;
  const valid =
    owned &&
    Array.isArray(roles) &&
    roles.length > 0 &&
    roles.every((role) => typeof role?.key === "string" && typeof role?.name === "string") &&
    lines.length > 0 &&
    lines.every(
      (line) => typeof line?.dialogue === "string" && typeof line?.role_key === "string",
    ) &&
    typeof document?.payload.raw_text === "string";
  const pending =
    valid &&
    proposal?.status === "pending" &&
    proposal.items.every((item) => item.status === "pending");
  const apply = useMutation({
    retry: false,
    mutationFn: (decision: "accepted" | "rejected") => {
      if (!pending || !proposal) throw new Error("人物和故事尚未重新核对。");
      return applyDirectorAgentProposal(projectId, proposalId, {
        decisions: proposal.items.map((item) => ({ item_id: item.id, decision })),
        continue_after_apply: false,
      });
    },
    onSuccess: async () => {
      await client.invalidateQueries({ queryKey: key });
      await Promise.all([
        client.invalidateQueries({ queryKey: queryKeys.asset.root(projectId) }),
        client.invalidateQueries({ queryKey: queryKeys.script.workspace(projectId) }),
      ]);
    },
  });
  if (!document || !proposal || !owned) return null;
  if (!valid) return <p role="alert">未能核对整份人物与故事方案，暂不能确认。</p>;
  const actual = record(document.payload.story_cast_receipt);
  const verifiedRoles = record(actual?.roles);
  const confirmed = proposal.status === "applied" && verifiedRoles !== null;
  const names = new Map(roles.map((role) => [role?.key, role?.name]));
  return (
    <section className="director-action-card" aria-label="人物和故事方案">
      <h3>先确认人物和故事</h3>
      <p>这一步只保存角色、故事和对白分配，不生成图片或配音。旁白不绑定角色。</p>
      <ul>
        {roles.map((role) => {
          const applied = record(verifiedRoles?.[String(role?.key)]);
          return (
            <li key={String(role?.key)}>
              <strong>{String(role?.name)}</strong>
              {applied
                ? ` · 已保存角色版本 ${String(applied.version_number)}`
                : role?.kind === "adopted"
                  ? ` · 采用角色版本 ${String(role.version_number)}`
                  : " · 新建角色卡（不含图片）"}
              {typeof role?.description === "string" && <p>{role.description}</p>}
            </li>
          );
        })}
      </ul>
      <Disclosure title="逐句对白分配" compact>
        <ul>
          {lines.map((line) =>
            line ? (
              <li key={showLocation(line)}>
                {showLocation(line)} · {String(names.get(line.role_key))}
                {line.screen_role === "offscreen" ? "（画外）" : "（画内）"}：
                {String(line.dialogue)}
              </li>
            ) : null,
          )}
        </ul>
      </Disclosure>
      <Disclosure title="查看完整故事（含旁白）" compact lazy>
        <p className="pre-wrap">{String(document.payload.raw_text)}</p>
      </Disclosure>
      {pending && (
        <div className="df-section-actions">
          <Button tone="accent" disabled={apply.isPending} onClick={() => apply.mutate("accepted")}>
            确认人物和故事
          </Button>
          <Button disabled={apply.isPending} onClick={() => apply.mutate("rejected")}>
            不采用这份方案
          </Button>
        </div>
      )}
      {apply.error && <p role="alert">{String(apply.error.message)}</p>}
      {proposal.status === "applied" &&
        (confirmed ? (
          <>
            <p role="status">已确认人物、故事和对白分配，尚未生成任何制作素材。</p>
            <Button onClick={onContinue}>准备继续制定制作方案</Button>
          </>
        ) : (
          <p role="status">这份方案已处理，暂未能核对保存回执。</p>
        ))}
      {proposal.status === "decided" && <p role="status">未采用这份人物和故事。</p>}
    </section>
  );
}
