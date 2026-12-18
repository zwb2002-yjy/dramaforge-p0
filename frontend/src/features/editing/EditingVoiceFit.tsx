import { Button } from "../../components/ui";
import type { TimelinePreviewRead } from "./api";

function seconds(ms: number): string {
  return (ms / 1000).toFixed(3).replace(/\.?0+$/, "");
}

export function EditingVoiceFit({
  result,
  error,
  pending,
  onCheck,
  onApply,
}: {
  result?: TimelinePreviewRead["voice_fit"];
  error?: string;
  pending: boolean;
  onCheck: () => void;
  onApply: () => void;
}) {
  const voice = result?.voice_duration_ms;
  const picture = result?.picture_duration_ms;
  return (
    <section aria-label="按旁白时长核对画面">
      <Button type="button" tone="ghost" disabled={pending} onClick={onCheck}>
        核对本段配音与画面时长
      </Button>
      {error && <p role="alert">{error}</p>}
      {result && (
        <div role="status">
          {voice == null ? (
            <p>没有可核对的已选音轨或画面时长。本段未检查，不会替换或生成素材。</p>
          ) : (
            <>
              <p>
                当前画面 {seconds(result.current_duration_ms)} 秒，已选音轨 {seconds(voice)} 秒。
                {picture != null ? `原视频可用 ${seconds(picture)} 秒。` : "当前使用已有静态画面。"}
              </p>
              {result.status === "extend" ? (
                <>
                  <p>
                    建议把本段延至 {seconds(voice)} 秒。保留原素材、音轨与字幕文字；不变速。
                    {result.later_clips > 0 && `之后 ${result.later_clips} 段的画面和字幕会顺延。`}
                  </p>
                  <Button type="button" disabled={pending} onClick={onApply}>
                    仅调整到剪辑草稿
                  </Button>
                  <p>预览确认后再保存，当前正式成片不变。</p>
                </>
              ) : result.status === "fits" ? (
                <p>当前画面能放下这段声音。未删减停顿或改动任何片段。</p>
              ) : result.status === "picture_too_short" ? (
                <p>已有画面不足。不截断声音或拉伸画面；请在剪辑中选择够长的已有片段。</p>
              ) : (
                <p>本段有非零入点、变速或淡化，需要人工核对，不会改动已有剪辑。</p>
              )}
              <p className="muted">只比较实际时长，未听内容、未判断画面和声音是否协调。</p>
            </>
          )}
        </div>
      )}
    </section>
  );
}
