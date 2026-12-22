import { Button, ExternalLink } from "../../components/ui";
import { projectWorkspaceHref } from "../../lib/workspaceRoutes";
import type { ShotCandidate } from "../shots/shotCandidates";
import { reviewTargetHref, type ReviewOrigin, type ReviewTarget } from "./reviewTarget";

export function RejectedArtifactNextSteps({
  projectId,
  shotId,
  stage,
  rejectedId,
  formalId,
  candidates,
  origin,
  onPlanRepair,
}: {
  projectId: string;
  shotId: string;
  stage: ReviewTarget["stage"];
  rejectedId: string;
  formalId?: string | null;
  candidates: ShotCandidate[];
  origin?: ReviewOrigin;
  onPlanRepair: () => void;
}) {
  const video = stage === "formal_video";
  const alternatives = candidates.filter(
    (item) =>
      item.artifactId !== rejectedId &&
      item.stage === (video ? "video" : "image_keyframe") &&
      item.reviewDecision !== "rejected",
  );
  const retained = alternatives.find((item) => item.artifactId === formalId && item.reviewAllowed);
  const other = alternatives
    .filter((item) => item.artifactId !== retained?.artifactId)
    .sort((first, second) => Number(second.reviewAllowed) - Number(first.reviewAllowed))
    .slice(0, 2);
  const reviewLink = (artifactId: string) =>
    reviewTargetHref(
      projectId,
      { shotId, artifactId, stage, reviewKind: video ? "video_drift" : "identity" },
      origin,
    );

  return (
    <section aria-label="驳回后的处理方式">
      {retained && (
        <p>
          可以保留已通过的正式版本。{" "}
          <ExternalLink type="link" href={reviewLink(retained.artifactId)}>
            查看保留的正式版本
          </ExternalLink>
          {video && (
            <>
              {" "}
              如果只需改时长或字幕，可在已通过的版本上{" "}
              <ExternalLink
                type="link"
                href={projectWorkspaceHref(projectId, { tool: "editing", shotId })}
              >
                打开剪辑
              </ExternalLink>
              。
            </>
          )}
        </p>
      )}
      {other.length > 0 && (
        <p>
          也可以查看已有替代素材；换用时仍需独立审片并显式采用。{" "}
          {other.map((item, index) => (
            <ExternalLink type="link" key={item.artifactId} href={reviewLink(item.artifactId)}>
              查看替代候选 {index + 1}
            </ExternalLink>
          ))}
        </p>
      )}
      <p>如需重生成，可先查看修复范围和预算。新结果仍需单独审片，不会自动采用。</p>
      <Button type="button" onClick={onPlanRepair}>
        用此驳回理由规划修复
      </Button>
    </section>
  );
}
