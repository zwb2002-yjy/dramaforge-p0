import type { ResearchResultRead, ResearchRevisionRead } from "./api";

export type Citation = ResearchRevisionRead["citations"][number];

export type ResearchComparisonProps = {
  projectId: string;
  selected: ResearchResultRead;
  current: ResearchRevisionRead;
  entries: ResearchResultRead[];
  hasUnsavedCorrection: boolean;
  onSaved: () => void;
};

export function evidenceOptions(citations: Citation[]) {
  return [
    { value: "", label: "选择固定引文" },
    ...citations
      .filter((citation) => citation.source_available)
      .map((citation, index) => ({
        value: citation.id,
        label: `${citation.filename} · 版本 ${citation.file_version} · 引文 ${index + 1}`,
      })),
  ];
}

export function evidenceCandidate(citation: Citation, revision: ResearchRevisionRead) {
  return { revision_id: revision.id, citation_id: citation.id };
}
