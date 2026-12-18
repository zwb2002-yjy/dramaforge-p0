const cueTime = /^(\d{2,}):([0-5]\d):([0-5]\d),(\d{3})$/;

function parseTime(value: string) {
  const fields = cueTime.exec(value);
  if (!fields) throw new Error("Invalid SRT timestamp");
  const [, hours, minutes, seconds, millis] = fields;
  const offset =
    ((Number(hours) * 60 + Number(minutes)) * 60 + Number(seconds)) * 1000 + Number(millis);
  if (!Number.isSafeInteger(offset)) throw new Error("Invalid SRT timestamp");
  return { offset, timestamp: value.replace(",", ".") };
}

export type SubtitleInterval = { startMs: number; endMs: number };

export function parsePlaybackSrt(source: string): {
  webVtt: string;
  intervals: SubtitleInterval[];
  numberedInOrder: boolean;
} {
  const text = source
    .replace(/^\uFEFF/, "")
    .replace(/\r\n?/g, "\n")
    .trim();
  if (!text) throw new Error("Empty SRT artifact");
  const cues = text.split(/\n[ \t]*\n+/).map((block) => {
    const lines = block.split("\n");
    const sequence = /^\d+$/.test(lines[0].trim()) ? lines.shift()?.trim() : undefined;
    const timing = lines
      .shift()
      ?.trim()
      .match(/^(\S+)[ \t]+-->[ \t]+(\S+)$/);
    if (!timing || !lines.length) throw new Error("Invalid SRT cue");
    const start = parseTime(timing[1]);
    const end = parseTime(timing[2]);
    if (start.offset >= end.offset) throw new Error("Invalid SRT cue duration");
    const body = lines
      .join("\n")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;");
    return {
      sequence,
      startMs: start.offset,
      endMs: end.offset,
      text: `${start.timestamp} --> ${end.timestamp}\n${body}`,
    };
  });
  // Playback sorts by time; structural comparison keeps the original cue order.
  const ordered = [...cues].sort((first, second) => first.startMs - second.startMs);
  return {
    webVtt: `WEBVTT\n\n${ordered.map((cue) => cue.text).join("\n\n")}\n`,
    intervals: cues.map(({ startMs, endMs }) => ({ startMs, endMs })),
    numberedInOrder: cues.every((cue, index) => cue.sequence === String(index + 1)),
  };
}

export function srtToWebVtt(source: string): string {
  return parsePlaybackSrt(source).webVtt;
}
