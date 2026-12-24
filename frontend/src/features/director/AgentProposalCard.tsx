import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { Button, MetadataList, RecordItem, RecordList, SectionHeader } from "../../components/ui";
import { CitationLinks } from "../knowledge/SourceExcerptDrawer";
import type { ShotLite } from "../shots/api";
import { ShotSpeakerProposalDetail } from "./ShotSpeakerProposalDetail";
import { savedSpeakerChange } from "./savedDialogueSpeaker";
import { agentErrorMessage, agentProposalResultLabel } from "./agentPanelLabels";
import {
  type AgentProposalRead,
  applyDirectorAgentProposal,
  getDirectorAgentProposal,
} from "./api";

const record = (value: unknown): Record<string, unknown> | null =>
  value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;

type ProposalItem = AgentProposalRead["items"][number];

/** Every command the backend proposal whitelist accepts, labelled for the card title. */
const COMMAND_LABELS = new Map<string, string>([
  ["story.set_script_document", "设定当前剧本"],
  ["story.upsert_episode", "新建或更新分集"],
  ["story.upsert_scene", "新建或更新场景"],
  ["story.upsert_shot", "新建或更新镜头"],
  ["story.delete_shot", "删除镜头"],
  ["story.delete_scene", "删除场景"],
  ["story.delete_episode", "删除分集"],
  ["shot.update_director_state", "更新镜头导演状态"],
  ["shot.update_image_prompt", "更新画面提示词"],
  ["shot.update_video_prompt", "更新视频提示词"],
  ["shot_reference.add", "添加镜头参考"],
  ["shot_reference.remove", "移除镜头参考"],
  ["asset_version.promote", "提升素材版本"],
  ["scene.update_design", "更新场景设计"],
  ["edit_session.apply_timeline_plan", "应用剪辑时间线方案"],
  ["editing.repair_proposal", "采纳剪辑修复建议"],
  ["director.master_run_plan_apply", "应用导演主运行方案"],
]);
/** Prompt commands keep their before/after rendering instead of the generic summary. */
const PROMPT_FIELDS = new Map<string, "image_prompt" | "video_prompt">([
  ["shot.update_image_prompt", "image_prompt"],
  ["shot.update_video_prompt", "video_prompt"],
]);
/** Commands that mutate this shot, so the local dirty and shot-version guard applies. */
const SHOT_TARGETED_COMMANDS = new Set([
  "shot.update_director_state",
  "shot.update_image_prompt",
  "shot.update_video_prompt",
  "shot_reference.add",
  "shot_reference.remove",
  "story.upsert_shot",
  "story.delete_shot",
]);
const PAYLOAD_FIELD_LABELS = new Map<string, string>([
  ["episode_number", "分集序号"],
  ["scene_number", "场景序号"],
  ["shot_number", "镜头序号"],
  ["title", "标题"],
  ["synopsis", "梗概"],
  ["location_name", "地点"],
  ["time_of_day", "时段"],
  ["shot_type", "景别"],
  ["camera_move", "运镜"],
  ["duration_seconds", "时长（秒）"],
  ["dialogue", "台词"],
  ["visual_description", "画面描述"],
  ["purpose", "用途"],
  ["resolution_mode", "解析方式"],
  ["sort_order", "排序"],
  ["format", "格式"],
  ["filename", "文件名"],
  ["action", "动作"],
  ["asset_id", "素材"],
  ["asset_version_id", "素材版本"],
  ["binding_id", "参考绑定"],
  ["shot_id", "镜头"],
  ["scene_id", "场景"],
  ["episode_id", "分集"],
]);
/** Blobs and internal bookkeeping never enter the preview, even when they are scalars. */
const SKIPPED_PAYLOAD_KEYS = new Set([
  "raw_text",
  "content_hash",
  "image_prompt",
  "video_prompt",
  "idempotency_key",
  "key",
]);
const PREVIEW_FIELD_LIMIT = 6;
const PREVIEW_VALUE_LIMIT = 60;
const PREVIEW_TEXT_LIMIT = 300;
const UUID = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

function boundedText(value: string, limit = PREVIEW_TEXT_LIMIT): string {
  const text = value.trim();
  return text.length > limit ? `${text.slice(0, limit)}…` : text;
}

function previewValue(value: unknown): string | null {
  if (typeof value === "number") return Number.isFinite(value) ? String(value) : null;
  if (typeof value === "boolean") return value ? "是" : "否";
  // Nested objects, arrays and other structures are never dumped into the card.
  if (typeof value !== "string") return null;
  const text = value.trim();
  if (!text) return null;
  if (UUID.test(text)) return `${text.slice(0, 8)}…`;
  return text.length > PREVIEW_VALUE_LIMIT ? `${text.slice(0, PREVIEW_VALUE_LIMIT)}…` : text;
}

/** A handful of scalar payload fields, so any command stays previewable and bounded. */
function payloadPreview(payload: Record<string, unknown>): { label: string; value: string }[] {
  const rows: { label: string; value: string }[] = [];
  for (const [key, raw] of Object.entries(payload)) {
    if (rows.length >= PREVIEW_FIELD_LIMIT) break;
    if (key.startsWith("_") || SKIPPED_PAYLOAD_KEYS.has(key)) continue;
    const value = previewValue(raw);
    if (value) rows.push({ label: PAYLOAD_FIELD_LABELS.get(key) ?? key, value });
  }
  return rows;
}

function impactPreview(item: ProposalItem): string {
  const parts = [
    item.impact.trim(),
    item.benefit.trim() && `收益：${item.benefit.trim()}`,
    item.cost.trim() && `代价：${item.cost.trim()}`,
    item.risk.trim() && `风险：${item.risk.trim()}`,
  ].filter((part) => part !== "");
  return parts.length ? boundedText(parts.join("；")) : "";
}

/** The backend revalidates target versions; its per-item reason is what the user needs. */
function failureNotice(failed: Record<string, unknown>[] | undefined): string | null {
  const reasons = (failed ?? [])
    .map((entry) => (typeof entry.error === "string" ? boundedText(entry.error, 120) : ""))
    .filter((text) => text !== "");
  return reasons.length ? `部分建议未能处理：${reasons.join("；")}` : null;
}

export function AgentProposalCard({
  proposalId,
  projectId,
  shot,
  dirty,
  threadId,
  queryPrefix,
  enabled,
  onApplied,
  onReadRefresh,
  onRegenerate,
  hideOtherScopes = false,
  promptOnly = false,
}: {
  proposalId: string;
  projectId: string;
  shot?: ShotLite;
  dirty: boolean;
  threadId: string | null;
  queryPrefix: unknown[];
  enabled: boolean;
  onApplied: () => void;
  onReadRefresh: () => Promise<void>;
  onRegenerate?: () => void;
  hideOtherScopes?: boolean;
  promptOnly?: boolean;
}) {
  const client = useQueryClient();
  const [error, setError] = useState<string | null>(null);
  const [choices, setChoices] = useState<Record<string, "accepted" | "rejected">>({});
  const key = [...queryPrefix, "proposal", proposalId];
  const proposal = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => getDirectorAgentProposal(projectId, proposalId, signal),
    enabled,
    retry: false,
  });
  const value = proposal.data;
  const itemShotId = (item: ProposalItem) =>
    typeof item.payload.shot_id === "string" ? item.payload.shot_id : null;
  const basis = (item: ProposalItem) => record(item.payload.prompt_basis);
  const promptProposal =
    Boolean(value?.items.length) &&
    value?.items.every((item) => {
      const observed = basis(item);
      return (
        PROMPT_FIELDS.has(item.command) &&
        typeof itemShotId(item) === "string" &&
        typeof item.expected_target_version === "number" &&
        typeof observed?.before === "string" &&
        typeof observed?.shot_number === "number" &&
        (value.scope_type === "shot"
          ? itemShotId(item) === value.scope_entity_id
          : value.scope_type === "scene"
            ? observed.scene_id === value.scope_entity_id
            : value.scope_type === "project" && value.scope_entity_id === projectId)
      );
    }) === true;
  const sameThread =
    value?.project_id === projectId && value.thread_id === threadId && threadId !== null;
  const owned =
    sameThread &&
    (promptProposal ||
      (!promptOnly && shot && value.scope_type === "shot" && value.scope_entity_id === shot.id));
  const items = owned ? value.items : [];
  const pending = items.filter((item) => item.status === "pending");
  const keptShots = value?.kept_shots ?? [];
  const batch = promptProposal && items.length + keptShots.length > 1;
  // Prompt items carry exact shot IDs; legacy shot-scoped operations use the proposal target.
  const targetsCurrentShot = (item: ProposalItem) => {
    const id = itemShotId(item);
    if (!shot) return false;
    if (id) return id === shot.id;
    return (
      SHOT_TARGETED_COMMANDS.has(item.command) &&
      value?.scope_type === "shot" &&
      value.scope_entity_id === shot.id
    );
  };
  const isSupported = (item: ProposalItem) => {
    const promptField = PROMPT_FIELDS.get(item.command);
    if (!COMMAND_LABELS.has(item.command)) return false;
    if ("dialogue_speaker_change" in item.payload)
      return (
        itemShotId(item) === shot?.id &&
        typeof item.expected_target_version === "number" &&
        savedSpeakerChange(item.command, item.payload) !== null
      );
    if (!promptField) return true;
    return (
      (promptProposal || itemShotId(item) === shot?.id) &&
      typeof item.payload[promptField] === "string"
    );
  };
  const staleForItem = (item: ProposalItem) => {
    return (
      shot &&
      targetsCurrentShot(item) &&
      typeof item.expected_target_version === "number" &&
      item.expected_target_version !== shot.version
    );
  };
  const acceptBlocked = (item: ProposalItem) =>
    !isSupported(item) || (targetsCurrentShot(item) && dirty) || staleForItem(item);
  const stale = pending.some(staleForItem);
  const staleForCurrentShot = pending.some(
    (item) => targetsCurrentShot(item) && staleForItem(item),
  );
  const staleSpeaker = pending.some(
    (item) =>
      targetsCurrentShot(item) && staleForItem(item) && "dialogue_speaker_change" in item.payload,
  );
  const unverified = pending.some(
    (item) => typeof item.expected_target_version === "number" && !targetsCurrentShot(item),
  );
  type Decision = { item_id: string; decision: "accepted" | "rejected" };
  const selected = pending.flatMap((item): Decision[] => {
    const decision = choices[item.id];
    return decision ? [{ item_id: item.id, decision }] : [];
  });
  const validDecision = ({ item_id, decision }: Decision) => {
    const item = pending.find((candidate) => candidate.id === item_id);
    return item && (decision !== "accepted" || !acceptBlocked(item));
  };
  function choose(item: ProposalItem, decision: Decision["decision"]) {
    if (batch) {
      setChoices((current) => {
        const next = { ...current };
        if (next[item.id] === decision) delete next[item.id];
        else next[item.id] = decision;
        return next;
      });
    } else {
      decide.mutate([{ item_id: item.id, decision }]);
    }
  }
  const decide = useMutation({
    retry: false,
    mutationFn: async (decisions: Decision[]) => {
      if (!owned || !decisions.length || !decisions.every(validDecision))
        throw new Error("请先保存修改或按最新镜头版本重新核对提案。");
      return applyDirectorAgentProposal(projectId, proposalId, {
        decisions,
        continue_after_apply: false,
      });
    },
    onSuccess: async (result, decisions) => {
      if (
        decisions.some(
          (entry) =>
            result.accepted?.includes(entry.item_id) &&
            pending.some((item) => item.id === entry.item_id && targetsCurrentShot(item)),
        ) ||
        (!promptProposal && (result.accepted?.length ?? 0) > 0)
      )
        onApplied();
      if ((result.accepted?.length ?? 0) > 0 || result.failed?.length) void onReadRefresh();
      setChoices({});
      setError(failureNotice(result.failed));
      await client.invalidateQueries({ queryKey: key });
    },
    onError: (failure) => {
      setError(`${agentErrorMessage(failure)} 未覆盖你的输入，请重新核对目标镜头版本。`);
      void client.invalidateQueries({ queryKey: key });
      void onReadRefresh();
    },
  });
  if (proposal.isError) return <p role="alert">提案读取失败，不能据此判断已采纳。{error}</p>;
  if (!value) return <p role="status">正在读取待采纳建议…</p>;
  if (!owned)
    return hideOtherScopes ? null : (
      <p role="alert">提案不属于当前项目对话或目标范围，已阻止操作。</p>
    );
  if (!pending.length && !batch)
    return (
      <section data-testid="director-agent-proposal-result" aria-label="建议处理结果">
        <RecordList>
          <RecordItem
            title={agentProposalResultLabel(
              value.status,
              value.items.map((item) => item.status),
            )}
          >
            {error && <p role="alert">{error}</p>}
          </RecordItem>
        </RecordList>
      </section>
    );
  return (
    <section
      className="director-action-card"
      data-testid="director-agent-proposal"
      aria-label="待采纳建议"
    >
      <SectionHeader title={pending.length ? "待采纳建议" : "改稿处理结果"} />
      <p>
        {batch
          ? `已核对 ${items.length + keptShots.length} 个镜头 · ${items.length} 项修改 · ${keptShots.length} 项建议保留 · 新增媒体生成 0 次。`
          : `${shot ? `第 ${shot.shot_number} 镜 · ` : ""}请逐项核对。待选建议尚未采纳，也没有据此生成或导出。`}
      </p>
      <CitationLinks citations={value.citations} projectId={projectId} />
      <RecordList>
        {(batch ? items : pending).map((item) => {
          const change = savedSpeakerChange(item.command, item.payload);
          const promptField = PROMPT_FIELDS.get(item.command);
          const before = basis(item)?.before;
          const number = basis(item)?.shot_number;
          const command = change
            ? "安排对白说话人"
            : (COMMAND_LABELS.get(item.command) ?? item.command);
          const label = typeof number === "number" ? `第 ${number} 镜 · ${command}` : command;
          const preview = promptField || change ? [] : payloadPreview(item.payload);
          const impact = impactPreview(item);
          const status =
            item.status === "accepted"
              ? "已采纳"
              : item.status === "rejected"
                ? "已拒绝"
                : item.status === "stale" || staleForItem(item)
                  ? "版本已变化，手改未覆盖"
                  : batch
                    ? "待决定"
                    : null;
          return (
            <RecordItem
              key={item.id}
              title={label}
              data-testid="director-agent-proposal-item"
              status={
                status ? (
                  <span>{status}</span>
                ) : (
                  !isSupported(item) && <span>当前界面不支持此建议</span>
                )
              }
            >
              <p data-testid="director-agent-rationale">{boundedText(item.rationale)}</p>
              {impact && <p data-testid="director-agent-impact">{impact}</p>}
              {change ? (
                <ShotSpeakerProposalDetail change={change} />
              ) : promptField ? (
                <>
                  <p>修改前 · 版本 {item.expected_target_version ?? "未知"}</p>
                  <p data-testid="director-agent-before" style={{ overflowWrap: "anywhere" }}>
                    {(typeof before === "string" ? before : shot?.[promptField]) || "（空）"}
                  </p>
                  {item.status !== "accepted" && shot && staleForItem(item) && (
                    <p>
                      最新内容 · 版本 {shot.version}：{shot[promptField] || "（空）"}
                    </p>
                  )}
                  <p>建议内容</p>
                  <p data-testid="director-agent-after" style={{ overflowWrap: "anywhere" }}>
                    {typeof item.payload[promptField] === "string"
                      ? item.payload[promptField]
                      : "建议内容待核对"}
                  </p>
                </>
              ) : (
                preview.length > 0 && (
                  <div data-testid="director-agent-payload">
                    <p>建议参数</p>
                    <MetadataList items={preview} />
                  </div>
                )
              )}
              {item.status === "pending" && (
                <div className="df-section-actions">
                  <Button
                    tone="accent"
                    data-testid="director-agent-apply"
                    aria-pressed={batch ? choices[item.id] === "accepted" : undefined}
                    disabled={acceptBlocked(item) || decide.isPending || !enabled}
                    onClick={() => choose(item, "accepted")}
                  >
                    {batch && typeof number === "number"
                      ? `采纳第 ${number} 镜`
                      : pending.length > 1
                        ? `采纳${label}`
                        : "采纳建议"}
                  </Button>
                  <Button
                    data-testid="director-agent-reject"
                    aria-pressed={batch ? choices[item.id] === "rejected" : undefined}
                    disabled={decide.isPending || !enabled}
                    onClick={() => choose(item, "rejected")}
                  >
                    {batch && typeof number === "number"
                      ? `拒绝第 ${number} 镜`
                      : pending.length > 1
                        ? `拒绝${label}`
                        : "拒绝建议"}
                  </Button>
                  {batch && choices[item.id] && (
                    <Button
                      disabled={decide.isPending || !enabled}
                      onClick={() => choose(item, choices[item.id])}
                    >
                      暂缓
                    </Button>
                  )}
                </div>
              )}
            </RecordItem>
          );
        })}
        {batch &&
          keptShots.map((keep) => (
            <RecordItem key={keep.shot_id} title={`第 ${keep.shot_number} 镜 · 建议保留`}>
              <p>
                核对版本 {keep.expected_version}：{keep.rationale}
              </p>
            </RecordItem>
          ))}
      </RecordList>
      {batch && pending.length > 0 && (
        <>
          <p>未作选择的项目暂缓处理。确认后只保存已选的改稿决定。</p>
          <Button
            tone="accent"
            disabled={
              !enabled || decide.isPending || !selected.length || !selected.every(validDecision)
            }
            onClick={() => decide.mutate(selected)}
          >
            确认所选决定（{selected.length}）
          </Button>
        </>
      )}
      {stale && (
        <p role="status" data-testid="director-agent-stale">
          {staleSpeaker
            ? "镜头版本已变化，请在当前镜头重新选择说话人。"
            : "一个或多个镜头版本已变化，请切换到对应镜头重新核对建议。"}
          {staleForCurrentShot && !batch && !staleSpeaker && onRegenerate && (
            <Button disabled={!enabled || dirty || decide.isPending} onClick={onRegenerate}>
              基于最新版本重新生成
            </Button>
          )}
        </p>
      )}
      {unverified && (
        <p role="status" data-testid="director-agent-unverified">
          非当前镜头的目标版本在确认时由后端核对；冲突不会覆盖已有修改。
        </p>
      )}
      {error && <p role="alert">{error}</p>}
    </section>
  );
}
