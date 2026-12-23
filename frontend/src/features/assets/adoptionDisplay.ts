import type { AssetPublicDisplay } from "./api";

export const emptyPublicDisplay = { name: "", description: "", tags: "" };
export type PublicDisplayDraft = typeof emptyPublicDisplay;

export function draftFromPublicDisplay(display: AssetPublicDisplay): PublicDisplayDraft {
  return {
    name: display.name,
    description: display.description,
    tags: display.style_labels.join("，"),
  };
}

function tagsFromDraft(tags: string): string[] {
  return [
    ...new Set(
      tags
        .split(/[,，]/)
        .map((tag) => tag.trim())
        .filter(Boolean),
    ),
  ];
}

function tagsAreValid(tags: string[]): boolean {
  return tags.length <= 20 && tags.every((tag) => [...tag].length <= 80);
}

export function publicDisplayTagsAreValid(tags: string): boolean {
  return tagsAreValid(tagsFromDraft(tags));
}

export function publicDisplayFromDraft(draft: PublicDisplayDraft): AssetPublicDisplay | null {
  const name = draft.name.trim();
  const style_labels = tagsFromDraft(draft.tags);
  if (!name || !tagsAreValid(style_labels)) return null;
  return { name, description: draft.description.trim(), style_labels };
}
