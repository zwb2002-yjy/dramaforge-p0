import type { ProjectFileRead, SourceFragmentRead } from "../project-files/api";

export type DraftResearchSource = { file: ProjectFileRead; fragment: SourceFragmentRead };
export type ResearchSourceLink = {
  revision?: string;
  extraction?: string;
  offset?: number;
  fragment?: string;
};

export const MAX_DRAFT_SOURCES = 8;

export function requestKey(prefix: string): string {
  return `${prefix}-${Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("")}`;
}

export function currentTextSources(files: ProjectFileRead[], projectId: string) {
  return files.filter(
    (item) =>
      item.project_id === projectId &&
      item.status === "parsed" &&
      item.source_available &&
      item.current_extraction_id,
  );
}

export function sourceChoiceIsCurrent(
  { file, fragment }: DraftResearchSource,
  parsed: ProjectFileRead[],
) {
  return parsed.some(
    (item) =>
      item.id === file.id &&
      item.revision_id === fragment.file_revision_id &&
      item.current_extraction_id === fragment.extraction_id,
  );
}

export function citeableText(fragment: SourceFragmentRead): boolean {
  return (
    fragment.source_available &&
    Boolean(fragment.text_content.trim()) &&
    !fragment.limitations?.includes("visual_input_only")
  );
}

export function describeFile(file: ProjectFileRead, files: ProjectFileRead[]) {
  const label = `${file.filename} · 原件第 ${file.content_version} 版`;
  return files.some((entry) => entry.id !== file.id && entry.filename === file.filename)
    ? label + ` · 资料 ${file.id.slice(-6)}`
    : label;
}
