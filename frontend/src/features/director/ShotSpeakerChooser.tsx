import { useQueries } from "@tanstack/react-query";

import { Button, Disclosure } from "../../components/ui";
import { queryKeys } from "../../lib/queryKeys";
import { fetchAssetVersions } from "../assets/api";
import type { ShotLite } from "../shots/api";
import { savedSpeakerChoices, type SavedSpeakerChoice } from "./savedDialogueSpeaker";

function SavedSpeakerOptions({
  projectId,
  choices,
  disabled,
  onChoose,
}: {
  projectId: string;
  choices: SavedSpeakerChoice[];
  disabled: boolean;
  onChoose: (choice: SavedSpeakerChoice) => void;
}) {
  const reads = useQueries({
    queries: choices.map((choice) => ({
      queryKey: queryKeys.asset.versions(projectId, choice.assetId),
      queryFn: () => fetchAssetVersions(projectId, choice.assetId),
      retry: false,
    })),
  });
  const oneSpeaker = choices.filter((choice) => choice.speaking).length === 1;
  const options = choices.flatMap((choice, index) => {
    const exact = reads[index].data?.find(
      (version) =>
        version.id === choice.versionId &&
        version.asset_id === choice.assetId &&
        version.kind === "character" &&
        ["formal", "historical"].includes(version.status),
    );
    return exact ? [{ choice, exact }] : [];
  });
  if (!choices.length) return <p>这个镜头尚无已保存的角色版本。这里不会新建或猜测角色。</p>;
  if (reads.some((read) => read.isPending)) return <p role="status">正在核对已保存角色…</p>;
  if (!options.length) return <p role="status">找不到可核对的已保存角色版本。</p>;
  return (
    <>
      <p>选一个角色后会先看到修改建议，确认前不会保存，也不会生成声音。</p>
      <div className="df-section-actions">
        {options.map(({ choice, exact }) => (
          <Button
            key={exact.id}
            type="button"
            disabled={disabled || (oneSpeaker && choice.speaking)}
            onClick={() => onChoose(choice)}
          >
            {exact.name}（角色版本 {exact.version_number}）
            {oneSpeaker && choice.speaking ? " · 当前说话人" : ""}
          </Button>
        ))}
      </div>
    </>
  );
}

export function ShotSpeakerChooser({
  projectId,
  shot,
  disabled,
  onChoose,
}: {
  projectId: string;
  shot: ShotLite;
  disabled: boolean;
  onChoose: (choice: SavedSpeakerChoice) => void;
}) {
  if (!shot.dialogue.trim()) return null;
  return (
    <Disclosure title="安排这句对白的说话人" compact lazy>
      <SavedSpeakerOptions
        projectId={projectId}
        choices={savedSpeakerChoices(shot)}
        disabled={disabled}
        onChoose={onChoose}
      />
    </Disclosure>
  );
}
