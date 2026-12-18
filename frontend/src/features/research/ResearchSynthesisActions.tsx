import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Button } from "../../components/ui";
import type { ResearchExcerptPreview, ResearchExcerptRef } from "../../shared/researchExcerpts";
import { readDirectorAgentThread } from "../director/api";
import { CitationLinks } from "../knowledge/SourceExcerptDrawer";
import type { ProjectFileRead } from "../project-files/api";
import { useProjectDirectorThread } from "../director/deliveryGoalQueries";
import type { ResearchRevisionRead } from "./api";
import { ResearchExcerptPicker } from "./ResearchExcerptPicker";

type Suggestion = { text: string; revisionId: string; contentHash: string };

export function ResearchSynthesisActions({
  projectId,
  revision,
  canDraft,
  onAsk,
  onAskExcerpts,
  onDraft,
  files,
}: {
  projectId: string;
  revision: ResearchRevisionRead;
  canDraft: boolean;
  onAsk: () => void;
  onAskExcerpts: (selection: ResearchExcerptRef[], preview: ResearchExcerptPreview) => void;
  onDraft: (suggestion: Suggestion) => void;
  files: ProjectFileRead[];
}) {
  const [open, setOpen] = useState(false);
  const [offset, setOffset] = useState<number>();
  const thread = useProjectDirectorThread(projectId, open);
  const validThread =
    thread.data?.scope_type === "project" && thread.data.scope_entity_id === projectId
      ? thread.data.id
      : null;
  const messages = useQuery({
    queryKey: ["research-synthesis-suggestions", projectId, validThread, offset ?? "recent"],
    queryFn: ({ signal }) => readDirectorAgentThread(projectId, validThread!, offset, signal),
    enabled: open && Boolean(validThread),
    retry: false,
  });
  const replies =
    messages.data?.messages.filter(
      ({ role, content, research_ref }) =>
        role === "assistant" &&
        content.trim() &&
        content.trim().length <= 20_000 &&
        research_ref?.result_id === revision.result_id &&
        research_ref.revision_id === revision.id &&
        research_ref.content_hash === revision.content_hash,
    ) ?? [];
  return (
    <section aria-label="多资料综合建议">
      <p>
        默认只请导演看这版已整理的研究正文。要比较原文，请另外选段。
        实际发送仍需要各份资料允许本次模型处理。
      </p>
      <div className="df-resource-actions">
        <Button onClick={onAsk}>请导演综合这条研究</Button>
        <Button
          tone="ghost"
          aria-expanded={open}
          onClick={() => {
            setOpen(!open);
            setOffset(undefined);
            if (!open && validThread) void messages.refetch();
          }}
        >
          {open ? "关闭导演建议" : "取回导演建议"}
        </Button>
      </div>
      <ResearchExcerptPicker
        projectId={projectId}
        revision={revision}
        files={files}
        onAttach={onAskExcerpts}
      />
      {open && (
        <>
          {(thread.isLoading || messages.isLoading) && <p role="status">正在查找同版本的回复…</p>}
          {(thread.isError || messages.isError) && (
            <p role="alert">无法读取项目对话。请关闭后重试，您的研究版本不受影响。</p>
          )}
          {replies.length > 0 ? (
            <ul aria-label="这版研究的导演建议">
              {[...replies].reverse().map((reply) => {
                const exact = Boolean(reply.research_ref?.excerpts);
                const hasCitations =
                  new Set(reply.citations?.map(({ doc_id }) => doc_id)).size >= 2;
                return (
                  <li key={reply.id}>
                    {exact && <strong>基于所选原文的建议 · 待核实</strong>}
                    <p className="pre-wrap">{reply.content}</p>
                    {exact && <CitationLinks projectId={projectId} citations={reply.citations} />}
                    {exact && !hasCitations && <p>两份原文依据尚未核对，先不带入草稿。</p>}
                    <Button
                      disabled={!canDraft || (exact && !hasCitations)}
                      onClick={() =>
                        onDraft({
                          text: reply.content.trim(),
                          revisionId: revision.id,
                          contentHash: revision.content_hash,
                        })
                      }
                    >
                      带入修正草稿
                    </Button>
                  </li>
                );
              })}
            </ul>
          ) : (
            (thread.data === null || messages.isSuccess) && (
              <p>这页没有针对当前研究版本的导演回复。旧版本的建议不会填入新稿。</p>
            )
          )}
          {!canDraft && replies.length > 0 && <p>请先保存或清空自己的修正；不会替换现有草稿。</p>}
          {messages.data?.has_previous && (
            <Button
              tone="ghost"
              onClick={() => setOffset(Math.max(0, messages.data.offset - messages.data.limit))}
            >
              查看更早的建议
            </Button>
          )}
        </>
      )}
    </section>
  );
}
