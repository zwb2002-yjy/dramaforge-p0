import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Alert, Button, Disclosure } from "../../components/ui";
import { apiGet } from "../../lib/api";
import { queryKeys } from "../../lib/queryKeys";
import type { components } from "../../shared/api/generated";
import { CompleteFilmPlanCard } from "./CompleteFilmPlanCard";

type Revision = components["schemas"]["FilmRevisionDiff"];
type Change = components["schemas"]["FilmRevisionChange"];

function changeName(change: Change) {
  const episode = `第 ${change.episode_number} 集`;
  if (change.kind === "replace_story_segment") return `${episode} · 故事片段`;
  if (change.kind === "replace_clip")
    return `${episode} · 第 ${(change.clip_ordinal ?? 0) + 1} 个剪辑片段`;
  if (change.kind === "update_formal_story") return `${episode} · 已采用内容修改`;
  return `${episode} · 生成项 ${change.generation_key}`;
}

export function FilmPlanRevision({
  projectId,
  runId,
  revision,
}: {
  projectId: string;
  runId: string;
  revision: Revision;
}) {
  const [showOriginal, setShowOriginal] = useState(false);
  const original = useQuery({
    queryKey: [...queryKeys.director.goals(projectId), runId, "plan", revision.base.plan_id],
    queryFn: ({ signal }) =>
      apiGet<components["schemas"]["PlanRead"]>(
        `/api/v1/projects/${projectId}/director/master-runs/${runId}/plans/${revision.base.plan_id}`,
        undefined,
        signal,
      ),
    enabled: showOriginal,
    retry: false,
  });
  const exactOriginal =
    original.data &&
    original.data.id === revision.base.plan_id &&
    original.data.master_run_id === runId &&
    original.data.revision === revision.base.plan_revision &&
    original.data.plan_hash === revision.base.plan_hash;
  return (
    <section aria-label="本次方案修改">
      <h3>这次改了什么</h3>
      <p>依据原方案 v{revision.base.plan_revision} 修改；确认后才会使用新方案。</p>
      {revision.preserved_episode_numbers.length > 0 && (
        <p>未改动：{revision.preserved_episode_numbers.map((n) => `第 ${n} 集`).join("、")}。</p>
      )}
      <ul>
        {revision.changes.map((change, index) => (
          <li key={index}>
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
        次。 目标累计上限：{revision.provider_calls.before_total} →{" "}
        {revision.provider_calls.after_total} 次。
      </p>
      <Disclosure title="查看原方案" open={showOriginal} onOpenChange={setShowOriginal} lazy>
        {original.isPending && <p role="status">正在读取原方案…</p>}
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
    </section>
  );
}
