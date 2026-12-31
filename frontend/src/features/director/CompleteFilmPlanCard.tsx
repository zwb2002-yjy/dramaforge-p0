import { useMutation, useQueryClient } from "@tanstack/react-query";
import { EgressSummary } from "../../components/EgressSummary";
import { ActionLink, Button, Disclosure, ExternalLink } from "../../components/ui";
import { artifactContentUrl } from "../../lib/api";
import { queryKeys } from "../../lib/queryKeys";
import type { components } from "../../shared/api/generated";
import { FinalFilmPlayback } from "../editing/FinalFilmPlayback";
import { replayRecoveryItem } from "../maintenance/api";
import { HumanReviewDecisionPanel } from "../review";
import { filmStepNames, filmStepWaitReasons, filmVoiceMismatchText } from "./completeFilmLabels";
import { FilmStoryExpressions } from "./FilmStoryExpressions";
import { FilmStoryUpdates } from "./FilmStoryUpdates";
import "./complete-film-plan.css";

const states: Record<string, string> = {
  pending: "待开始",
  ready: "可推进",
  running: "进行中",
  waiting: "等待中",
  waiting_user: "等待你的决定",
  waiting_execution: "等待任务结果",
  succeeded: "已完成",
  failed: "失败",
  cancelled: "已取消",
};
const staleReasons: Record<string, string> = {
  project_changed: "项目要求已变化",
  creative_profile_changed: "创作方向或创作设置已变化",
  story_changed: "故事、镜头或提示词已变化",
  edit_fork_changed: "选定的原剪辑已变化，请重新选择",
};

type Step = components["schemas"]["CompleteFilmStepPreview"];

function FilmCandidateReview({
  projectId,
  target,
}: {
  projectId: string;
  target: components["schemas"]["CompleteFilmReviewTarget"];
}) {
  const client = useQueryClient();
  const image = target.stage === "image_keyframe";
  const media = artifactContentUrl(projectId, target.artifact_id);
  return (
    <Disclosure title="查看这次候选并作出审片决定" compact lazy>
      {image ? (
        <img src={media} alt="本次制作的关键帧候选" className="complete-film-review-media" />
      ) : (
        <video src={media} controls playsInline preload="none" aria-label="本次制作的视频候选" />
      )}
      <HumanReviewDecisionPanel
        projectId={projectId}
        shotId={target.shot_id}
        artifactId={target.artifact_id}
        stage={image ? "formal_keyframe" : "formal_video"}
        reviewKind={image ? "identity" : "video_drift"}
        expectedReviewNodeRunId={target.review_node_run_id}
        title={image ? "关键帧审片" : "视频审片"}
        formalSelection="goal"
        onChanged={() =>
          client.invalidateQueries({ queryKey: queryKeys.director.goals(projectId) })
        }
      />
    </Disclosure>
  );
}

function FilmDownloadRecovery({
  projectId,
  nodeRunId,
  failedAt,
}: {
  projectId: string;
  nodeRunId: string;
  failedAt: string;
}) {
  const client = useQueryClient();
  const recover = useMutation({
    retry: false,
    mutationFn: () =>
      replayRecoveryItem({
        kind: "media_node_run",
        id: nodeRunId,
        project_id: projectId,
        failed_at: failedAt,
      }),
    onSettled: async () => {
      await Promise.all([
        client.invalidateQueries({ queryKey: queryKeys.director.goals(projectId) }),
        client.invalidateQueries({ queryKey: queryKeys.maintenance.recovery() }),
      ]);
    },
  });
  return (
    <>
      <p>供应商已返回结果，素材下载失败。</p>
      <Button disabled={recover.isPending || recover.isSuccess} onClick={() => recover.mutate()}>
        重新下载原素材
      </Button>
      {recover.isSuccess && (
        <p role="status">{recover.data.applied ? "已安排重新下载。" : "原任务状态已更新。"}</p>
      )}
      {recover.isError && <p role="alert">未能确认下载恢复，请核对原任务状态。</p>}
    </>
  );
}

function FilmStep({
  projectId,
  step,
  actionable = false,
}: {
  projectId: string;
  step: Step;
  actionable?: boolean;
}) {
  const download = step.receipt?.download_recovery as
    { node_run_id?: unknown; failed_at?: unknown } | undefined;
  const nodeRunId = typeof download?.node_run_id === "string" ? download.node_run_id : null;
  const failedAt = typeof download?.failed_at === "string" ? download.failed_at : null;
  const canRecover =
    actionable &&
    step.status === "waiting_user" &&
    step.wait_reason === "PROVIDER_MEDIA_DOWNLOAD_FAILED";
  const voiceMismatchText =
    step.status === "waiting_user" && step.wait_reason === "COMPLETE_FILM_VOICE_DURATION_MISMATCH"
      ? filmVoiceMismatchText(step.receipt)
      : null;
  return (
    <li>
      {actionable && step.episode_number != null && `第 ${step.episode_number} 集 · `}
      {filmStepNames[step.key]} · {states[step.status] ?? "等待核对状态"}
      {canRecover && nodeRunId && failedAt ? (
        <FilmDownloadRecovery
          key={failedAt}
          projectId={projectId}
          nodeRunId={nodeRunId}
          failedAt={failedAt}
        />
      ) : actionable && step.review_target ? (
        <FilmCandidateReview projectId={projectId} target={step.review_target} />
      ) : (
        step.wait_reason && (
          <p>
            {voiceMismatchText ??
              filmStepWaitReasons[step.wait_reason] ??
              "这一步有待处理事项，请查看目标中的等待原因。"}
          </p>
        )
      )}
    </li>
  );
}

function FilmDelivery({
  projectId,
  episode,
}: {
  projectId: string;
  episode: components["schemas"]["CompleteFilmEpisodePreview"];
}) {
  const completed = episode.steps.find(
    (step) => step.key === "deliver" && step.status === "succeeded",
  );
  const receipt = completed?.receipt;
  const retained = episode.retained_delivery;
  const artifactId = receipt ? receipt.artifact_id : retained?.mp4_artifact_id;
  const exportId = receipt ? receipt.export_id : retained?.export_id;
  const subtitleId = receipt ? receipt.subtitle_artifact_id : retained?.srt_artifact_id;
  const editSessionId = receipt ? receipt.edit_session_id : retained?.edit_session_id;
  const timelineVersion = receipt ? receipt.timeline_version : retained?.timeline_version;
  if (typeof artifactId !== "string" || typeof exportId !== "string") return null;
  return (
    <section aria-label={`第 ${episode.episode_number} 集成片`}>
      {typeof timelineVersion === "number" && (
        <p>
          第 {episode.episode_number} 集 · 剪辑 v{timelineVersion}
        </p>
      )}
      {!receipt && retained && <p>保留本集原来交付的成片。</p>}
      <FilmStoryExpressions projectId={projectId} expressions={episode.expression_evidence} />
      <FinalFilmPlayback
        projectId={projectId}
        artifactId={artifactId}
        subtitleArtifactId={typeof subtitleId === "string" ? subtitleId : null}
        preload="none"
        label={`第 ${episode.episode_number} 集成片播放器`}
      />
      <ExternalLink
        href={artifactContentUrl(projectId, artifactId)}
        download={`episode-${episode.episode_number}.mp4`}
      >
        下载本集 MP4
      </ExternalLink>
      {typeof subtitleId === "string" && (
        <ExternalLink
          href={artifactContentUrl(projectId, subtitleId)}
          download={`episode-${episode.episode_number}.srt`}
        >
          下载本集字幕
        </ExternalLink>
      )}
      {typeof editSessionId === "string" && (
        <ActionLink
          to="/projects/$projectId"
          params={{ projectId }}
          search={{ tool: "editing", sessionId: editSessionId }}
        >
          查看本集成片与剪辑
        </ActionLink>
      )}
    </section>
  );
}

function FilmImageReferences({
  episodes,
  projectId,
}: {
  projectId: string;
  episodes: components["schemas"]["CompleteFilmPreview"]["episodes"];
}) {
  const groups = episodes.flatMap((episode) =>
    (episode.generations ?? []).flatMap((generation, index) => {
      const references = episode.generation_facts[generation.key]?.pinned_image_references;
      return references?.length
        ? [{ episode: episode.episode_number, index: index + 1, references }]
        : [];
    }),
  );
  if (!groups.length) return null;
  return (
    <section aria-label="本方案使用的参考图">
      <p>这次生成将使用以下参考图：</p>
      {groups.map(({ episode, index, references }) => (
        <div key={episode + ":" + index}>
          <p>
            第 {episode} 集，第 {index} 项生成（{references.length} 张）
          </p>
          <ol>
            {references.map((reference) => (
              <li key={reference.source.asset_version_reference_id}>
                {reference.source.purpose === "identity"
                  ? "角色参考图"
                  : reference.source.purpose === "clothing"
                    ? "服装参考图"
                    : "场景参考图"}
                ：{reference.display_name}
                {reference.member_label && reference.member_label !== reference.display_name
                  ? ` · ${reference.member_label}`
                  : ""}
                （版本 {reference.asset_version_number}）{" "}
                <ExternalLink href={artifactContentUrl(projectId, reference.artifact_id)}>
                  查看原图
                </ExternalLink>
              </li>
            ))}
          </ol>
          {references.some((reference) => reference.source.purpose === "clothing") && (
            <p>服装图会作为生成参考，实际造型仍需审片确认。</p>
          )}
        </div>
      ))}
    </section>
  );
}

export function CompleteFilmPlanCard({
  projectId,
  plan,
  onReviseEpisode,
  allowActions = false,
  showDeliveryFirst = false,
}: {
  projectId: string;
  plan: components["schemas"]["CompleteFilmPreview"];
  onReviseEpisode?: (episodeNumber: number) => void;
  allowActions?: boolean;
  showDeliveryFirst?: boolean;
}) {
  const actionable = allowActions
    ? plan.episodes.flatMap((episode) =>
        episode.steps.filter(
          (step) =>
            step.status === "waiting_user" &&
            step.wait_reason !== "input_stale" &&
            (step.review_target || step.wait_reason === "PROVIDER_MEDIA_DOWNLOAD_FAILED"),
        ),
      )
    : [];
  const narrationCount = plan.episodes.flatMap((episode) =>
    Object.values(episode.generation_facts).filter((facts) => facts.narration_scope),
  ).length;
  return (
    <section className="complete-film-plan" aria-label="完整制作方案">
      <h3>{plan.title}</h3>
      {Boolean(plan.input_stale_reasons?.length) && (
        <p role="alert">
          {plan.input_stale_reasons.map((reason) => staleReasons[reason]).join("；")}
          。请先调整方案，后续制作会等待核对。
        </p>
      )}
      <p>
        共 {plan.episodes.length} 集。本次预计新增 {plan.new_provider_calls}{" "}
        次供应商操作，目标累计上限 {plan.max_provider_calls} 次。
      </p>
      {narrationCount > 0 && <p>含 {narrationCount} 段中文旁白，不绑定角色。</p>}
      {plan.episodes.map(
        (episode) =>
          episode.fork_edit_from && (
            <p key={episode.episode_number}>
              第 {episode.episode_number} 集：原剪辑 v{episode.fork_edit_from.timeline_version}（
              {episode.fork_edit_from.edit_session_id.slice(-8)}）及原成片保持不变。
              新剪辑仅采用本次方案列出的画面、声音与字幕，不会自动导入旧剪辑设置。
            </p>
          ),
      )}
      <FilmImageReferences episodes={plan.episodes} projectId={projectId} />
      {showDeliveryFirst &&
        plan.episodes.map((episode) => (
          <FilmDelivery key={episode.episode_number} projectId={projectId} episode={episode} />
        ))}
      {actionable.length > 0 && (
        <ol aria-label="需要处理的制作步骤">
          {actionable.map((step) => (
            <FilmStep
              key={step.flow_key + ":" + step.key}
              projectId={projectId}
              step={step}
              actionable
            />
          ))}
        </ol>
      )}
      <ol aria-label="故事准备">
        <FilmStep projectId={projectId} step={plan.story_step} />
      </ol>
      {plan.episodes.map((episode) => (
        <Disclosure
          key={episode.episode_number}
          title={"第 " + episode.episode_number + " 集 · " + episode.title}
        >
          {onReviseEpisode && plan.episodes.length > 1 && (
            <Button onClick={() => onReviseEpisode(episode.episode_number)}>
              提出对第 {episode.episode_number} 集的修改
            </Button>
          )}
          <p>
            {episode.clips.length} 个片段，共{" "}
            {episode.clips.reduce((sum, clip) => sum + clip.duration_seconds, 0)} 秒，交付{" "}
            {episode.outputs.join("、").toUpperCase()}。
          </p>
          {episode.render_frame && (
            <p>
              成片画面 {episode.render_frame.width} × {episode.render_frame.height}。
            </p>
          )}
          <p>
            {episode.changes.editing === "replace"
              ? "按本次确认范围更新剪辑。"
              : episode.changes.editing === "retain"
                ? "保留已有剪辑。"
                : "创建本集剪辑。"}
          </p>
          <FilmStoryUpdates updates={episode.story_updates} />
          {!episode.retained_delivery &&
            !episode.steps.some(
              (step) => step.key === "deliver" && step.status === "succeeded",
            ) && (
              <FilmStoryExpressions
                projectId={projectId}
                expressions={episode.expression_evidence}
              />
            )}
          {!!episode.story_additions?.length && (
            <Disclosure title="新增场景与镜头" compact>
              <ul>
                {episode.story_additions.map((addition, index) => (
                  <li key={index}>
                    {addition.kind === "scene" ? (
                      <>
                        <p>
                          新增场景 {addition.scene_number} · {addition.location_name} ·{" "}
                          {addition.time_of_day}
                        </p>
                        {addition.text.synopsis && <p>{addition.text.synopsis}</p>}
                        {addition.shots.map((shot) => (
                          <p key={shot.shot_number}>
                            镜头 {shot.shot_number} · {shot.text.visual_description}
                          </p>
                        ))}
                      </>
                    ) : (
                      <p>
                        场景 {addition.scene_number} 新增镜头 {addition.shot.shot_number} ·{" "}
                        {addition.shot.text.visual_description}
                      </p>
                    )}
                  </li>
                ))}
              </ul>
            </Disclosure>
          )}
          <Disclosure title="本集故事与片段安排">
            <p className="pre-wrap">{episode.story_markdown}</p>
            <ol>
              {episode.clips.map((clip, index) => (
                <li key={index}>
                  <p>
                    {clip.duration_seconds} 秒 · {clip.subtitle || "无字幕"}
                  </p>
                  <p>
                    {clip.source.kind === "generated_media"
                      ? "使用本方案生成的候选"
                      : clip.source.kind === "delivered_media"
                        ? "使用原交付中已选用的素材"
                        : clip.source.kind === "public_material"
                          ? "使用固定版本的公共素材"
                          : "使用固定版本的项目素材"}
                  </p>
                  <p>
                    {
                      episode.source_facts.find(
                        (fact) =>
                          fact.clip_id === "film-clip-" + (index + 1) && fact.role !== "audio",
                      )?.display_name
                    }
                  </p>
                  {clip.audio_source && (
                    <p>
                      {clip.audio_source.kind === "generated_media"
                        ? "使用本方案批准的新配音。"
                        : "使用已确认的固定版本音轨。"}
                    </p>
                  )}
                </li>
              ))}
            </ol>
          </Disclosure>
          {(episode.generations ?? []).map((generation, index) => {
            const facts = episode.generation_facts[generation.key];
            if (!facts)
              return (
                <p role="alert" key={generation.key}>
                  第 {index + 1} 项生成的配置依据缺失，请重新读取方案。
                </p>
              );
            const referencePosition = (episode.generations ?? []).findIndex(
              (item) => item.key === facts.reference_scope?.generation_key,
            );
            const frameScope = facts.reference_scope;
            const savedTail =
              frameScope && "last_frame" in frameScope ? frameScope.last_frame : null;
            const savedTailLabel =
              savedTail &&
              typeof savedTail === "object" &&
              "label" in savedTail &&
              typeof savedTail.label === "string"
                ? savedTail.label
                : null;
            const speaker = "dialogue_speaker" in facts ? facts.dialogue_speaker : null;
            const speakerLabel =
              speaker &&
              typeof speaker === "object" &&
              "display_name" in speaker &&
              typeof speaker.display_name === "string" &&
              "version_number" in speaker &&
              typeof speaker.version_number === "number"
                ? `${speaker.display_name}（角色版本 ${speaker.version_number}）`
                : null;
            return (
              <Disclosure
                key={generation.key}
                title={"第 " + (index + 1) + " 项生成 · " + facts.model_id}
              >
                {facts.voice_execution ? (
                  <>
                    {facts.narration_scope ? (
                      <p>
                        中文旁白 · 第 {facts.narration_scope.clip_ordinal} 段， 画面{" "}
                        {facts.narration_scope.clip_duration_seconds} 秒。旁白不绑定角色，
                        过长会先停下，不截断。
                      </p>
                    ) : (
                      "draft_shot" in generation && (
                        <>
                          <p>
                            第 {generation.draft_shot.scene_number} 场 · 第{" "}
                            {generation.draft_shot.shot_number} 镜配音
                          </p>
                          {speakerLabel && <p>说话人：{speakerLabel}</p>}
                        </>
                      )
                    )}
                    <p>
                      音色 {facts.voice_execution.voice}，语速调整{" "}
                      {facts.voice_execution.rate_percent}%，输出 WAV。
                    </p>
                  </>
                ) : (
                  <p>
                    模型修订 {facts.model_revision}，画幅{" "}
                    {facts.output_aspect_ratio ?? "由有效模型规格决定"}，规格{" "}
                    {facts.output_size ?? facts.output_resolution ?? "由有效模型规格决定"}。
                  </p>
                )}
                {facts.duration_seconds != null && (
                  <p>本次向供应商申请 {facts.duration_seconds} 秒视频。</p>
                )}
                {facts.reference_scope && (
                  <p>
                    {facts.reference_scope.source === "delivered_plan_formal_keyframe"
                      ? "使用原交付已正式选用的关键帧作为首帧"
                      : referencePosition >= 0
                        ? `使用本集第 ${referencePosition + 1} 项生成并选用的关键帧作为首帧`
                        : "需要重新核对已批准的首帧来源"}
                    ，首帧最多 {facts.reference_scope.max_count} 张。
                    提交视频生成前会核对图片版本、内容与许可。
                  </p>
                )}
                {savedTailLabel && (
                  <p>
                    第二张是此镜头已保存的尾帧「{savedTailLabel}
                    」。按首帧、尾帧的顺序提交两张图；尾帧或许可变化时停止，不改为单首帧。
                  </p>
                )}
                <p className="pre-wrap">{facts.effective_prompt}</p>
                <p>按批准的技术检查和来源许可规则选用候选。人工审阅结论单独记录。</p>
                <EgressSummary egress={facts.egress} />
              </Disclosure>
            );
          })}
          <ol aria-label={"第 " + episode.episode_number + " 集制作步骤"}>
            {episode.steps.map((step) => (
              <FilmStep key={step.flow_key + ":" + step.key} projectId={projectId} step={step} />
            ))}
          </ol>
          {!showDeliveryFirst && <FilmDelivery projectId={projectId} episode={episode} />}
        </Disclosure>
      ))}
    </section>
  );
}
