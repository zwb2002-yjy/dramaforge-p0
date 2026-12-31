import { CompareCandidates } from "../shots/CompareCandidates";
import {
  Button,
  Disclosure,
  Field,
  Input,
  Select,
  PageHeader,
  SectionHeader,
  ActionLink,
  Alert,
} from "../../components/ui";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { useContext, useEffect, useRef, useState } from "react";
import { StudioSelection } from "../../components/workstation/StudioSelection";
import { StudioMediaThumbnail } from "../../components/workstation/StudioMediaThumbnail";

import { artifactContentUrl } from "../../lib/api";
import {
  createReviewAnnotation,
  decideReviewAnnotation,
  fetchReviewAnnotations,
  type ReviewAnnotationRead,
} from "./annotationApi";
import { fetchProjectShots } from "../shots/api";
import { queryKeys } from "../../lib/queryKeys";
import { fetchShotWorkbench } from "../shots/api";
import { isConfirmableShotCandidate, parseShotCandidates } from "../shots/shotCandidates";
import { readRepair, type RepairArtifactTarget } from "./repairApi";
import {
  parseReviewTarget,
  type ReviewOrigin,
  type ReviewTarget,
  type ReviewTargetSearch,
} from "./reviewTarget";
import { HumanReviewDecisionPanel } from "./HumanReviewDecisionPanel";
import { MediaReviewCanvas, type NormalizedRegion } from "./MediaReviewCanvas";
import { ReviewEvidenceStrip } from "./ReviewEvidenceStrip";
import { RejectedArtifactNextSteps } from "./RejectedArtifactNextSteps";
import { RepairPlanPanel } from "./RepairPlanPanel";
import { VideoReviewTimeline, type VideoAnnotation } from "./VideoReviewTimeline";
import "./review-workbench.css";

type ReviewWorkspaceProps = {
  projectId: string;
  targetSearch?: ReviewTargetSearch;
  origin?: ReviewOrigin;
};

function asNumber(value: string | null): number | null {
  if (value === null || value.trim() === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function imageRegion(annotation: ReviewAnnotationRead): NormalizedRegion | null {
  const x = asNumber(annotation.x);
  const y = asNumber(annotation.y);
  const width = asNumber(annotation.width);
  const height = asNumber(annotation.height);
  if (x === null || y === null || width === null || height === null) return null;
  return { x, y, width, height };
}

const ANNOTATION_SEVERITY_LABEL: Record<string, string> = {
  note: "提示",
  warning: "警告",
  blocker: "阻断",
};

function videoAnnotation(annotation: ReviewAnnotationRead): VideoAnnotation | null {
  const start = asNumber(annotation.time_start);
  if (start === null) return null;
  return {
    id: annotation.id,
    startSeconds: start,
    endSeconds: asNumber(annotation.time_end),
    note: annotation.note,
  };
}

/** Canonical review surface over the existing Shot/ReviewAnnotation facts. */
export function ReviewWorkspace(props: ReviewWorkspaceProps) {
  return (
    <ReviewWorkspaceSession
      key={JSON.stringify([props.projectId, props.targetSearch])}
      {...props}
    />
  );
}

function ReviewWorkspaceSession({ projectId, targetSearch = {}, origin }: ReviewWorkspaceProps) {
  // A shot-only link is navigation, never an exact Artifact selection.
  // Extra fields, even malformed, preserve strict fail-closed review semantics.
  const explicitTarget =
    Object.keys(targetSearch).some((key) => key !== "shotId") ||
    ("shotId" in targetSearch && !targetSearch.shotId);
  const target = parseReviewTarget(targetSearch);
  const queryClient = useQueryClient();
  const studio = useContext(StudioSelection);
  const showPreview = studio?.show;
  const showAttachment = studio?.showAttachment;
  const player = useRef<HTMLVideoElement>(null);
  const [selectedShotId, setSelectedShotId] = useState<string | null>(null);
  const [note, setNote] = useState("");
  const [repairOpen, setRepairOpen] = useState(false);
  const [repairSelection, setRepairSelection] = useState<RepairArtifactTarget | null>(null);
  const [evidenceTime, setEvidenceTime] = useState<number | null>(null);
  const shots = useQuery({
    // Share the workbench shot list cache instead of issuing a second request.
    queryKey: queryKeys.shot.list(projectId),
    queryFn: () => fetchProjectShots(projectId),
    enabled: Boolean(projectId),
    staleTime: 10_000,
  });
  const shotId = explicitTarget
    ? (target?.shotId ?? null)
    : (selectedShotId ?? targetSearch.shotId ?? shots.data?.[0]?.id ?? null);
  const currentShot = useRef(shotId);
  currentShot.current = shotId;
  useEffect(() => {
    setNote("");
    setRepairOpen(false);
    setRepairSelection(null);
    setEvidenceTime(target?.frameTimeMs === undefined ? null : Number(target.frameTimeMs) / 1000);
  }, [shotId, target?.frameTimeMs]);

  const workbench = useQuery({
    queryKey: queryKeys.shot.reviewWorkbench(projectId, shotId),
    queryFn: () => fetchShotWorkbench(projectId, shotId!),
    enabled: Boolean(projectId) && Boolean(shotId),
  });
  const annotations = useQuery({
    queryKey: queryKeys.review.annotations(projectId, shotId),
    queryFn: () => fetchReviewAnnotations(projectId, shotId!),
    enabled: Boolean(projectId) && Boolean(shotId),
  });
  const addAnnotation = useMutation({
    mutationFn: (input: Parameters<typeof createReviewAnnotation>[2] & { shotId: string }) => {
      const { shotId: targetShotId, ...body } = input;
      return createReviewAnnotation(projectId, targetShotId, body);
    },
    retry: false,
    onSuccess: (saved) => {
      if (saved.shot_id === currentShot.current) setNote("");
      void queryClient.invalidateQueries({
        queryKey: queryKeys.review.annotations(projectId, saved.shot_id),
      });
    },
  });

  const decideAnnotation = useMutation({
    mutationFn: ({ annotationId, status }: { annotationId: string; status: "open" | "resolved" }) =>
      decideReviewAnnotation(projectId, shotId!, annotationId, status),
    retry: false,
    onSuccess: () => {
      void queryClient.invalidateQueries({
        queryKey: queryKeys.review.annotations(projectId, shotId),
      });
    },
  });

  const shot = workbench.data?.shot ?? null;
  const repair = useQuery({
    queryKey: queryKeys.review.targetRepair(projectId, target?.shotId, target?.repairRequestId),
    queryFn: () => readRepair(projectId, target!.shotId, target!.repairRequestId!),
    enabled: Boolean(target?.repairRequestId),
  });
  const candidateStage = target?.stage === "formal_keyframe" ? "image_keyframe" : "video";
  const candidates = parseShotCandidates(workbench.data?.candidates).filter(
    isConfirmableShotCandidate,
  );
  const alternatives = candidates.filter(
    (item) =>
      item.artifactId !==
      (item.stage === "image_keyframe"
        ? shot?.formal_keyframe_artifact_id
        : shot?.formal_video_artifact_id),
  );
  const matchesCandidate =
    target &&
    candidates.some(
      (item) => item.artifactId === target.artifactId && item.stage === candidateStage,
    );
  const matchesFormal =
    target &&
    (target.stage === "formal_keyframe"
      ? shot?.formal_keyframe_artifact_id
      : shot?.formal_video_artifact_id) === target.artifactId;
  const repairStep = repair.data?.steps.find((step) => step.id === target?.repairStepId);
  const matchesRepair =
    !target?.repairRequestId ||
    (repair.data?.shot_id === target.shotId &&
      repairStep?.result_artifact_id === target.artifactId &&
      repairStep.stage ===
        (candidateStage === "image_keyframe" ? "keyframe_regenerate" : "video_rerun"));
  const targetValid = Boolean(
    target && shot?.id === target.shotId && (matchesCandidate || matchesFormal) && matchesRepair,
  );
  const keyframeId = explicitTarget
    ? targetValid && target?.stage === "formal_keyframe"
      ? target.artifactId
      : null
    : shot?.formal_keyframe_artifact_id;
  const videoId = explicitTarget
    ? targetValid && target?.stage === "formal_video"
      ? target.artifactId
      : null
    : shot?.formal_video_artifact_id;
  const previewId = videoId ?? keyframeId;
  const activeMedia = candidates.find((candidate) => candidate.artifactId === previewId);
  const previewHash = candidates.find(
    (candidate) => candidate.artifactId === previewId,
  )?.contentHash;
  const repairTarget =
    targetValid && target && shot
      ? {
          artifact_id: target.artifactId,
          stage: target.stage,
          expected_shot_version: shot.version,
          ...(previewHash ? { artifact_hash: previewHash } : {}),
        }
      : undefined;
  const planTarget = repairSelection ?? repairTarget;
  function rejectedActions(artifactId: string, stage: ReviewTarget["stage"]) {
    if (!shot) return undefined;
    const video = stage === "formal_video";
    const activeShot = shot;
    return (
      <RejectedArtifactNextSteps
        projectId={projectId}
        shotId={activeShot.id}
        stage={stage}
        rejectedId={artifactId}
        formalId={
          video ? activeShot.formal_video_artifact_id : activeShot.formal_keyframe_artifact_id
        }
        candidates={candidates}
        origin={origin}
        onPlanRepair={() => {
          const hash = candidates.find(
            (candidate) => candidate.artifactId === artifactId,
          )?.contentHash;
          setRepairSelection({
            artifact_id: artifactId,
            stage,
            expected_shot_version: activeShot.version,
            ...(hash ? { artifact_hash: hash } : {}),
          });
          setRepairOpen(true);
        }}
      />
    );
  }

  function attachReviewFrames(hash: string, times: (number | null)[]) {
    if (!showAttachment || !shot || !previewId || !/^[0-9a-f]{64}$/.test(hash)) return;
    showAttachment({
      label: "本次审片的取样画面",
      frameReview: {
        shotId: shot.id,
        shotVersion: shot.version,
        parts: times.map((time) => ({
          kind: "artifact",
          artifact_id: previewId,
          expected_content_hash: hash,
          transform: { max_edge: 560, frame_time_ms: time },
        })),
      },
    });
  }
  const previewIsVideo = Boolean(videoId);
  const previewShotId = shot?.id;
  useEffect(() => {
    showPreview?.(
      previewId && previewShotId
        ? {
            id: previewId,
            shotId: previewShotId,
            url: artifactContentUrl(projectId, previewId),
            video: previewIsVideo,
            contentHash: previewHash,
            player,
          }
        : null,
    );
    return () => showPreview?.(null);
  }, [showPreview, projectId, previewId, previewShotId, previewIsVideo, previewHash]);
  const rows = (annotations.data ?? []).filter(
    (row) => !explicitTarget || row.artifact_id === target?.artifactId,
  );
  const regions = rows
    .filter(
      (annotation) =>
        annotation.target_kind === "image_region" && annotation.artifact_id === keyframeId,
    )
    .map(imageRegion)
    .filter((region): region is NormalizedRegion => region !== null);
  const videoRows = rows
    .filter(
      (annotation) => annotation.target_kind === "video_time" && annotation.artifact_id === videoId,
    )
    .map(videoAnnotation)
    .filter((annotation): annotation is VideoAnnotation => annotation !== null);
  const durationSeconds = Number(shot?.duration_seconds ?? 0);

  if (
    !explicitTarget &&
    targetSearch.shotId &&
    shots.isSuccess &&
    !(shots.data ?? []).some((item) => item.id === targetSearch.shotId) &&
    !selectedShotId
  ) {
    return <div role="alert">无法定位此镜头：它不在当前项目中，请返回审片列表选择。</div>;
  }
  if (
    explicitTarget &&
    (!target ||
      workbench.isError ||
      repair.isError ||
      (workbench.isSuccess && (!target.repairRequestId || repair.isSuccess) && !targetValid))
  ) {
    return (
      <div role="alert">
        无法审查指定结果：目标不存在、不属于当前镜头或与修复步骤不匹配。不会改为显示正式版本。
      </div>
    );
  }
  if (explicitTarget && !targetValid) return <p role="status">正在核对指定审查结果…</p>;

  return (
    <div className="qc-project-page review-workbench" data-testid="review-workspace">
      <PageHeader
        title="审片确认"
        actions={
          shot && (
            <ActionLink
              tone="default"
              to="/projects/$projectId"
              params={{ projectId }}
              search={{ sceneId: shot.scene_id, shotId: shot.id, focus: undefined }}
            >
              返回此镜头选择正式版本
            </ActionLink>
          )
        }
      />

      {shots.isError && (
        <Alert
          role="note"
          type="error"
          showIcon
          description={<>无法读取镜头：{String(shots.error)}</>}
        />
      )}
      <Field layout="inline" className="review-shot-selector">
        当前镜头
        <Select
          aria-label="当前镜头"
          disabled={explicitTarget}
          value={shotId ?? ""}
          onChange={(event) => setSelectedShotId(event || null)}
        >
          {(shots.data ?? []).map((item) => (
            <option key={item.id} value={item.id}>
              #{item.shot_number} {item.visual_description || "未命名镜头"}
            </option>
          ))}
        </Select>
      </Field>
      {shots.isPending || (shotId && workbench.isPending) ? (
        <p role="status" data-testid="review-media-loading">
          正在读取当前镜头的素材与审查状态…
        </p>
      ) : shots.isError || workbench.isError ? (
        <div role="alert">
          当前镜头素材读取失败，不代表素材缺失。
          <Button onClick={() => void (shots.isError ? shots.refetch() : workbench.refetch())}>
            重新读取素材
          </Button>
        </div>
      ) : !shot ? (
        <p>当前没有可审查的镜头。</p>
      ) : (
        <>
          <Field layout="inline" className="review-note-field">
            批注说明
            <Input
              aria-label="批注说明"
              value={note}
              onChange={(event) => setNote(event.target.value)}
              placeholder="说明需要检查的内容"
            />
          </Field>

          {(!explicitTarget || videoId) && (
            <section className="review-media">
              <h2>视频时间线</h2>
              {shot && videoId ? (
                <>
                  <VideoReviewTimeline
                    key={`${shot.id}:${videoId}`}
                    videoUrl={artifactContentUrl(projectId, videoId)}
                    previewPlayer={player}
                    seekToSeconds={evidenceTime}
                    mediaLabel={explicitTarget ? "指定视频" : "正式视频"}
                    durationSeconds={durationSeconds}
                    annotations={videoRows}
                    note={note}
                    pending={addAnnotation.isPending}
                    onAddAnnotation={async (startSeconds, endSeconds) => {
                      if (!shotId || !note.trim() || addAnnotation.isPending) return;
                      await addAnnotation.mutateAsync({
                        shotId,
                        artifact_id: videoId,
                        target_kind: "video_time",
                        note: note.trim(),
                        time_start: String(startSeconds),
                        time_end: endSeconds === null ? null : String(endSeconds),
                      });
                    }}
                  />
                  <Disclosure title="视频抽帧证据" compact lazy>
                    <ReviewEvidenceStrip
                      projectId={projectId}
                      shotId={shot.id}
                      artifactId={videoId}
                      reviewKind="video_drift"
                      stage="formal_video"
                      onSelectTime={setEvidenceTime}
                      onFrameReview={showAttachment ? attachReviewFrames : undefined}
                    />
                  </Disclosure>
                </>
              ) : (
                <p className="muted">尚未选择正式视频，当前没有可供时间批注的正式产物。</p>
              )}
            </section>
          )}
          {shot && keyframeId ? (
            <section className="review-media">
              <h2>关键帧</h2>
              <MediaReviewCanvas
                imageUrl={artifactContentUrl(projectId, keyframeId)}
                regions={regions}
                mode="region"
                onAddRegion={(region) => {
                  if (!shotId || !note.trim() || addAnnotation.isPending) return;
                  addAnnotation.mutate({
                    shotId,
                    note: note.trim(),
                    artifact_id: keyframeId,
                    target_kind: "image_region",
                    x: String(region.x),
                    y: String(region.y),
                    width: String(region.width),
                    height: String(region.height),
                  });
                }}
              />
            </section>
          ) : !explicitTarget ? (
            <p className="muted">尚未选择正式关键帧，当前没有可供图片批注的正式产物。</p>
          ) : null}

          {previewHash && showAttachment && previewId && (
            <Button
              type="button"
              onClick={() => {
                const videoTime = player.current?.currentTime;
                if (previewIsVideo && (videoTime === undefined || !Number.isFinite(videoTime)))
                  return;
                attachReviewFrames(previewHash, [
                  previewIsVideo && videoTime !== undefined ? Math.floor(videoTime * 1000) : null,
                ]);
              }}
            >
              附上当前画面问导演
            </Button>
          )}
          <section className="review-decisions">
            <SectionHeader title="审片结论" />
            {shot && keyframeId ? (
              <HumanReviewDecisionPanel
                projectId={projectId}
                shotId={shot.id}
                artifactId={keyframeId}
                reviewKind="identity"
                stage="formal_keyframe"
                shotVersion={shot.version}
                title="关键帧身份审查"
                rejectionActions={rejectedActions(keyframeId, "formal_keyframe")}
              />
            ) : !explicitTarget ? (
              <p className="muted" data-testid="review-keyframe-missing">
                尚未选择正式关键帧，暂时没有可判断的素材。
              </p>
            ) : null}
            {shot && videoId && (
              <HumanReviewDecisionPanel
                projectId={projectId}
                shotId={shot.id}
                artifactId={videoId}
                reviewKind="video_drift"
                stage="formal_video"
                shotVersion={shot.version}
                title="视频漂移审查"
                rejectionActions={rejectedActions(videoId, "formal_video")}
              />
            )}
          </section>

          {activeMedia && (
            <CompareCandidates
              key={projectId + ":" + shotId + ":" + activeMedia.artifactId}
              projectId={projectId}
              current={activeMedia}
              alternatives={candidates.filter(
                (item) =>
                  item.artifactId !== activeMedia.artifactId && item.stage === activeMedia.stage,
              )}
            />
          )}
          {!explicitTarget && alternatives.length > 0 && (
            <section aria-label="可选择的审片候选">
              <SectionHeader title="候选素材" />
              <div className="review-candidate-strip">
                {alternatives.map((candidate, index) => (
                  <ActionLink
                    key={candidate.artifactId}
                    tone="default"
                    className="review-candidate-link"
                    to="/projects/$projectId"
                    params={{ projectId }}
                    search={{
                      tool: "review",
                      ...origin,
                      shotId: shot.id,
                      artifactId: candidate.artifactId,
                      stage: candidate.stage === "video" ? "formal_video" : "formal_keyframe",
                      reviewKind: candidate.stage === "video" ? "video_drift" : "identity",
                    }}
                  >
                    <StudioMediaThumbnail
                      url={artifactContentUrl(projectId, candidate.artifactId)}
                      video={candidate.stage === "video"}
                    />
                    审查{candidate.stage === "video" ? "视频" : "关键帧"}候选 {index + 1}
                  </ActionLink>
                ))}
              </div>
            </section>
          )}
          <section className="review-repair">
            <h2>修复</h2>
            <Button
              type="button"
              data-testid="review-open-repair"
              onClick={() => {
                setRepairSelection(null);
                setRepairOpen((open) => !open);
              }}
              disabled={!shotId || (explicitTarget && !repairTarget)}
            >
              {repairOpen ? "收起修复计划" : "创建修复计划"}
            </Button>
            {repairOpen && shotId && (!explicitTarget || planTarget) && (
              <RepairPlanPanel
                projectId={projectId}
                shotId={shotId}
                target={planTarget}
                linkedRepairId={target?.repairRequestId}
                onClose={() => setRepairOpen(false)}
              />
            )}
          </section>

          <section data-testid="review-annotation-list">
            <h2>批注清单</h2>
            <p className="muted">解决批注不修改正式版本，也不放行生产。</p>
            {annotations.isError ? (
              <Alert
                type="error"
                description="无法读取批注。"
                action={<Button onClick={() => void annotations.refetch()}>重试读取批注</Button>}
              />
            ) : annotations.isLoading ? (
              <p className="muted" role="status">
                正在读取批注…
              </p>
            ) : rows.length === 0 ? (
              <p className="muted" data-testid="review-annotation-empty">
                当前镜头还没有批注。
              </p>
            ) : (
              <ul className="dense">
                {rows.map((row) => {
                  const resolved = row.status === "resolved";
                  return (
                    <li key={row.id} data-testid="review-annotation-row">
                      <div>
                        <strong>{row.note}</strong>
                        <small>
                          {ANNOTATION_SEVERITY_LABEL[row.severity] ?? row.severity} ·{" "}
                          {resolved ? "已解决" : "待处理"}
                          {row.target_kind === "video_time" && row.time_start !== null
                            ? ` · ${row.time_start}s${row.time_end ? `–${row.time_end}s` : ""}`
                            : ""}
                        </small>
                      </div>
                      <Button
                        type="button"
                        data-testid="review-annotation-decision"
                        disabled={decideAnnotation.isPending}
                        onClick={() =>
                          decideAnnotation.mutate({
                            annotationId: row.id,
                            status: resolved ? "open" : "resolved",
                          })
                        }
                      >
                        {resolved ? "重新打开" : "标记为已解决"}
                      </Button>
                    </li>
                  );
                })}
              </ul>
            )}
            {decideAnnotation.isError && (
              <Alert
                role="note"
                type="error"
                showIcon
                description={<>批注状态更新失败：{String(decideAnnotation.error)}</>}
              />
            )}
          </section>
        </>
      )}
      {addAnnotation.isError && addAnnotation.variables?.shotId === shotId && (
        <Alert
          role="note"
          type="error"
          showIcon
          description={<>批注保存失败：{String(addAnnotation.error)}</>}
        />
      )}
    </div>
  );
}
