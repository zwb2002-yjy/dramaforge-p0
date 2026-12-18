import { Button, Alert } from "../../components/ui";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { queryKeys } from "../../lib/queryKeys";
import {
  createReviewEvidence,
  fetchReviewSummary,
  type ReviewDecisionKind,
  type ReviewStage,
} from "./reviewDecisionApi";

export function ReviewEvidenceStrip({
  projectId,
  shotId,
  artifactId,
  reviewKind,
  stage,
  onSelectTime,
  onFrameReview,
}: {
  projectId: string;
  shotId: string;
  artifactId: string;
  reviewKind: ReviewDecisionKind;
  stage: ReviewStage;
  onSelectTime?: (seconds: number) => void;
  onFrameReview?: (hash: string, times: number[]) => void;
}) {
  const queryClient = useQueryClient();
  const regenerate = useMutation({
    mutationFn: () =>
      createReviewEvidence(projectId, shotId, { artifact_id: artifactId, stage, force: true }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({
        queryKey: queryKeys.review.summary(projectId, shotId, artifactId, reviewKind, stage),
      });
    },
  });
  const summary = useQuery({
    queryKey: queryKeys.review.summary(projectId, shotId, artifactId, reviewKind, stage),
    queryFn: () => fetchReviewSummary(projectId, shotId, artifactId, reviewKind, stage),
    enabled: Boolean(projectId) && Boolean(shotId) && Boolean(artifactId),
    refetchInterval: (query) =>
      regenerate.isSuccess && !(query.state.data?.evidence?.frames?.length ?? 0) ? 3000 : false,
  });
  const frames = [...(summary.data?.evidence?.frames ?? [])].sort(
    (left, right) => left.timestamp_seconds - right.timestamp_seconds,
  );
  const source = summary.data?.evidence;
  const reviewHash =
    source?.source_artifact_id === artifactId &&
    /^[0-9a-f]{64}$/.test(source.source_content_hash ?? "")
      ? source.source_content_hash
      : null;
  const reviewTimes = [
    ...new Set(
      ["start", "mid", "end", "scene_change_1", "scene_change_2"]
        .flatMap((role) =>
          frames
            .filter((frame) => frame.role === role && frame.delivery_path)
            .map((frame) => Math.round(frame.timestamp_seconds * 1000)),
        )
        .filter((time) => Number.isSafeInteger(time) && time >= 0),
    ),
  ]
    .slice(0, 4)
    .sort((left, right) => left - right);
  if (summary.isLoading)
    return (
      <p className="muted" role="status">
        正在读取自动抽帧检查结果…
      </p>
    );
  if (summary.isError)
    return (
      <Alert
        role="alert"
        type="error"
        showIcon
        description={<>无法读取自动抽帧检查结果；仍可直接播放视频审片。</>}
      />
    );
  if (frames.length === 0) {
    return (
      <div data-testid="review-evidence-empty">
        <p className="muted" role="status">
          暂无自动抽帧检查结果，可直接播放视频进行人工审片。
        </p>
        {stage === "formal_video" && (
          <Button type="button" disabled={regenerate.isPending} onClick={() => regenerate.mutate()}>
            {regenerate.isPending ? "正在重新抽取首中尾帧…" : "重新抽取首帧、中帧、尾帧"}
          </Button>
        )}
        {regenerate.isError && <p role="alert">重新抽帧失败：{String(regenerate.error)}</p>}
      </div>
    );
  }
  return (
    <section
      className="director-frame-evidence"
      data-testid="review-evidence-strip"
      aria-label="视频证据"
    >
      <header>
        <strong>视频证据</strong>
        <span>{summary.data?.evidence?.sampling_version ?? "未标注采样版本"}</span>
      </header>
      <p className="muted">
        这里只展示抽样画面。其余画面、音频和字幕未在此处检查；抽帧不代表内容审片通过。
      </p>
      {!!reviewTimes.length && reviewHash && onFrameReview && (
        <Button type="button" onClick={() => onFrameReview(reviewHash, reviewTimes)}>
          附上取样画面问导演
        </Button>
      )}
      <div>
        {frames.map((frame) => (
          <figure key={frame.sample_id} data-testid={`review-evidence-${frame.sample_id}`}>
            {frame.delivery_path ? (
              <Button
                type="button"
                onClick={() => onSelectTime?.(frame.timestamp_seconds)}
                aria-label={`定位${frame.role} ${frame.timestamp_seconds}秒`}
              >
                <img src={frame.delivery_path} alt={`${frame.role}帧`} />
              </Button>
            ) : (
              <div className="muted">证据不可用</div>
            )}
            <figcaption>
              {frame.role} · {frame.timestamp_seconds.toFixed(3)}s
            </figcaption>
          </figure>
        ))}
      </div>
    </section>
  );
}
