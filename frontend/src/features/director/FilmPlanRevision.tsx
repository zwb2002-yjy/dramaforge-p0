import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { FilmVersionImpact } from "../../components/FilmVersionImpact";
import { Alert, Button, Disclosure } from "../../components/ui";
import { apiGet } from "../../lib/api";
import { queryKeys } from "../../lib/queryKeys";
import type { components } from "../../shared/api/generated";
import { CompleteFilmPlanCard } from "./CompleteFilmPlanCard";

type Revision = components["schemas"]["FilmRevisionDiff"];
type Change = components["schemas"]["FilmRevisionChange"];
type EpisodeImpact = components["schemas"]["FilmRevisionEpisodeImpact"];
type DeliveredBase = components["schemas"]["PlanRead"]["delivered_film_base"];

function changeName(change: Change) {
  const episode = `第 ${change.episode_number} 集`;
  if (change.kind === "replace_story_segment") return `${episode} · 故事片段`;
  if (change.kind === "replace_clip")
    return `${episode} · 第 ${(change.clip_ordinal ?? 0) + 1} 个剪辑片段`;
  if (change.kind === "insert_clip") return `${episode} · 新增剪辑片段`;
  if (change.kind === "remove_clip")
    return `${episode} · 从本版成片移除原第 ${(change.clip_ordinal ?? 0) + 1} 个片段`;
  if (change.kind === "reorder_clips") return `${episode} · 调整播放顺序`;
  if (change.kind === "update_formal_story") return `${episode} · 已采用内容修改`;
  if (change.kind === "add_formal_story") {
    return change.story_shot_number == null
      ? `${episode} · 新增场景 ${change.story_scene_number}`
      : `${episode} · 场景 ${change.story_scene_number} 新增镜头 ${change.story_shot_number}`;
  }
  if (change.kind === "insert_generation")
    return `${episode} · 新增生成项 ${change.generation_key}`;
  return `${episode} · 生成项 ${change.generation_key}`;
}

export function FilmRevisionImpact({ impacts }: { impacts: readonly EpisodeImpact[] }) {
  return (
    <ul aria-label="逐集修改影响">
      {impacts.map((impact) => (
        <li key={impact.episode_number}>
          <strong>
            第 {impact.episode_number} 集 ·{" "}
            {impact.export === "retain"
              ? "保留原交付文件"
              : impact.caption_only
                ? "只改字幕，重新导出本集"
                : "重新导出本集"}
          </strong>
          <p>
            故事{impact.story === "retain" ? "保留" : "修改后核对"}； 画面
            {impact.visuals === "retain" ? "保留" : "核对新画面安排"}； 音轨
            {impact.audio === "retain" ? "保留" : "核对新音轨安排"}； 字幕
            {impact.subtitles === "retain" ? "保留" : "更新字幕文件"}； 剪辑
            {impact.editing === "retain" ? "沿用" : "更新"}。
          </p>
          <p>
            {impact.new_provider_calls === 0
              ? "本集不新增供应商操作。"
              : `本集预计新增 ${impact.new_provider_calls} 次供应商操作。`}
          </p>
        </li>
      ))}
    </ul>
  );
}

export function FilmPlanRevision({
  projectId,
  runId,
  revision,
  deliveredBase,
}: {
  projectId: string;
  runId: string;
  revision: Revision;
  deliveredBase?: DeliveredBase;
}) {
  const originalRunId =
    revision.base.kind !== "delivered"
      ? runId
      : deliveredBase?.plan_id === revision.base.plan_id &&
          deliveredBase.plan_revision === revision.base.plan_revision &&
          deliveredBase.plan_hash === revision.base.plan_hash
        ? deliveredBase.master_run_id
        : null;
  return (
    <section aria-label="本次方案修改">
      <h3>这次改了什么</h3>
      <p>
        {revision.base.kind === "delivered" ? "以已交付版本" : "依据原方案"} v
        {revision.base.plan_revision} 修改；确认后才会使用新方案。
      </p>
      <FilmVersionImpact impacts={revision.character_version_impacts ?? []} />
      <FilmVersionImpact impacts={revision.scene_version_impacts ?? []} kind="scene" />
      {revision.episode_impacts?.length ? (
        <FilmRevisionImpact impacts={revision.episode_impacts} />
      ) : null}
      {!revision.episode_impacts?.length && revision.preserved_episode_numbers.length > 0 && (
        <p>
          未改动：
          {revision.preserved_episode_numbers.map((n) => `第 ${n} 集`).join("、")}。
        </p>
      )}
      <ul>
        {revision.changes.map((change, index) => (
          <li key={index}>
            {change.clip_impact && (
              <>
                <p>
                  第 {change.episode_number} 集片段 {change.clip_impact.before_count} →{" "}
                  {change.clip_impact.after_count}，新增 {change.clip_impact.added_count}，移除{" "}
                  {change.clip_impact.removed_count}，调整顺序 {change.clip_impact.reordered_count}
                  。
                </p>
                {change.clip_impact.removed_generation_keys.length > 0 && (
                  <p>
                    新剪辑无需制作这些生成项：
                    {change.clip_impact.removed_generation_keys.join("、")}
                    。原素材和任务回执保留。
                  </p>
                )}
              </>
            )}
            <Disclosure title={changeName(change)} compact>
              <p>修改前</p>
              <p className="pre-wrap">{change.before.summary}</p>
              {change.before.truncated && <p>原内容这里只显示摘要，可展开原方案核对全文。</p>}
              <p>修改后</p>
              <p className="pre-wrap">{change.after.summary}</p>
              {change.after.truncated && <p>新内容这里只显示摘要，全文见下方完整方案。</p>}
            </Disclosure>
          </li>
        ))}
      </ul>
      {Object.entries(revision.affected_generation_keys).map(
        ([episode, keys]) =>
          keys.length > 0 && (
            <p key={episode}>
              第 {episode} 集：影响 {keys.length} 个生成项，包含依赖这些修改的后续项。
            </p>
          ),
      )}
      <p>
        预计新增生成：{revision.provider_calls.before_new} → {revision.provider_calls.after_new}{" "}
        次。 目标累计上限：
        {revision.provider_calls.before_total} → {revision.provider_calls.after_total} 次。
      </p>
      <OriginalFilmPlan projectId={projectId} runId={originalRunId} identity={revision.base} />
    </section>
  );
}

export function OriginalFilmPlan({
  projectId,
  runId,
  identity,
}: {
  projectId: string;
  runId: string | null;
  identity: Pick<Revision["base"], "plan_id" | "plan_revision" | "plan_hash">;
}) {
  const [open, setOpen] = useState(false);
  const original = useQuery({
    queryKey: [...queryKeys.director.goals(projectId), runId, "plan", identity.plan_id],
    queryFn: ({ signal }) =>
      apiGet<components["schemas"]["PlanRead"]>(
        `/api/v1/projects/${projectId}/director/master-runs/${runId}/plans/${identity.plan_id}`,
        undefined,
        signal,
      ),
    enabled: open && runId !== null,
    retry: false,
  });
  const exactOriginal =
    original.data &&
    original.data.id === identity.plan_id &&
    original.data.master_run_id === runId &&
    original.data.revision === identity.plan_revision &&
    original.data.plan_hash === identity.plan_hash;
  return (
    <Disclosure title="查看原方案" open={open} onOpenChange={setOpen} lazy>
      {runId === null && <Alert type="error" description="原交付版本身份不完整。" />}
      {runId !== null && original.isPending && <p role="status">正在读取原方案…</p>}
      {original.isError && (
        <Alert
          type="error"
          description="暂时无法读取原方案。"
          action={<Button onClick={() => void original.refetch()}>重新读取</Button>}
        />
      )}
      {original.data && !exactOriginal && (
        <Alert type="error" description="原方案身份不匹配，请重新读取当前方案。" />
      )}
      {exactOriginal && original.data?.complete_film && (
        <CompleteFilmPlanCard projectId={projectId} plan={original.data.complete_film} />
      )}
    </Disclosure>
  );
}
