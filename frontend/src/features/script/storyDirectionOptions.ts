import type { StoryDirectionOption } from "./api";

export const compareDirectionPrompt =
  "按已确认的受众与要求，用获准资料提出两至四个切入点真正不同的故事方向。每个方向分三行写「方向：」「理由：」「文化依据：」；理由概括三段讲法，文化依据引用读到的原文位置，注明推断、创作设想和待补证之处。资料不足就说明，不凑数量，不补写未知年份，不复用已否决内容。";

export function emptyDirection(): StoryDirectionOption {
  return { direction: "", reason: "", cultural_basis: "" };
}

export function comparable(options: StoryDirectionOption[]) {
  return (
    options.length >= 2 &&
    options.length <= 4 &&
    options.every(({ direction, reason, cultural_basis }) =>
      [direction, reason, cultural_basis].every((value) => value.trim().length > 0),
    ) &&
    new Set(options.map((item) => item.direction.trim())).size === options.length
  );
}

export function invalidExpressionPoints(points: StoryDirectionOption["expression_points"]) {
  const phrases = points?.map(({ phrase }) => phrase.trim()) ?? [];
  return (
    phrases.length !== new Set(phrases).size ||
    phrases.some(
      (phrase) =>
        phrase.length < 2 ||
        phrase.replace(/\s+/g, " ") !== phrase ||
        /[\r\n]|【待核实】|【艺术创作】/.test(phrase),
    ) ||
    Boolean(points?.some((point) => point.kind === "cited" && !point.citation))
  );
}

function phrases(text: string) {
  return [
    ...new Set(
      text
        .split("\n")
        .map((line) => line.trim())
        .filter(Boolean),
    ),
  ];
}

export function directionRejections(drafts: Record<number, string>) {
  return Object.entries(drafts).map(([index, text]) => ({
    index: Number(index),
    forbidden_phrases: phrases(text),
  }));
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
