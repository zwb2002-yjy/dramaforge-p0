import type { savedSpeakerChange } from "./savedDialogueSpeaker";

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
