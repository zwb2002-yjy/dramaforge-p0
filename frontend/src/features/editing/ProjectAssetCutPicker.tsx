import { useState } from "react";

import { Button, Field, Select } from "../../components/ui";
import { workspaceScopedUrl } from "../../lib/api";
import { assetKindLabel } from "../../lib/assetLabels";
import type { EditAssetSourceRead } from "./api";
import { CutMediaPreview } from "./CutMediaPreview";
import type { CutSourceSelection } from "./cutSource";
import type { EditableClip } from "./useTimelineDraft";

type Props = {
  items: EditAssetSourceRead[];
  loading: boolean;
  unavailable: boolean;
  onRetry: () => void;
  nextPage?: { loading: boolean; failed: boolean; load: () => void };
  clip?: EditableClip;
  onUse: (selection: CutSourceSelection) => void;
};

export function ProjectAssetCutPicker({
  items,
  loading,
  unavailable,
  onRetry,
  nextPage,
  clip,
  onUse,
}: Props) {
  const [selected, setSelected] = useState("");
  const member = items.find((value) => value.asset_version_reference_id === selected);
  return (
    <section className="editing-project-assets-picker" aria-label="本项目已采用素材">
      {loading && <p role="status">正在读取本项目的正式素材…</p>}
      {unavailable && (
        <p role="alert">
          无法读取本项目的正式素材。<Button onClick={onRetry}>重新读取</Button>
        </p>
      )}
      {!loading && !unavailable && !items.length && (
        <p>
          {nextPage ? "此页没有可选素材，可继续读取。" : "本项目暂无可选的已采用图像、视频或音频。"}
        </p>
      )}
      {!loading && !unavailable && items.length > 0 && (
        <Field>
          选择已采用素材成员
          <Select
            aria-label="选择已采用素材成员"
            value={member?.asset_version_reference_id ?? ""}
            onChange={setSelected}
            options={[
              { value: "", label: "选择素材成员" },
              ...items.map((item) => ({
                value: item.asset_version_reference_id,
                label: `${item.asset_name} · v${item.version_number} · ${item.label}（${assetKindLabel(item.media_kind)}）`,
              })),
            ]}
          />
        </Field>
      )}
      {!loading && !unavailable && member && (
        <CutMediaPreview
          key={member.preview_url}
          kind={member.media_kind}
          url={workspaceScopedUrl(member.preview_url)}
          label={
            member.media_kind === "image"
              ? "已采用图片预览"
              : member.media_kind === "audio"
                ? "已采用音频试听"
                : "已采用视频预览"
          }
          failureMessage="当前素材无法预览，请重新选择或核对素材用途。"
          declaredSeconds={member.duration_seconds}
          clip={clip}
          onUse={(choice) =>
            onUse({
              ...choice,
              source: {
                kind: "asset_version",
                asset_id: member.asset_id,
                asset_version_id: member.asset_version_id,
                asset_version_reference_id: member.asset_version_reference_id,
              },
            })
          }
        />
      )}
      {nextPage && (
        <>
          {nextPage.failed && <p role="alert">读取更多素材失败，请重试。</p>}
          <Button disabled={loading || nextPage.loading} onClick={nextPage.load}>
            {nextPage.loading ? "正在读取更多素材…" : "加载更多素材"}
          </Button>
        </>
      )}
    </section>
  );
}
