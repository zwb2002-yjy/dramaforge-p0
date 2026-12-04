import { Bookmark } from "lucide-react";
import "./knowledge-desk.css";
import { useContext, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Button, Disclosure } from "../../components/ui";
import { getSelectedWorkspaceId } from "../../lib/navigationPreferences";
import { StudioSelection } from "../../components/workstation/StudioSelection";
import { focusProjectDirector } from "../../components/workstation/projectNavigation";
import { ContentFields } from "../research/ResearchContent";
import {
  knowledgeUses,
  listProjectKnowledgeReferences,
  readFixedKnowledge,
  setKnowledgeReferenceAttached,
  type KnowledgeReference,
} from "../research/api";

const statuses: Record<string, string> = {
  published: "可使用",
  restricted: "使用受限",
  withdrawn: "知识已撤回",
  unavailable: "版本不可用",
};

function useFixedRevision(entryId: string, revisionId: string) {
  return useQuery({
    queryKey: ["knowledge", "fixed-revision", entryId, revisionId],
    queryFn: ({ signal }) => readFixedKnowledge(entryId, revisionId, signal),
    retry: false,
  });
}

function ReferenceRow({
  row,
  change,
  pending,
}: {
  row: KnowledgeReference;
  change: (row: KnowledgeReference, attached: boolean) => void;
  pending: boolean;
}) {
  const revision = useFixedRevision(row.knowledge_entry_id, row.knowledge_revision_id);
  const studio = useContext(StudioSelection);
  function selectForDirector() {
    const data = revision.data;
    if (
      !data ||
      !studio ||
      row.detached_at ||
      row.allowed_use !== "external_processing" ||
      row.availability !== "published" ||
      !data.allowed_uses.includes("research") ||
      data.shared_content_state !== "complete"
    )
      return;
    studio.showAttachment({
      label: `项目固定知识 · ${data.title} · 版本 ${data.number}`,
      knowledge_ref: {
        reference_id: row.id,
        revision_id: data.id,
        content_hash: data.content_hash,
      },
      body: data.body,
      prompt: "请解释这份已发布知识，指出仍需核实的内容。",
    });
    focusProjectDirector();
  }
  return (
    <li>
      <div className="knowledge-ref-heading">
        <Bookmark size={16} aria-hidden="true" />
        <strong>
          {revision.data?.title ?? (revision.isError ? "版本读取失败" : "正在读取固定版本…")}
        </strong>
      </div>
      <p className="knowledge-ref-state">
        {revision.data && <>版本 {revision.data.number} · </>}
        {knowledgeUses[row.allowed_use] ?? row.allowed_use}
        {" · "}
        {row.detached_at ? "已解除" : (statuses[row.availability] ?? row.availability)}
      </p>
      {revision.data && (
        <Disclosure title="查看固定内容" compact lazy>
          <ContentFields value={revision.data.body} />
        </Disclosure>
      )}
      {studio &&
        !row.detached_at &&
        row.availability === "published" &&
        (row.allowed_use === "external_processing" ? (
          <Button
            tone="ghost"
            disabled={
              revision.data?.shared_content_state !== "complete" ||
              !revision.data?.allowed_uses.includes("research")
            }
            onClick={selectForDirector}
          >
            附到导演对话
          </Button>
        ) : (
          <p>如需发送给导演，请另行选择允许外部模型处理的项目引用。</p>
        ))}
      <Button
        tone="ghost"
        disabled={pending || (!!row.detached_at && row.availability !== "published")}
        onClick={() => change(row, !!row.detached_at)}
      >
        {row.detached_at ? "重新引用" : "解除引用"}
      </Button>
    </li>
  );
}

function ReferenceManager({ projectId }: { projectId: string }) {
  const [refOffset, setRefOffset] = useState(0);
  const client = useQueryClient();
  const key = ["knowledge", "existing-project-references", projectId, refOffset];
  const refs = useQuery({
    queryKey: key,
    queryFn: () => listProjectKnowledgeReferences(projectId, refOffset),
    retry: false,
  });
  const change = useMutation({
    mutationFn: ({ row, attached }: { row: KnowledgeReference; attached: boolean }) =>
      setKnowledgeReferenceAttached(projectId, row, attached, getSelectedWorkspaceId() ?? ""),
    onSuccess: () =>
      client.invalidateQueries({
        queryKey: ["knowledge", "existing-project-references", projectId],
      }),
  });
  return (
    <section>
      {refs.isError && <Alert type="error" description="历史引用读取失败。" />}
      {change.isError && <p role="alert">{change.error.message}</p>}
      {refs.data?.total === 0 && <p>这个项目没有固定过资料版本。</p>}
      <ul className="knowledge-reference-rows" aria-label="本项目固定引用">
        {refs.data?.items.map((row) => (
          <ReferenceRow
            key={row.id}
            row={row}
            pending={change.isPending}
            change={(value, attached) => change.mutate({ row: value, attached })}
          />
        ))}
      </ul>
      {refOffset > 0 && (
        <Button onClick={() => setRefOffset(Math.max(0, refOffset - 10))}>上一页</Button>
      )}
      {refs.data?.next_offset != null && (
        <Button onClick={() => setRefOffset(refs.data!.next_offset!)}>下一页</Button>
      )}
    </section>
  );
}

export function ProjectKnowledgeReferences({ projectId }: { projectId: string }) {
  return (
    <Disclosure title="已固定的资料版本" lazy>
      <ReferenceManager key={projectId} projectId={projectId} />
    </Disclosure>
  );
}
