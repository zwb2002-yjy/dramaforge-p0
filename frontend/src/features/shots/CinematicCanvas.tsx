import { useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Aperture, CirclePause, TriangleAlert } from "lucide-react";
import { SetStudioMedia } from "../../components/workstation/StudioSelection";

import { artifactContentUrl } from "../../lib/api";
import { nodeRunExecutionStatusLabel, nodeRunStatusKind } from "../../lib/runLabels";
import type { ShotLite } from "./api";
import { parseShotCandidates, shotCandidateKey, type ShotCandidate } from "./shotCandidates";

type CinematicCanvasProps = {
  projectId: string;
  shot: ShotLite | null;
  /** Server-derived candidate envelope for the selected Shot. */
  candidates?: unknown[];
  /** A local-only CandidateTray selection to preview on the canvas. */
  selectedCandidate?: ShotCandidate | null;
  /** Alias useful to embedders that call the local selection a preview. */
  previewCandidate?: ShotCandidate | null;
  /** Optional uncontrolled setter for a host that renders its own tray. */
  onCandidateSelect?: (candidate: ShotCandidate) => void;
  /** Server-derived NodeRun summary for the selected Shot. */
  trace?: unknown[];
};

type TraceState = {
  status: string;
  errorCode: string | null;
  nodeKey: string | null;
};

function traceStateOf(value: unknown): TraceState | null {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return null;
  const row = value as Record<string, unknown>;
  if (typeof row.status !== "string" || row.status.length === 0) return null;
  return {
    status: row.status,
    errorCode: typeof row.error_code === "string" ? row.error_code : null,
    nodeKey: typeof row.node_key === "string" ? row.node_key : null,
  };
}

function latestTraceState(trace: unknown[]): TraceState | null {
  return trace.map(traceStateOf).find((state): state is TraceState => state !== null) ?? null;
}

/**
 * Stage-first central canvas. The canvas renders the work itself and keeps
 * all prompts, references, generation, and formal confirmation in sibling
 * operation surfaces.
 *
 * Preview order is intentionally explicit:
 * local CandidateTray selection → formal video → formal keyframe → an
 * unconfirmed server candidate → execution state / placeholder.
 */
export function CinematicCanvas({
  projectId,
  shot,
  candidates = [],
  selectedCandidate,
  previewCandidate,
  onCandidateSelect,
  trace = [],
}: CinematicCanvasProps) {
  const [localCandidate, setLocalCandidate] = useState<{
    scope: string;
    candidate: ShotCandidate;
  } | null>(null);
  const keyframeId = shot?.formal_keyframe_artifact_id ?? null;
  const videoId = shot?.formal_video_artifact_id ?? null;
  const shotId = shot?.id;
  const previewScope = `${shotId ?? ""}:${keyframeId ?? ""}:${videoId ?? ""}`;
  useEffect(() => {
    // Candidate previews are ephemeral UI state and never survive a Shot
    // switch or a formal-line refetch. The parent clears its controlled
    // selection at the same boundary.
    setLocalCandidate(null);
  }, [previewScope]);

  const parsedCandidates = useMemo(() => parseShotCandidates(candidates), [candidates]);
  const controlledCandidate = selectedCandidate ?? previewCandidate ?? null;
  const explicitCandidate =
    controlledCandidate ??
    (localCandidate?.scope === previewScope ? localCandidate.candidate : null);
  // A server candidate is only a fallback before the Shot has a formal
  // artifact. Once the formal line exists, list_formal_candidates may still
  // return the same successful Artifact; it must not hide the formal preview.
  const candidate = explicitCandidate ?? (!videoId && !keyframeId ? parsedCandidates[0] : null);
  const showPreview = useContext(SetStudioMedia);
  const player = useRef<HTMLVideoElement | null>(null);
  const playbackShot = useRef(shotId);
  const artifactId = candidate?.artifactId ?? videoId ?? keyframeId;
  const contentHash =
    candidate?.contentHash ??
    parsedCandidates.find((row) => row.artifactId === artifactId)?.contentHash;
  const isVideo = candidate ? candidate.artifactType === "video" : Boolean(videoId);
  useLayoutEffect(() => {
    if (playbackShot.current !== shotId && player.current) {
      if (!player.current.paused) player.current.pause();
      if (player.current.currentTime > 0) player.current.currentTime = 0;
    }
    playbackShot.current = shotId;
  }, [shotId]);
  useLayoutEffect(() => {
    showPreview?.(
      shotId && artifactId
        ? {
            id: artifactId,
            shotId,
            url: artifactContentUrl(projectId, artifactId),
            video: isVideo,
            contentHash,
            player,
          }
        : null,
    );
  }, [showPreview, projectId, shotId, artifactId, isVideo, contentHash]);
  useLayoutEffect(() => () => showPreview?.(null), [showPreview]);
  const latestTrace = latestTraceState(trace);
  const normalizedStatus = latestTrace?.status.toLowerCase() ?? "";
  const statusKind = nodeRunStatusKind(normalizedStatus, latestTrace?.errorCode);
  const isActive = statusKind === "active";
  const isFailed = statusKind === "failed" || statusKind === "unknown_submission";

  const selectCandidate = (next: ShotCandidate) => {
    if (selectedCandidate === undefined && previewCandidate === undefined) {
      setLocalCandidate({ scope: previewScope, candidate: next });
    }
    onCandidateSelect?.(next);
  };

  return (
    <div
      className="qc-cinematic-canvas"
      data-testid="cinematic-canvas"
      data-shot-id={shot?.id ?? undefined}
      data-preview-candidate={candidate ? shotCandidateKey(candidate) : undefined}
    >
      {!shot ? (
        <p className="qc-canvas-empty">从下方选择一个镜头。</p>
      ) : candidate ? (
        <div
          className="qc-canvas-media"
          data-testid="shot-candidate"
          onClick={() => selectCandidate(candidate)}
        >
          <span className="qc-canvas-state">
            {candidate.stage === "video" ? "视频候选" : "画面候选"}
          </span>
          {candidate.artifactType === "video" ? (
            <video
              ref={player}
              onPlay={(event) => {
                player.current = event.currentTarget;
              }}
              onSeeking={(event) => {
                player.current = event.currentTarget;
              }}
              controls
              preload="metadata"
              src={artifactContentUrl(projectId, candidate.artifactId)}
              data-testid={`shot-candidate-preview-${candidate.artifactId}`}
            />
          ) : (
            <img
              src={artifactContentUrl(projectId, candidate.artifactId)}
              alt={`镜头 ${shot.shot_number} 的关键帧候选`}
              data-testid={`shot-candidate-preview-${candidate.artifactId}`}
            />
          )}
          <small>未确认</small>
        </div>
      ) : videoId ? (
        <div className="qc-canvas-media" data-testid="shot-formal-output">
          <span className="qc-canvas-state">正式视频</span>
          <video
            ref={player}
            onPlay={(event) => {
              player.current = event.currentTarget;
            }}
            onSeeking={(event) => {
              player.current = event.currentTarget;
            }}
            controls
            preload="metadata"
            src={artifactContentUrl(projectId, videoId)}
            data-testid="shot-video-player"
          />
        </div>
      ) : keyframeId ? (
        <div className="qc-canvas-media" data-testid="shot-formal-output">
          <span className="qc-canvas-state">正式画面</span>
          <img
            src={artifactContentUrl(projectId, keyframeId)}
            alt={`#${shot.shot_number} 关键帧`}
            data-testid="shot-keyframe"
          />
        </div>
      ) : isActive || isFailed ? (
        <div className="qc-canvas-empty qc-canvas-status" data-testid="shot-execution-state">
          <span className="rs-render-frame" data-active={isActive} aria-hidden="true">
            {isActive ? (
              <Aperture size={36} />
            ) : normalizedStatus === "cancelled" || normalizedStatus === "canceled" ? (
              <CirclePause size={36} />
            ) : (
              <TriangleAlert size={36} />
            )}
          </span>
          <h3>镜头 {shot.shot_number}</h3>
          <p
            className="qc-canvas-hint"
            data-testid="shot-execution-status"
            data-status={normalizedStatus}
            role="status"
          >
            {nodeRunExecutionStatusLabel(normalizedStatus, latestTrace?.errorCode)}
          </p>
        </div>
      ) : (
        <div className="qc-canvas-empty" data-testid="shot-placeholder">
          <h3>镜头 {shot.shot_number}</h3>
          <p>{shot.visual_description || "还没有画面。"}</p>
          {latestTrace && (
            <p
              className="qc-canvas-hint"
              data-testid="shot-execution-status"
              data-status={normalizedStatus}
              role="status"
            >
              {nodeRunExecutionStatusLabel(normalizedStatus, latestTrace?.errorCode)}
            </p>
          )}
          <p className="qc-canvas-hint" data-testid="no-formal-result">
            还没有画面，在右侧点「生成画面」
          </p>
        </div>
      )}
    </div>
  );
}
