import type { FinalFilmRead } from "./api";
import type { SubtitleInterval } from "./srtToWebVtt";

export type DeliveredTrackReview = {
  recordKey: string;
  audioDurationsMs: (number | null)[] | null;
  filmDurationMs: number | null;
  subtitleHash: string | null;
  subtitleTargets: SubtitleInterval[] | null;
};

const SHA256 = /^[0-9a-f]{64}$/;

function record(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function measuredMilliseconds(value: unknown): number | null {
  const seconds =
    typeof value === "number"
      ? value
      : typeof value === "string" && /^\d+(?:\.\d+)?$/.test(value)
        ? Number(value)
        : NaN;
  const ms = Math.round(seconds * 1000);
  return Number.isSafeInteger(ms) && ms > 0 ? ms : null;
}

function hasSubtitleText(text: string): boolean {
  for (const char of text) {
    const code = char.charCodeAt(0);
    if ((code < 0x1c || code > 0x1f) && !/\p{White_Space}/u.test(char)) return true;
  }
  return false;
}

function readFrozenSubtitleTargets(
  film: FinalFilmRead,
  summary: Record<string, unknown> | null,
): SubtitleInterval[] | null {
  const timeMap = summary?.timeline_time_map;
  if (
    !film.timeline_hash ||
    !SHA256.test(film.timeline_hash) ||
    !Number.isSafeInteger(film.timeline_version) ||
    film.timeline_version < 1 ||
    summary?.timeline_renderer !== "ffmpeg-v2" ||
    summary.subtitle_cue_count !== film.subtitle_cue_count ||
    film.subtitle_cue_count < 1 ||
    !Array.isArray(timeMap) ||
    timeMap.length !== film.timeline_clip_count ||
    film.formal_references.length !== timeMap.length
  ) {
    return null;
  }

  // This is the same export's frozen per-clip subtitle value, not today's Shot
  // dialogue or the current EditSession. Mirror the renderer's whitespace rule.
  const hasSubtitle = new Map<string, boolean>();
  for (const reference of film.formal_references) {
    const clip = record(reference);
    const id = clip?.clip_id;
    const text = record(clip?.timeline_edit)?.subtitle;
    if (typeof id !== "string" || !id || hasSubtitle.has(id) || typeof text !== "string") {
      return null;
    }
    hasSubtitle.set(id, hasSubtitleText(text));
  }

  const targets: SubtitleInterval[] = [];
  for (const entry of timeMap) {
    const clip = record(entry);
    const id = clip?.clip_id;
    const start = clip?.start_ms;
    const end = clip?.end_ms;
    if (
      typeof id !== "string" ||
      !hasSubtitle.has(id) ||
      typeof start !== "number" ||
      typeof end !== "number" ||
      !Number.isSafeInteger(start) ||
      !Number.isSafeInteger(end) ||
      start < 0 ||
      end <= start
    ) {
      return null;
    }
    if (hasSubtitle.get(id)) targets.push({ startMs: start, endMs: end });
    hasSubtitle.delete(id);
  }
  return targets.length === film.subtitle_cue_count ? targets : null;
}

export function readDeliveredTrackReview(
  projectId: string,
  film: FinalFilmRead,
): DeliveredTrackReview {
  const summary = record(film.render_summary);
  const fromDelivery =
    film.project_id === projectId &&
    film.status === "completed" &&
    film.mime_type === "video/mp4" &&
    film.storage_state === "available" &&
    SHA256.test(film.content_hash) &&
    summary?.test_render !== true;
  const probe = fromDelivery ? record(film.ffprobe) : null;
  const format = record(probe?.format);
  const containerIsMp4 =
    typeof format?.format_name === "string" && format.format_name.split(",").includes("mp4");
  const streams = containerIsMp4 && Array.isArray(probe?.streams) ? probe.streams.map(record) : [];
  const streamTypesKnown =
    streams.some((stream) => stream?.codec_type === "video") &&
    streams.every((stream) => typeof stream?.codec_type === "string");
  const duration = containerIsMp4 ? measuredMilliseconds(format?.duration) : null;
  const savedDuration = measuredMilliseconds(film.duration_seconds);
  return {
    recordKey: JSON.stringify([
      film.export_id,
      film.timeline_version,
      film.timeline_hash,
      film.content_hash,
      film.subtitle_content_hash,
    ]),
    audioDurationsMs: streamTypesKnown
      ? streams
          .filter((stream) => stream?.codec_type === "audio")
          .map((stream) => measuredMilliseconds(stream?.duration))
      : null,
    filmDurationMs:
      duration !== null && savedDuration !== null && Math.abs(duration - savedDuration) <= 1
        ? duration
        : null,
    subtitleHash:
      fromDelivery &&
      film.subtitle_artifact_id &&
      film.subtitle_content_hash &&
      SHA256.test(film.subtitle_content_hash)
        ? film.subtitle_content_hash
        : null,
    subtitleTargets: fromDelivery ? readFrozenSubtitleTargets(film, summary) : null,
  };
}

export async function matchesDeliveredSubtitle(
  bytes: ArrayBuffer,
  expectedHash: string,
): Promise<boolean> {
  if (!globalThis.crypto?.subtle) return false;
  try {
    const digest = new Uint8Array(await globalThis.crypto.subtle.digest("SHA-256", bytes));
    return (
      Array.from(digest, (byte) => byte.toString(16).padStart(2, "0")).join("") === expectedHash
    );
  } catch {
    return false;
  }
}
