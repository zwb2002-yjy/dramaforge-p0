import type { EditableClip } from "./useTimelineDraft";
import { isObject } from "./timelineGeometry";
import { projectPublicContentUrl, workspaceScopedUrl } from "../../lib/api";
import type { EditAssetSourceRead } from "./api";

type PublicSource = {
  kind: "public_material";
  publication_id: string;
  publication_item_id: string;
  public_asset_link_id: string;
};
type LocalAssetSource = {
  kind: "asset_version";
  asset_id: string;
  asset_version_id: string;
  asset_version_reference_id: string;
};

export type CutSourceSelection = {
  action: "append" | "replace" | "audio";
  source: PublicSource | LocalAssetSource;
  seconds: number;
  resetCrop: boolean;
  mediaKind: "image" | "video" | "audio";
};

export type PublicCutSelection = CutSourceSelection & { source: PublicSource };
export type ProjectAssetSources = ReadonlyMap<string, EditAssetSourceRead>;
export type PublicVisualKinds = ReadonlyMap<string, "image" | "video">;

export function isAssetSource(clip: EditableClip | undefined, field: "source" | "audio_source") {
  const source = clip?.[field];
  return isObject(source) && source.kind === "asset_version";
}

export function clipRange(clip?: EditableClip) {
  const start = Number(clip?.source_in_seconds ?? clip?.trim_start_seconds ?? 0);
  const end = Number(
    clip?.source_out_seconds ??
      clip?.trim_end_seconds ??
      start + Number(clip?.duration_seconds ?? 0),
  );
  return { start, end };
}

export function publicCutUrl(
  projectId: string,
  clip: EditableClip | undefined,
  field: "source" | "audio_source",
) {
  const source = clip?.[field];
  if (
    !isObject(source) ||
    source.kind !== "public_material" ||
    typeof source.public_asset_link_id !== "string" ||
    typeof source.publication_item_id !== "string"
  )
    return undefined;
  return projectPublicContentUrl(
    projectId,
    source.public_asset_link_id,
    source.publication_item_id,
  );
}

export function publicSourceKey(source: unknown): string | undefined {
  if (
    isObject(source) &&
    source.kind === "public_material" &&
    typeof source.public_asset_link_id === "string" &&
    typeof source.publication_item_id === "string"
  ) {
    return `${source.public_asset_link_id}:${source.publication_item_id}`;
  }
  return undefined;
}

export function publicVisualKind(
  clip: EditableClip | undefined,
  draftKinds?: PublicVisualKinds,
  verified?: "image" | "video",
) {
  const key = publicSourceKey(clip?.source);
  if (!key) return undefined;
  const observation = clip?.selection_snapshot;
  const kind = isObject(observation) ? observation.media_kind : undefined;
  if (kind === "image" || kind === "video") return kind;
  return verified ?? draftKinds?.get(key);
}

/** Resolve a shot's saved identity; a public or adopted-asset clip has no substitute Shot. */
export function formalClipSource(clip?: EditableClip) {
  if (!clip) return undefined;
  const raw = clip.source;
  if (isObject(raw)) {
    if (
      raw.kind !== "shot_formal" ||
      typeof raw.shot_id !== "string" ||
      typeof raw.artifact_id !== "string"
    )
      return undefined;
    return { shotId: raw.shot_id, artifactId: raw.artifact_id, typed: true };
  }
  if (typeof clip.shot_id === "string" && typeof clip.artifact_id === "string")
    return { shotId: clip.shot_id, artifactId: clip.artifact_id, typed: false };
  return undefined;
}

export function shotArtifactId(clip?: EditableClip): string | null {
  const shot = formalClipSource(clip);
  if (shot) return shot.artifactId;
  if (!clip?.source && typeof clip?.artifact_id === "string") return clip.artifact_id;
  return null;
}

export function assetCutMedia(
  projectId: string,
  sessionId: string | undefined,
  clip: EditableClip | undefined,
  field: "source" | "audio_source",
  projectSources?: ProjectAssetSources,
): { kind: "image" | "video" | "audio"; url: string } | undefined {
  const source = clip?.[field];
  if (!isObject(source) || !["asset_version", "shot_formal_keyframe"].includes(String(source.kind)))
    return undefined;
  const audio = field === "audio_source";
  const observed = audio ? clip?.audio_selection_snapshot : clip?.selection_snapshot;
  if (
    sessionId &&
    typeof clip?.id === "string" &&
    isObject(observed) &&
    typeof observed.artifact_id === "string" &&
    typeof observed.artifact_hash === "string"
  ) {
    const params = new URLSearchParams({
      edit_content_hash: observed.artifact_hash,
      edit_session_id: sessionId,
      edit_clip_id: clip.id,
      ...(audio && { edit_audio: "true" }),
    });
    const path = `/api/v1/projects/${projectId}/artifacts/${observed.artifact_id}/content?${params}`;
    return {
      kind: audio
        ? "audio"
        : source.kind === "shot_formal_keyframe" || observed.media_kind === "image"
          ? "image"
          : "video",
      url: workspaceScopedUrl(path),
    };
  }
  if (source.kind === "shot_formal_keyframe") return undefined;
  const id = source.asset_version_reference_id;
  const selected = typeof id === "string" ? projectSources?.get(id) : undefined;
  if (
    selected?.asset_id !== source.asset_id ||
    selected?.asset_version_id !== source.asset_version_id ||
    !selected
  )
    return undefined;
  return { kind: selected.media_kind, url: workspaceScopedUrl(selected.preview_url) };
}
