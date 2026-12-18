import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { Button, Disclosure, Field, Select } from "../../components/ui";
import type { ResearchExcerptPreview, ResearchExcerptRef } from "../../shared/researchExcerpts";
import { agentErrorMessage } from "../director/agentPanelLabels";
import { libraryChunks, locatorLabel, type SearchHit } from "../knowledge/libraryApi";
import type { ProjectFileRead } from "../project-files/api";
import { previewResearchExcerpts, type ResearchRevisionRead } from "./api";
import { ResearchExcerptPreviewCard } from "./ResearchExcerptPreviewCard";
import { describeFile } from "./researchDraftSources";

const PAGE_SIZE = 8;
const MAX_SELECTED = 4;

function readableExcerptCitation(citation: ResearchRevisionRead["citations"][number]) {
  return citation.source_available && !["identity", "event_stage"].includes(citation.claim_key);
}

function backedByCurrentCitations(
  chunk: SearchHit,
  file: ProjectFileRead,
  revision: ResearchRevisionRead,
) {
  const spans: unknown = chunk.locator?.spans;
  return (
    chunk.scope === "project" &&
    chunk.kind === "project_file" &&
    chunk.source_id === file.id &&
    chunk.revision_id === file.revision_id &&
    Boolean(chunk.text.trim()) &&
    chunk.text.length <= 1_200 &&
    Array.isArray(spans) &&
    spans.length > 0 &&
    spans.every((span: unknown) => {
      if (!span || typeof span !== "object" || !("fragment_id" in span)) return false;
      return revision.citations.some(
        (citation) =>
          readableExcerptCitation(citation) &&
          citation.file_revision_id === chunk.revision_id &&
          citation.source_fragment_id === span.fragment_id,
      );
    })
  );
}

export function ResearchExcerptPicker({
  projectId,
  revision,
  files,
  onAttach,
}: {
  projectId: string;
  revision: ResearchRevisionRead;
  files: ProjectFileRead[];
  onAttach: (selection: ResearchExcerptRef[], preview: ResearchExcerptPreview) => void;
}) {
  const [open, setOpen] = useState(false);
  const [fileId, setFileId] = useState("");
  const [offset, setOffset] = useState(0);
  const [picked, setPicked] = useState<SearchHit[]>([]);
  const choices = files.filter((file) =>
    revision.citations.some(
      (citation) =>
        readableExcerptCitation(citation) && citation.file_revision_id === file.revision_id,
    ),
  );
  const current = choices.find(({ id }) => id === fileId);
  const page = useQuery({
    queryKey: ["research-excerpt-choices", projectId, current?.id, current?.revision_id, offset],
    queryFn: ({ signal }) =>
      libraryChunks(
        { source_id: current!.id, revision_id: current!.revision_id },
        projectId,
        offset,
        signal,
        PAGE_SIZE,
      ),
    enabled: open && Boolean(current),
    retry: false,
  });
  const exact = picked.map(({ source_id, revision_id, chunk_id, content_hash }) => ({
    doc_id: source_id,
    revision_id,
    chunk_id,
    content_hash,
  }));
  const allCurrent = picked.every((chunk) =>
    choices.some((file) => backedByCurrentCitations(chunk, file, revision)),
  );
  const previewMutation = useMutation({
    mutationFn: () => previewResearchExcerpts(projectId, revision, exact),
  });
  const preview = previewMutation.data;
  const previewMatches =
    allCurrent &&
    preview?.passages.length === exact.length &&
    preview.passages.every(
      ({ citation }, index) =>
        citation.doc_id === exact[index].doc_id &&
        citation.revision_id === exact[index].revision_id &&
        citation.chunk_id === exact[index].chunk_id &&
        citation.content_hash === exact[index].content_hash,
    );
  const allowed = current
    ? (page.data?.items.filter((chunk) => backedByCurrentCitations(chunk, current, revision)) ?? [])
    : [];
  function toggle(chunk: SearchHit) {
    previewMutation.reset();
    setPicked((old) =>
      old.some(({ chunk_id }) => chunk_id === chunk.chunk_id)
        ? old.filter(({ chunk_id }) => chunk_id !== chunk.chunk_id)
        : old.length < MAX_SELECTED
          ? [...old, chunk]
          : old,
    );
  }

  if (choices.length < 2) return null;
  return (
    <Disclosure title="选原文让导演比较" open={open} onOpenChange={setOpen} compact lazy>
      <p>从至少两份已引用资料选择，最多四段。先核对完整原文和接收方，再到右侧显式发送。</p>
      <Field>
        <span>选择引文原件</span>
        <Select
          aria-label="选择原文资料"
          value={current?.id ?? ""}
          disabled={previewMutation.isPending}
          options={[
            { value: "", label: "先选择一份原件" },
            ...choices.map((file) => ({ value: file.id, label: describeFile(file, choices) })),
          ]}
          onChange={(value) => {
            setOffset(0);
            setFileId(value);
          }}
        />
      </Field>
      {page.isLoading && <p role="status">正在读取原文…</p>}
      {page.isError && <p role="alert">无法读取原文，重新选择资料后再试。</p>}
      {page.isSuccess && allowed.length === 0 && <p>本页没有完整落在现有引文里的选段。</p>}
      {allowed.length > 0 && (
        <ul aria-label="可选的完整原文">
          {allowed.map((chunk) => {
            const pressed = picked.some(({ chunk_id }) => chunk_id === chunk.chunk_id);
            return (
              <li key={chunk.chunk_id}>
                <p>{locatorLabel(chunk)}</p>
                <blockquote className="pre-wrap">{chunk.text}</blockquote>
                <Button
                  tone="ghost"
                  aria-pressed={pressed}
                  disabled={
                    previewMutation.isPending || (!pressed && picked.length >= MAX_SELECTED)
                  }
                  onClick={() => toggle(chunk)}
                >
                  {pressed ? "取消" : "选取"}第 {(chunk.chunk_index ?? 0) + 1} 段
                </Button>
              </li>
            );
          })}
        </ul>
      )}
      <div className="df-resource-actions">
        {offset > 0 && (
          <Button tone="ghost" onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}>
            上一页
          </Button>
        )}
        {page.data?.next_offset != null && (
          <Button tone="ghost" onClick={() => setOffset(page.data!.next_offset!)}>
            下一页
          </Button>
        )}
      </div>
      {picked.length > 0 && (
        <ul aria-label="已选原文">
          {picked.map((chunk) => (
            <li key={chunk.chunk_id}>
              {choices.some((item) => item.id !== chunk.source_id && item.filename === chunk.title)
                ? `${chunk.title} · 资料 ${chunk.source_id.slice(-6)}`
                : chunk.title}{" "}
              · 第 {(chunk.chunk_index ?? 0) + 1} 段
              <Button
                disabled={previewMutation.isPending}
                tone="ghost"
                onClick={() => toggle(chunk)}
              >
                移除此段
              </Button>
            </li>
          ))}
        </ul>
      )}
      {!allCurrent && <p role="alert">已选资料有变化，请移除不可用的片段后重新选择。</p>}
      <Button
        disabled={
          previewMutation.isPending ||
          !allCurrent ||
          new Set(exact.map((ref) => ref.doc_id)).size < 2
        }
        onClick={() => previewMutation.mutate()}
      >
        预览发送的原文
      </Button>
      {previewMutation.isError && <p role="alert">{agentErrorMessage(previewMutation.error)}</p>}
      {preview && previewMatches && (
        <>
          <ResearchExcerptPreviewCard preview={preview} />
          <Button onClick={() => onAttach(exact, preview)}>用这些原文向导演提问</Button>
        </>
      )}
    </Disclosure>
  );
}
