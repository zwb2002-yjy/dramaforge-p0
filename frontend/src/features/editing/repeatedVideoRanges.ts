import type { TimelinePreviewRead } from "./api";

type PreviewClip = TimelinePreviewRead["clips"][number];
type VideoUse = {
  clipId: string;
  order: number;
  sourceInMs: number;
  sourceOutMs: number;
  timelineStartMs: number;
  durationMs: number;
};
export type RepeatedRangeLocation = { clipId: string; timelineMs: number };
type RepeatedRange = {
  sourceInMs: number;
  sourceOutMs: number;
  locations: [RepeatedRangeLocation, RepeatedRangeLocation];
};

function at(use: VideoUse, sourceMs: number): RepeatedRangeLocation {
  return {
    clipId: use.clipId,
    timelineMs:
      use.timelineStartMs +
      Math.floor(
        ((sourceMs - use.sourceInMs) / (use.sourceOutMs - use.sourceInMs)) * use.durationMs,
      ),
  };
}

/** One demonstrable overlap per reuse, rather than enumerating every pair. */
export function repeatedVideoRanges(clips: PreviewClip[]): RepeatedRange[] {
  const byVideo = new Map<string, VideoUse[]>();
  clips.forEach((clip, order) => {
    const {
      clip_id: clipId,
      video_artifact_id: video,
      source_in_ms: sourceInMs,
      source_out_ms: sourceOutMs,
      start_ms: timelineStartMs,
      duration_ms: durationMs,
    } = clip;
    if (
      !clipId ||
      !video ||
      clip.video_public_ref ||
      clip.visual_media_kind !== "video" ||
      ![sourceInMs, sourceOutMs, timelineStartMs, durationMs].every(Number.isSafeInteger) ||
      sourceInMs < 0 ||
      sourceOutMs <= sourceInMs ||
      timelineStartMs < 0 ||
      durationMs <= 0
    )
      return;

    const use = { clipId, order, sourceInMs, sourceOutMs, timelineStartMs, durationMs };
    const uses = byVideo.get(video);
    if (uses) uses.push(use);
    else byVideo.set(video, [use]);
  });

  const findings: Array<RepeatedRange & { later: number }> = [];
  for (const uses of byVideo.values()) {
    uses.sort((a, b) => a.sourceInMs - b.sourceInMs || a.order - b.order);
    let longest: VideoUse | undefined;
    for (const current of uses) {
      if (
        longest &&
        longest.clipId !== current.clipId &&
        current.sourceInMs < longest.sourceOutMs
      ) {
        const [first, second] =
          longest.order < current.order ? [longest, current] : [current, longest];
        findings.push({
          sourceInMs: current.sourceInMs,
          sourceOutMs: Math.min(longest.sourceOutMs, current.sourceOutMs),
          locations: [at(first, current.sourceInMs), at(second, current.sourceInMs)],
          later: second.order,
        });
      }
      if (!longest || current.sourceOutMs > longest.sourceOutMs) longest = current;
    }
  }
  return findings
    .sort((a, b) => a.later - b.later || a.sourceInMs - b.sourceInMs)
    .map(({ sourceInMs, sourceOutMs, locations }) => ({ sourceInMs, sourceOutMs, locations }));
}
