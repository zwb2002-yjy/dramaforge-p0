import type { ShotLite } from "../shots/api";

export const SHOT_SPEAKER_REQUEST = "为当前这句对白安排我选中的说话人。";
const UUID = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

export type SavedSpeakerChoice = {
  assetId: string;
  versionId: string;
  speaking: boolean;
};

export function savedSpeakerChoices(shot: ShotLite): SavedSpeakerChoice[] {
  const stored = shot.director_state.production_participations;
  if (!Array.isArray(stored)) return [];
  const choices: SavedSpeakerChoice[] = [];
  const seen = new Set<string>();
  for (const role of stored) {
    if (!role || typeof role !== "object") return [];
    const {
      asset_id: assetId,
      asset_version_id: versionId,
      dialogue_role,
    } = role as Record<string, unknown>;
    if (
      typeof assetId !== "string" ||
      !UUID.test(assetId) ||
      seen.has(assetId) ||
      typeof versionId !== "string" ||
      !UUID.test(versionId)
    )
      return [];
    choices.push({ assetId, versionId, speaking: dialogue_role === "speaking" });
    seen.add(assetId);
  }
  return choices;
}

function objectRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function label(value: unknown): string | null {
  const speaker = objectRecord(value);
  return typeof speaker?.display_name === "string" && typeof speaker.version_number === "number"
    ? `${speaker.display_name.trim().slice(0, 60)}（角色版本 ${speaker.version_number}）`
    : null;
}

export function savedSpeakerChange(command: string, payload: Record<string, unknown>) {
  if (command !== "shot.update_director_state") return null;
  const change = objectRecord(payload.dialogue_speaker_change);
  if (!change || !Array.isArray(change.before) || typeof change.dialogue !== "string") return null;
  const before = change.before.map(label);
  const after = label(change.after);
  if (!after || before.some((value) => value === null)) return null;
  return { before: before.join("、") || "尚未指定", after, dialogue: change.dialogue };
}
