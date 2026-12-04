import { memo, useCallback, useLayoutEffect, useRef } from "react";

import { Button, NoClickWave } from "../../components/ui";
import { artifactContentUrl } from "../../lib/api";
import { nodeRunStatusKind } from "../../lib/runLabels";
import { shotStatusLabel, shotTypeLabel } from "../../lib/shotLabels";
import type { ShotLite } from "./api";

type TimelineShot = Pick<
  ShotLite,
  "id" | "shot_number" | "shot_type" | "duration_seconds" | "status"
> &
  Partial<Pick<ShotLite, "formal_keyframe_artifact_id" | "formal_video_artifact_id">>;

type ShotStripProps = {
  projectId?: string;
  shots: TimelineShot[];
  selectedShotId: string | null;
  onSelectShot: (shotId: string) => void;
  label?: string;
  showProgress?: boolean;
  traceByShot?: Record<string, unknown[]>;
  /**
   * V2 Canvas-first (UI-1): compact (default) is a navigation strip —
   * thumbnail, number, shot type only. Expanded adds duration and
   * formal/warning status rows.
   */
  expanded?: boolean;
  onToggleExpanded?: () => void;
};

function hasTraceRisk(trace: unknown[]): boolean {
  return trace.some((value) => {
    if (typeof value !== "object" || value === null || Array.isArray(value)) return false;
    const row = value as Record<string, unknown>;
    const status = typeof row.status === "string" ? row.status.toLowerCase() : "";
    const kind = nodeRunStatusKind(status);
    return Boolean(row.error_code) || kind === "failed" || kind === "unknown_submission";
  });
}

function durationLabel(value: ShotLite["duration_seconds"]): string {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? `${parsed}s` : `${value || "—"}s`;
}

const ShotStripCard = memo(function ShotStripCard({
  projectId,
  shot,
  selected,
  risk,
  expanded,
  showProgress,
  onSelectShot,
}: {
  projectId?: string;
  shot: TimelineShot;
  selected: boolean;
  risk: boolean;
  expanded: boolean;
  showProgress: boolean;
  onSelectShot: (shotId: string) => void;
}) {
  return (
    <li>
      <Button
        type="button"
        className={selected ? "active" : undefined}
        aria-current={selected ? "true" : undefined}
        aria-pressed={selected}
        aria-label={`第${shot.shot_number}镜 ${shotTypeLabel(shot.shot_type)} ${durationLabel(shot.duration_seconds)}`}
        onClick={() => onSelectShot(shot.id)}
        data-testid={`shot-strip-card-${shot.id}`}
      >
        <span className="qc-shot-strip-thumb" data-testid={`shot-strip-thumb-${shot.id}`}>
          {projectId && shot.formal_keyframe_artifact_id ? (
            <img
              src={artifactContentUrl(projectId, shot.formal_keyframe_artifact_id)}
              alt={`#${shot.shot_number} 正式关键帧`}
              loading="lazy"
            />
          ) : (
            <span aria-hidden="true">镜{String(shot.shot_number).padStart(2, "0")}</span>
          )}
        </span>
        <span className="qc-shot-strip-copy">
          <strong>#{shot.shot_number}</strong>
          <span>{shotTypeLabel(shot.shot_type)}</span>
          {expanded && <small>{durationLabel(shot.duration_seconds)}</small>}
        </span>
        {showProgress && (
          <small className="qc-shot-strip-progress">{shotStatusLabel(shot.status)}</small>
        )}
        {expanded && (
          <span className="qc-shot-strip-status" aria-label="正式状态">
            <em className={shot.formal_keyframe_artifact_id ? "ready" : undefined}>
              关键帧 {shot.formal_keyframe_artifact_id ? "已确认" : "待确认"}
            </em>
            <em className={shot.formal_video_artifact_id ? "ready" : undefined}>
              视频 {shot.formal_video_artifact_id ? "已确认" : "待确认"}
            </em>
            {risk && <em className="risk">生产失败风险</em>}
          </span>
        )}
      </Button>
    </li>
  );
});

/** Horizontal storyboard strip for the supplied sequence. */
export function ShotStrip({
  projectId,
  shots,
  selectedShotId,
  onSelectShot,
  traceByShot = {},
  label,
  showProgress = false,
  expanded = false,
  onToggleExpanded,
}: ShotStripProps) {
  const onSelect = useRef(onSelectShot);
  useLayoutEffect(() => {
    onSelect.current = onSelectShot;
  }, [onSelectShot]);
  // Unchanged cards keep their render while clicks honor the latest draft guard.
  const selectShot = useCallback((shotId: string) => onSelect.current(shotId), []);
  return (
    <section
      className={`qc-shot-strip-panel${expanded ? " is-expanded" : " is-compact"}`}
      data-testid="shot-strip-panel"
      data-expanded={expanded ? "true" : "false"}
      aria-label={label ?? "镜头时间条"}
    >
      <header className="qc-shot-strip-header">
        <div>
          <span className="director-stage-kicker">分镜</span>
          <strong>{label ?? "场景镜头"}</strong>
        </div>
        <span>{shots.length} 镜</span>
        {onToggleExpanded && (
          <Button
            type="button"
            className="qc-shot-strip-toggle"
            data-testid="shot-strip-toggle"
            aria-expanded={expanded}
            onClick={onToggleExpanded}
          >
            {expanded ? "收起" : "展开详情"}
          </Button>
        )}
      </header>
      <NoClickWave>
        <ol
          className="qc-shot-strip"
          data-testid="shot-strip"
          data-layout="bottom-horizontal"
          data-selected-shot-id={selectedShotId ?? undefined}
          aria-label="镜头序列"
        >
          {shots.map((shot) => (
            <ShotStripCard
              key={shot.id}
              projectId={projectId}
              shot={shot}
              selected={shot.id === selectedShotId}
              risk={hasTraceRisk(traceByShot[shot.id] ?? [])}
              expanded={expanded}
              showProgress={showProgress}
              onSelectShot={selectShot}
            />
          ))}
        </ol>
      </NoClickWave>
    </section>
  );
}
