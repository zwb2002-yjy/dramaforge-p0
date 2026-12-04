import type { StoryDirectionOption } from "./api";

export const compareDirectionPrompt =
  "请提出两至四个不同的故事方向。每个方向分三行写「方向：」「理由：」「文化依据：」，区分有来源的线索和创作设想，缺少依据时标明待核实。";

export function emptyDirection(): StoryDirectionOption {
  return { direction: "", reason: "", cultural_basis: "" };
}

export function comparable(options: StoryDirectionOption[]) {
  return (
    options.length >= 2 &&
    options.length <= 4 &&
    options.every((item) => Object.values(item).every((value) => value.trim().length > 0)) &&
    new Set(options.map((item) => item.direction.trim())).size === options.length
  );
}

/** Recognize only complete labeled suggestions; other replies stay ordinary prose. */
export function directionsInReply(text: string): StoryDirectionOption[] | null {
  const options: StoryDirectionOption[] = [];
  const pattern =
    /^\s*(?:方向[一二三四1-4]?)[：:]\s*(.+)\n\s*理由[：:]\s*(.+)\n\s*文化依据[：:]\s*(.+)$/gmu;
  for (const match of text.replace(/\r/g, "").replace(/\*\*/g, "").matchAll(pattern)) {
    options.push({
      direction: match[1].trim(),
      reason: match[2].trim(),
      cultural_basis: match[3].trim(),
    });
  }
  if (!comparable(options)) return null;
  if (
    options.some(
      (o) => o.direction.length > 2000 || o.reason.length > 1000 || o.cultural_basis.length > 1000,
    )
  )
    return null;
  return options;
}
