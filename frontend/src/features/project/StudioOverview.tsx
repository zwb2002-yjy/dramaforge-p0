import { CompareCandidates } from "../shots/CompareCandidates";
import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useContext, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { Clapperboard, ImageOff } from "lucide-react";
import { StudioMediaThumbnail } from "../../components/workstation/StudioMediaThumbnail";
import { StudioSelection } from "../../components/workstation/StudioSelection";
import { focusProjectDirector } from "../../components/workstation/projectNavigation";
import { OpenDirectorGoal } from "../../components/workstation/projectChatLayout";
import { ActionLink, Alert, Button, Field, Select, Disclosure } from "../../components/ui";
import { artifactContentUrl } from "../../lib/api";
import { queryKeys } from "../../lib/queryKeys";
import {
  getSelectedWorkspaceId,
  subscribeSelectedWorkspaceId,
} from "../../lib/navigationPreferences";
import { fetchOpenCutManifest } from "../editing/api";
import {
  useDeliveryGoalPage,
  useDeliveryGoalPlan,
  useProjectDirectorThread,
} from "../director/deliveryGoalQueries";
import { fetchProjectAssets } from "../assets/api";
import { fetchScriptWorkspace } from "../script/api";
import { fetchProjectShots, fetchShotWorkbench } from "../shots/api";
import { parseShotCandidates, isConfirmableShotCandidate } from "../shots/shotCandidates";
import { WORK_TYPE_LABELS } from "./projectIntent";
import type { ProjectRead } from "./api";
import "./studio-overview.css";

function ProjectDirectorNextStep({
  projectId,
  workspaceId,
}: {
  projectId: string;
  workspaceId: string;
}) {
  const openGoal = useContext(OpenDirectorGoal);
  const currentWorkspace = useSyncExternalStore(
    subscribeSelectedWorkspaceId,
    getSelectedWorkspaceId,
  );
  const canOpen = Boolean(openGoal && workspaceId === currentWorkspace);
  const thread = useProjectDirectorThread(projectId, canOpen);
  const threadId =
    canOpen && thread.data?.scope_type === "project" && thread.data.scope_entity_id === projectId
      ? thread.data.id
      : null;
  const goals = useDeliveryGoalPage(projectId, 0, Boolean(threadId));
  const matching =
    goals.data?.items.filter(
      (goal) => goal.project_id === projectId && goal.source_thread_id === threadId,
    ) ?? [];
  const awaitingAuthorization = matching.find(
    (goal) =>
      goal.status === "planning" ||
      (goal.status === "waiting" && goal.wait_reason === "authorization_required"),
  );
  const blocked = matching.find(
    (goal) =>
      goal.status === "failed" ||
      (goal.status === "waiting" &&
        (goal.progress.blocked_steps > 0 ||
          goal.progress.waiting_user > 0 ||
          goal.unresolved_external_count > 0 ||
          ["media_download_failed", "review_required", "input_stale", "policy_denied"].includes(
            goal.wait_reason ?? "",
          ))),
  );
  const active =
    awaitingAuthorization ??
    blocked ??
    matching.find((goal) =>
      ["planning", "waiting", "running", "paused", "stopping"].includes(goal.status),
    );
  const plans = useDeliveryGoalPlan(
    projectId,
    active?.id,
    Boolean(awaitingAuthorization || active?.status === "paused"),
  );
  const plan = plans.isError ? null : plans.data?.[0];
  const pending = Boolean(
    (awaitingAuthorization || active?.status === "paused") &&
    plan?.master_run_id === active?.id &&
    plan?.decision_status === "pending" &&
    plan.complete_film,
  );
  const delivered = matching.find(
    (goal) =>
      goal.current_plan_id &&
      goal.last_verification?.source === "system" &&
      goal.last_verification.checks.some((check) =>
        check.evidence_refs?.some(
          (item) => item.export_id && item.mp4_artifact_id && item.blockers.length === 0,
        ),
      ),
  );

  if (!openGoal || !canOpen || (!active && !delivered) || thread.isError || goals.isError)
    return null;
  return (
    <section aria-label="导演下一步" className="df-section-actions">
      {active && (
        <Button
          onClick={(event) =>
            openGoal(
              { goalId: active.id, section: pending ? "plan" : "progress" },
              event.currentTarget,
            )
          }
        >
          {pending ? "查看待确认方案" : active.id === blocked?.id ? "查看制作原因" : "查看制作进度"}
        </Button>
      )}
      {delivered && (
        <Button
          onClick={(event) =>
            openGoal({ goalId: delivered.id, section: "delivery" }, event.currentTarget)
          }
        >
          查看已交付成片
        </Button>
      )}
    </section>
  );
}

export function StudioOverview({
  project,
  resumePath,
  initialShot,
  initialArtifact,
}: {
  project: ProjectRead;
  resumePath: string | null;
  initialShot?: string;
  initialArtifact?: string;
}) {
  const projectId = project.id;
  const player = useRef<HTMLVideoElement | null>(null);
  const onPreview = useContext(StudioSelection)?.show;
  const manifest = useQuery({
    queryKey: queryKeys.production.opencutManifest(projectId),
    queryFn: () => fetchOpenCutManifest(projectId),
  });
  const shots = useQuery({
    queryKey: queryKeys.shot.review(projectId),
    queryFn: () => fetchProjectShots(projectId),
  });
  const noShots = shots.isSuccess && shots.data.length === 0;
  const story = useQuery({
    queryKey: queryKeys.script.workspace(projectId),
    queryFn: () => fetchScriptWorkspace(projectId),
    enabled: noShots,
  });
  const assets = useQuery({
    queryKey: queryKeys.asset.list(projectId, "", "", "", ""),
    queryFn: () => fetchProjectAssets(projectId),
    enabled: noShots,
  });
  const hasStory = Boolean(story.data?.document || story.data?.episodes?.length);
  const hasAssets = assets.data?.some((asset) => asset.status !== "recycled") ?? false;
  const [shotChoice, selectShot] = useState(initialShot ?? "");
  const shot = shotChoice ? shots.data?.find((row) => row.id === shotChoice) : shots.data?.[0];
  const workbench = useQuery({
    queryKey: queryKeys.shot.reviewWorkbench(projectId, shot?.id),
    queryFn: () => fetchShotWorkbench(projectId, shot!.id),
    enabled: !!shot,
  });
  const candidates = parseShotCandidates(workbench.data?.candidates).filter(
    isConfirmableShotCandidate,
  );
  const [choice, choose] = useState(initialArtifact ?? "");
  const formal = manifest.data?.tracks
    ?.flatMap((track) => track.clips)
    .find((clip) => clip.shot_id === shot?.id && clip.track_kind === "video" && clip.artifact_id);
  const formalId = formal?.artifact_id;
  const results = candidates.map(({ artifactId, stage }) => ({
    id: artifactId,
    video: stage === "video",
  }));
  if (formalId && !results.some((item) => item.id === formalId)) {
    results.push({ id: formalId, video: true });
  }
  const defaultId =
    candidates.find((item) => item.artifactId === formalId)?.artifactId ?? results[0]?.id;
  const result = results.find((item) => item.id === (choice || defaultId));
  const id = result?.id;
  const video = result?.video ?? false;
  const selected = candidates.find((item) => item.artifactId === id);
  const media = id ? artifactContentUrl(projectId, id) : null;
  const [failedMedia, setFailedMedia] = useState<string>();
  const mediaFailed = Boolean(media && media === failedMedia);
  const overviewPending =
    shots.isPending ||
    manifest.isPending ||
    (shot && workbench.isPending) ||
    (noShots && (story.isPending || assets.isPending));
  useEffect(() => {
    onPreview?.(
      media && id && shot
        ? { id, shotId: shot.id, url: media, video, player, contentHash: selected?.contentHash }
        : null,
    );
    return () => onPreview?.(null);
  }, [onPreview, id, media, video, shot, selected?.contentHash]);
  return (
    <section className="studio-overview" aria-label="项目概览">
      {initialArtifact &&
        choice &&
        !overviewPending &&
        shots.isSuccess &&
        (!shot || (workbench.isSuccess && !id)) && (
          <Alert type="warning" description="原消息引用的候选已不可用。" />
        )}
      {shots.isError ||
      manifest.isError ||
      workbench.isError ||
      (noShots && (story.isError || assets.isError)) ? (
        <Alert
          type="error"
          description="部分作品信息读取失败。"
          action={
            <Button
              onClick={() => {
                void shots.refetch();
                void manifest.refetch();
                if (shot) void workbench.refetch();
                if (noShots) {
                  void story.refetch();
                  void assets.refetch();
                }
              }}
            >
              重新读取
            </Button>
          }
        />
      ) : null}
      <div className="studio-preview">
        {mediaFailed ? (
          <div className="studio-preview-empty">
            <ImageOff size={28} aria-hidden="true" />
            <h2 role="status">无法播放或显示这份素材</h2>
            <Button onClick={() => setFailedMedia(undefined)}>重试预览</Button>
          </div>
        ) : media ? (
          video ? (
            <video
              key={id}
              ref={player}
              controls
              playsInline
              preload="auto"
              src={media}
              aria-label="作品预览"
              onError={() => setFailedMedia(media)}
              onPlay={(event) => {
                player.current = event.currentTarget;
              }}
              onSeeking={(event) => {
                player.current = event.currentTarget;
              }}
            />
          ) : (
            <img key={id} src={media} alt="当前关键帧候选" onError={() => setFailedMedia(media)} />
          )
        ) : overviewPending ? (
          <p role="status">正在读取作品…</p>
        ) : (
          <div className="studio-preview-empty">
            <Clapperboard size={32} aria-hidden="true" />
            {shot ? (
              <h2>这个镜头还没有可预览的素材</h2>
            ) : hasStory || hasAssets ? (
              <h2>
                已有{hasStory && hasAssets ? "故事和素材" : hasStory ? "故事" : "素材"}
                ，尚未制作镜头
              </h2>
            ) : (
              <h2>{story.isSuccess && assets.isSuccess ? "从一个想法开始" : "暂无可预览的画面"}</h2>
            )}
            <div className="studio-overview-actions">
              <Button onClick={focusProjectDirector}>和导演讨论</Button>
              {noShots && !hasStory && !hasAssets && story.isSuccess && assets.isSuccess && (
                <ActionLink
                  tone="ghost"
                  to="/projects/$projectId"
                  params={{ projectId }}
                  search={{ tool: "materials" }}
                >
                  加入项目资料
                </ActionLink>
              )}
            </div>
          </div>
        )}
      </div>
      <ProjectDirectorNextStep projectId={projectId} workspaceId={project.workspace_id} />
      <section className="studio-results" aria-label="生成结果">
        <div className="studio-results-heading">
          <h2>生成结果 {!overviewPending && <span>（{results.length}）</span>}</h2>
          {shot && (shots.data?.length ?? 0) > 1 && (
            <Field layout="inline">
              当前镜头
              <Select
                value={shot.id}
                onChange={(value) => {
                  selectShot(value);
                  choose("");
                }}
              >
                {shots.data?.map((item) => (
                  <option key={item.id} value={item.id}>
                    镜头 {item.shot_number} · {item.visual_description}
                  </option>
                ))}
              </Select>
            </Field>
          )}
        </div>
        {results.length > 0 ? (
          <div className="studio-candidates" aria-label="镜头候选">
            {results.map((item, index) => (
              <Button
                key={item.id}
                className="studio-candidate"
                aria-label={`预览第 ${index + 1} 个${item.video ? "视频" : "关键帧"}`}
                aria-pressed={item.id === id}
                onClick={() => choose(item.id)}
              >
                <StudioMediaThumbnail
                  url={artifactContentUrl(projectId, item.id)}
                  video={item.video}
                />
              </Button>
            ))}
          </div>
        ) : (
          !overviewPending &&
          shots.isSuccess &&
          (!shot || workbench.isSuccess) && <p className="muted">暂无生成结果</p>
        )}
      </section>
      {(selected || resumePath) && (
        <div className="studio-overview-actions">
          {selected && shot && (
            <ActionLink
              tone="ghost"
              to="/projects/$projectId"
              params={{ projectId }}
              search={{
                tool: "review",
                shotId: shot.id,
                artifactId: selected.artifactId,
                stage: video ? "formal_video" : "formal_keyframe",
                reviewKind: video ? "video_drift" : "identity",
                from: "overview",
              }}
            >
              审查当前素材
            </ActionLink>
          )}
          {resumePath && <Link to={resumePath}>继续上次工作</Link>}
        </div>
      )}
      {selected && (
        <CompareCandidates
          key={projectId + ":" + selected.artifactId}
          projectId={projectId}
          current={selected}
          alternatives={candidates.filter(
            (item) => item.artifactId !== selected.artifactId && item.stage === selected.stage,
          )}
        />
      )}
      <Disclosure title="项目目标与设定" compact>
        <header>
          <div>
            <p className="muted">
              {project.work_type ? WORK_TYPE_LABELS[project.work_type] : "项目"}
            </p>
            <h1>{project.name}</h1>
          </div>
        </header>
        {project.creative_goal && <p>{project.creative_goal}</p>}
        {noShots && !overviewPending && (hasStory || hasAssets) && (
          <div className="studio-overview-actions">
            <ActionLink
              tone="ghost"
              to="/projects/$projectId"
              params={{ projectId }}
              search={{ tool: "materials" }}
            >
              加入项目资料
            </ActionLink>
            {hasStory && (
              <ActionLink
                tone="ghost"
                to="/projects/$projectId"
                params={{ projectId }}
                search={{ tool: "script" }}
              >
                查看故事剧本
              </ActionLink>
            )}
            {hasAssets && (
              <ActionLink
                tone="ghost"
                to="/projects/$projectId"
                params={{ projectId }}
                search={{ tool: "assets" }}
              >
                查看项目素材
              </ActionLink>
            )}
          </div>
        )}
      </Disclosure>
    </section>
  );
}
