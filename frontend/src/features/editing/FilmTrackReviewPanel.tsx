import type { DeliveredTrackReview } from "./filmTrackReview";
import type { parsePlaybackSrt, SubtitleInterval } from "./srtToWebVtt";

const seconds = (ms: number) => (ms / 1000).toFixed(3);

type CheckedSubtitles = Pick<ReturnType<typeof parsePlaybackSrt>, "intervals" | "numberedInOrder">;

export function FilmTrackReviewPanel({
  review,
  hasSrt,
  readFailed,
  hashMatched,
  parsed,
}: {
  review: DeliveredTrackReview;
  hasSrt: boolean;
  readFailed: boolean;
  hashMatched: boolean | null;
  parsed: CheckedSubtitles | null;
}) {
  const audio = review.audioDurationsMs;
  return (
    <section aria-label="音轨与字幕时间核对" className="editing-film-track-review">
      {audio === null ? (
        <p>音轨：未检查，交付记录中没有可核对的媒体探测。</p>
      ) : audio.length === 0 ? (
        <p>音轨：这份 MP4 没有音轨。</p>
      ) : (
        <p>
          音轨：{audio.length} 条。时长：
          {audio
            .map((duration) => (duration === null ? "未记录" : seconds(duration) + " 秒"))
            .join("、")}
          。
        </p>
      )}
      {!hasSrt ? (
        <p>未交付独立 SRT，字幕时间未核对。</p>
      ) : !review.subtitleHash || hashMatched === false ? (
        <p>无法核对独立 SRT 的交付来源，字幕时间未检查。</p>
      ) : readFailed ? (
        <p>独立 SRT 无法读取或解析，字幕时间未检查。</p>
      ) : hashMatched && parsed ? (
        <SubtitleTimes review={review} parsed={parsed} />
      ) : (
        <p role="status">正在核对这份 SRT…</p>
      )}
      <p className="muted">只核对文件结构和时间；未听声音、未检查字幕内容或音画同步。</p>
    </section>
  );
}

function SubtitleTimes({
  review,
  parsed,
}: {
  review: DeliveredTrackReview;
  parsed: CheckedSubtitles;
}) {
  const duration = review.filmDurationMs;
  const actual = parsed.intervals;
  const targets = review.subtitleTargets;
  const outside = duration === null ? [] : reported(actual, (cue) => cue.endMs > duration + 1);
  const fixed = targets && targets.length === actual.length && parsed.numberedInOrder;
  const shifted = fixed
    ? reported(
        actual,
        (cue, index) =>
          cue.startMs !== targets[index].startMs || cue.endMs !== targets[index].endMs,
      )
    : [];
  const firstOutside = outside[0];
  const firstShift = shifted[0];
  const firstTarget = firstShift ? targets?.[firstShift.index] : undefined;
  return (
    <>
      {duration === null ? (
        <p>未取得可核对的成片时长，未检查字幕越界。</p>
      ) : firstOutside ? (
        <p>
          字幕越界：{outside.length} 条。第 {firstOutside.index + 1} 条结束于{" "}
          {seconds(firstOutside.cue.endMs)} 秒，成片时长 {seconds(duration)} 秒。
        </p>
      ) : (
        <p>{actual.length} 条字幕均在成片时长内。</p>
      )}
      {!targets ? (
        <p>缺少这次交付的固定字幕时间，未比较偏移。</p>
      ) : !fixed ? (
        <p>字幕条数或编号与固定目标不对应，未逐条比较偏移。</p>
      ) : firstShift && firstTarget ? (
        <p>
          字幕时间偏移：{shifted.length} 条。第 {firstShift.index + 1} 条计划{" "}
          {seconds(firstTarget.startMs)} 至 {seconds(firstTarget.endMs)} 秒，实际{" "}
          {seconds(firstShift.cue.startMs)} 至 {seconds(firstShift.cue.endMs)} 秒。
        </p>
      ) : (
        <p>字幕起止时间与该版本的固定时间一致。</p>
      )}
    </>
  );
}

function reported(
  cues: SubtitleInterval[],
  check: (cue: SubtitleInterval, index: number) => boolean,
) {
  return cues.flatMap((cue, index) => (check(cue, index) ? [{ cue, index }] : []));
}
