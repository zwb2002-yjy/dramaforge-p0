import { CompareCandidates } from "../shots/CompareCandidates";
import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useContext, useEffect, useRef, useState } from "react";
import { StudioSelection } from "../../components/workstation/StudioSelection";
import { focusProjectDirector } from "../../components/workstation/projectNavigation";
import { ActionLink, Alert, Button, Field, Select, Disclosure } from "../../components/ui";
import { artifactContentUrl } from "../../lib/api";
import { queryKeys } from "../../lib/queryKeys";
import { fetchOpenCutManifest } from "../editing/api";
import { fetchProjectAssets } from "../assets/api";
import { fetchScriptWorkspace } from "../script/api";
import { fetchProjectShots, fetchShotWorkbench } from "../shots/api";
import { parseShotCandidates, isConfirmableShotCandidate } from "../shots/shotCandidates";
import { WORK_TYPE_LABELS } from "./projectIntent";
import type { ProjectRead } from "./api";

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
  const selected = choice
    ? candidates.find((item) => item.artifactId === choice)
    : (candidates.find((item) => item.artifactId === formal?.artifact_id) ?? candidates[0]);
  const id =
    selected?.artifactId ??
    (choice && choice !== formal?.artifact_id ? undefined : formal?.artifact_id);
  const video = selected ? selected.stage === "video" : !!formal;
  const media = id ? artifactContentUrl(projectId, id) : null;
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
      {initialArtifact && choice && shots.isSuccess && (!shot || (workbench.isSuccess && !id)) && (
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
      {shot && (shots.data?.length ?? 0) > 1 && (
        <Field>
          当前镜头{" "}
          <Select
            value={shot.id}
            onChange={(event) => {
              selectShot(event);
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
      <div className="studio-preview">
        {media ? (
          video ? (
            <video
              key={id}
              ref={player}
              controls
              preload="metadata"
              src={media}
              aria-label="作品预览"
              onPlay={(event) => {
                player.current = event.currentTarget;
              }}
              onSeeking={(event) => {
                player.current = event.currentTarget;
              }}
            />
          ) : (
            <img src={media} alt="当前关键帧候选" />
          )
        ) : shots.isPending ||
          manifest.isPending ||
          (shot && workbench.isPending) ||
          (noShots && (story.isPending || assets.isPending)) ? (
          <p role="status">正在读取作品…</p>
        ) : (
          <div>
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
            {hasStory && (
              <ActionLink to="/projects/$projectId/script" params={{ projectId }} search={{}}>
                查看故事剧本
              </ActionLink>
            )}{" "}
            {hasAssets && (
              <ActionLink to="/projects/$projectId/assets" params={{ projectId }} search={{}}>
                查看项目素材
              </ActionLink>
            )}{" "}
            {!hasStory && !hasAssets && (
              <ActionLink to="/projects/$projectId/files" params={{ projectId }}>
                加入项目资料
              </ActionLink>
            )}{" "}
            <Button onClick={focusProjectDirector}>和导演讨论</Button>
          </div>
        )}
      </div>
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
      {candidates.length > 0 && (
        <section className="studio-results">
          <h2>
            生成结果 <span>（{candidates.length}）</span>
          </h2>
          <div className="studio-candidates" aria-label="镜头候选">
            {candidates.map((item, index) => (
              <Button
                key={item.artifactId}
                className="studio-candidate"
                aria-label={`预览第 ${index + 1} 个${item.stage === "video" ? "视频" : "关键帧"}`}
                aria-pressed={item.artifactId === id}
                tone={item.artifactId === id ? "primary" : "default"}
                onClick={() => choose(item.artifactId)}
              >
                {item.stage === "video" ? (
                  <video
                    muted
                    playsInline
                    preload="metadata"
                    src={artifactContentUrl(projectId, item.artifactId) + "#t=0.01"}
                  />
                ) : (
                  <img src={artifactContentUrl(projectId, item.artifactId)} alt="" />
                )}
                <span>
                  {item.stage === "video" ? "视频" : "关键帧"} {index + 1}
                </span>
              </Button>
            ))}
          </div>
        </section>
      )}
      {selected && shot && (
        <ActionLink
          to="/projects/$projectId/review"
          params={{ projectId }}
          search={{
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
      {!candidates.length && project.creative_goal && <p>{project.creative_goal}</p>}
      {resumePath && <Link to={resumePath}>继续上次工作</Link>}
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
      </Disclosure>
    </section>
  );
}
