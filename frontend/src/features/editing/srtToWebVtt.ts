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

export function srtToWebVtt(source: string): string {
  const text = source
    .replace(/^\uFEFF/, "")
    .replace(/\r\n?/g, "\n")
    .trim();
  if (!text) throw new Error("Empty SRT artifact");
  const cues = text.split(/\n[ \t]*\n+/).map((block) => {
    const lines = block.split("\n");
    if (/^\d+$/.test(lines[0].trim())) lines.shift();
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
    return { offset: start.offset, text: `${start.timestamp} --> ${end.timestamp}\n${body}` };
  });
  cues.sort((first, second) => first.offset - second.offset);
  return `WEBVTT\n\n${cues.map((cue) => cue.text).join("\n\n")}\n`;
}
