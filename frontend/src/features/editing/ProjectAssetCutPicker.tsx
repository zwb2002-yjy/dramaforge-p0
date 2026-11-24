import { useState } from "react";

import { Button, Checkbox, Field, Input, Select } from "../../components/ui";
import { workspaceScopedUrl } from "../../lib/api";
import { assetKindLabel } from "../../lib/assetLabels";
import type { EditAssetSourceRead } from "./api";
import { clipRange, type CutSourceSelection } from "./cutSource";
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
        <MemberPreview key={member.preview_url} member={member} clip={clip} onUse={onUse} />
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

function MemberPreview({
  member,
  clip,
  onUse,
}: {
  member: EditAssetSourceRead;
  clip?: EditableClip;
  onUse: Props["onUse"];
}) {
  const [imageDuration, setImageDuration] = useState("");
  const [decodedDuration, setDecodedDuration] = useState<number | null>(null);
  const [imageReady, setImageReady] = useState(false);
  const [failed, setFailed] = useState(false);
  const [reset, setReset] = useState(false);
  const media = member.media_kind;
  const image = media === "image";
  const audio = media === "audio";
  const url = workspaceScopedUrl(member.preview_url);
  const seconds = image ? Number(imageDuration) : (decodedDuration ?? 0);
  const { start, end } = clipRange(clip);
  const outside =
    media === "video" && !!clip && (start < 0 || end <= start || end > seconds + 0.001);
  const usable = !failed && (!image || imageReady) && Number.isFinite(seconds) && seconds >= 0.001;
  function apply(action: CutSourceSelection["action"]) {
    onUse({
      action,
      source: {
        kind: "asset_version",
        asset_id: member.asset_id,
        asset_version_id: member.asset_version_id,
        asset_version_reference_id: member.asset_version_reference_id,
      },
      seconds,
      resetCrop: outside && reset,
      mediaKind: media,
    });
  }
  const Media = audio ? "audio" : "video";
  return (
    <div className="editing-project-asset-preview">
      {image ? (
        <>
          <img
            src={url}
            alt="已采用图片预览"
            onLoad={() => setImageReady(true)}
            onError={() => setFailed(true)}
          />
          <Field>
            图片停留时长（秒）
            <Input
              type="number"
              min="0.001"
              step="0.001"
              aria-label="图片停留时长（秒）"
              value={imageDuration}
              onChange={(event) => setImageDuration(event.target.value)}
            />
          </Field>
        </>
      ) : (
        <Media
          src={url}
          controls
          preload="metadata"
          aria-label={audio ? "已采用音频试听" : "已采用视频预览"}
          onLoadedMetadata={(event) => {
            const decoded = event.currentTarget.duration;
            const declared = member.duration_seconds;
            setDecodedDuration(declared && declared > 0 ? Math.min(declared, decoded) : decoded);
          }}
          onError={() => setFailed(true)}
        />
      )}
      {failed && <p role="alert">当前素材无法预览，请重新选择或核对素材用途。</p>}
      {outside && usable && (
        <Field>
          <Checkbox checked={reset} onChange={(event) => setReset(event.target.checked)} />
          原裁切超出新视频长度，替换时使用完整视频
        </Field>
      )}
      {!audio && (
        <Button disabled={!usable} onClick={() => apply("append")}>
          添加为新片段
        </Button>
      )}
      {clip && (
        <Button
          disabled={!usable || (outside && !reset)}
          onClick={() => apply(audio ? "audio" : "replace")}
        >
          {audio ? "用作当前片段音轨" : "替换当前片段画面"}
        </Button>
      )}
      {audio && !clip && <p>添加画面片段后可选用此音轨。</p>}
    </div>
  );
}
