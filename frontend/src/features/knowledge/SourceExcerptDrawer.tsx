import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Drawer } from "../../components/ui/Drawer";
import { getSelectedWorkspaceId } from "../../lib/navigationPreferences";
import { readLibraryChunk } from "./libraryApi";
import type { components } from "../../shared/api/generated";

export type LibraryCitation = components["schemas"]["LibraryCitation"];

export function SourceExcerptDrawer({
  citation,
  projectId,
  onClose,
}: {
  citation: LibraryCitation | null;
  projectId?: string;
  onClose: () => void;
}) {
  const excerpt = useQuery({
    queryKey: [
      "citation",
      getSelectedWorkspaceId(),
      projectId,
      citation?.revision_id,
      citation?.chunk_id,
      citation?.content_hash,
    ],
    queryFn: ({ signal }) =>
      readLibraryChunk(citation!.chunk_id, projectId, citation!.content_hash, signal),
    enabled: Boolean(citation),
    retry: false,
  });
  const verified =
    citation &&
    excerpt.data?.source_id === citation.doc_id &&
    excerpt.data.revision_id === citation.revision_id &&
    excerpt.data.content_hash === citation.content_hash;
  return (
    <Drawer
      open={Boolean(citation)}
      onClose={onClose}
      title={citation?.title ?? "资料出处"}
      testId="source-excerpt"
    >
      {citation && (
        <>
          <p>{citation.locator}</p>
          {excerpt.isPending && <p role="status">正在读取原文…</p>}
          {excerpt.isError && <p role="alert">这段原文已无法读取，请检查资料权限。</p>}
          {verified && (
            <blockquote className="library-excerpt">
              <mark>{excerpt.data!.text}</mark>
            </blockquote>
          )}
          {excerpt.isSuccess && !verified && <p role="alert">当前资料与引用版本不一致。</p>}
        </>
      )}
    </Drawer>
  );
}

export function CitationLinks({
  citations,
  projectId,
}: {
  citations?: LibraryCitation[] | null;
  projectId: string;
}) {
  const [selected, setSelected] = useState<LibraryCitation | null>(null);
  if (!citations?.length) return null;
  return (
    <div className="library-citations" aria-label="资料出处">
      {citations.map((citation) => (
        <button
          key={citation.chunk_id}
          type="button"
          className="library-citation"
          onClick={() => setSelected(citation)}
        >
          《{citation.title}》{citation.locator}
        </button>
      ))}
      {selected && (
        <SourceExcerptDrawer
          citation={selected}
          projectId={projectId}
          onClose={() => setSelected(null)}
        />
      )}
    </div>
  );
}
