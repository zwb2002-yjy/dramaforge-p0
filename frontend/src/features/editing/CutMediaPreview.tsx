import { useState } from "react";

import { Button, Checkbox, Field, Input } from "../../components/ui";
import { clipRange, type CutSourceSelection } from "./cutSource";
import type { EditableClip } from "./useTimelineDraft";

type Choice = Pick<CutSourceSelection, "action" | "seconds" | "resetCrop" | "mediaKind">;

export function CutMediaPreview({
  kind,
  url,
  label,
  failureMessage,
  declaredSeconds,
  clip,
  onUse,
}: {
  kind: Choice["mediaKind"];
  url: string;
  label: string;
  failureMessage: string;
  declaredSeconds?: number | null;
  clip?: EditableClip;
  onUse: (choice: Choice) => void;
}) {
  const [imageDuration, setImageDuration] = useState("");
  const [decodedDuration, setDecodedDuration] = useState(0);
  const [imageReady, setImageReady] = useState(false);
  const [failed, setFailed] = useState(false);
  const [reset, setReset] = useState(false);
  const image = kind === "image";
  const audio = kind === "audio";
  const seconds = image ? Number(imageDuration) : decodedDuration;
  const { start, end } = clipRange(clip);
  const outside =
    kind === "video" && Boolean(clip) && (start < 0 || end <= start || end > seconds + 0.001);
  const usable = !failed && (!image || imageReady) && Number.isFinite(seconds) && seconds >= 0.001;
  const Media = audio ? "audio" : "video";
  const apply = (action: Choice["action"]) =>
    onUse({ action, seconds, resetCrop: outside && reset, mediaKind: kind });

  return (
    <div className="editing-project-asset-preview">
      {image ? (
        <>
          <img
            src={url}
            alt={label}
            onLoad={() => {
              setImageReady(true);
              setFailed(false);
            }}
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
          aria-label={label}
          onLoadedMetadata={(event) => {
            const decoded = event.currentTarget.duration;
            setDecodedDuration(
              declaredSeconds && declaredSeconds > 0 ? Math.min(declaredSeconds, decoded) : decoded,
            );
            setFailed(false);
          }}
          onError={() => setFailed(true)}
        />
      )}
      {failed && <p role="alert">{failureMessage}</p>}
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
