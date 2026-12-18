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

export function ShotSpeakerProposalDetail({
  change,
}: {
  change: NonNullable<ReturnType<typeof savedSpeakerChange>>;
}) {
  return (
    <>
      <p>对白：{change.dialogue}</p>
      <p>现在：{change.before}</p>
      <p>建议改为：{change.after}</p>
      <p>只保存这句对白的说话人，不改变画面，也不生成声音。</p>
    </>
  );
}
