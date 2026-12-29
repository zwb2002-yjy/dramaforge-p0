/** A display label is substituted as a whole token, never by substring or Asset name. */
export function replaceMentionLabel(value: string, before: string, after: string): string {
  return value.replace(/@[\p{L}\p{N}_-]+/gu, (token) => (token === before ? after : token));
}

/** Keep generated aliases valid and distinct within the shot's saved references. */
export function uniqueMentionLabel(name: string, existing: string[]): string {
  const base = `@${name.replace(/[^\p{L}\p{N}_-]/gu, "_").slice(0, 130) || "素材"}`;
  const used = new Set(existing);
  let label = base;
  for (let index = 2; used.has(label); index += 1) label = `${base}_${index}`;
  return label;
}
