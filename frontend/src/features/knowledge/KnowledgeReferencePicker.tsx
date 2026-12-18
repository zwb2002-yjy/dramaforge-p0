import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Button, Disclosure, Field, Input, Select } from "../../components/ui";
import { getSelectedWorkspaceId } from "../../lib/navigationPreferences";
import { ContentFields } from "../research/ResearchContent";
import { ProjectKnowledgeReferences } from "./ProjectKnowledgeReferences";
import {
  createKnowledgeReference,
  knowledgeUses,
  listKnowledgeEntries,
  readFixedKnowledge,
  type KnowledgeEntryRead,
} from "../research/api";

const selectableUses = Object.keys(knowledgeUses);

/** Pin one published knowledge revision to this project with an explicit use. */
export function KnowledgeReferencePicker({ projectId }: { projectId: string }) {
  const client = useQueryClient();
  const [keywords, setKeywords] = useState("");
  const [term, setTerm] = useState("");
  const [selected, setSelected] = useState<KnowledgeEntryRead | null>(null);
  const [use, setUse] = useState("creation");

  const entries = useQuery({
    queryKey: ["knowledge", "published-entries", term],
    queryFn: () => listKnowledgeEntries({ status: "published", q: term, limit: 20 }),
    enabled: Boolean(term),
    retry: false,
  });
  const revisionId = selected?.current_revision_id ?? null;
  const revision = useQuery({
    queryKey: ["knowledge", "fixed-revision", selected?.id ?? "", revisionId ?? ""],
    queryFn: ({ signal }) => readFixedKnowledge(selected!.id, revisionId!, signal),
    enabled: Boolean(selected && revisionId),
    retry: false,
  });
  const allowed = (revision.data?.allowed_uses ?? []).filter((item) =>
    selectableUses.includes(item),
  );
  const chosen = allowed.includes(use) ? use : (allowed[0] ?? "creation");
  const pin = useMutation({
    mutationFn: () => {
      const workspaceId = getSelectedWorkspaceId();
      if (!workspaceId) throw new Error("请先选择工作区。");
      if (!selected || !revisionId) throw new Error("请先选择已发布知识。");
      return createKnowledgeReference(
        projectId,
        {
          knowledge_entry_id: selected.id,
          knowledge_revision_id: revisionId,
          allowed_use: chosen,
        },
        workspaceId,
      );
    },
    onSuccess: () => {
      setSelected(null);
      client.invalidateQueries({
        queryKey: ["knowledge", "existing-project-references", projectId],
      });
    },
  });

  return (
    <Disclosure title="知识库引用" lazy>
      <section aria-label="检索已发布知识">
        <Field>
          <span>关键词</span>
          <Input
            aria-label="已发布知识关键词"
            placeholder="检索已发布知识"
            value={keywords}
            onChange={(event) => setKeywords(event.target.value)}
          />
        </Field>
        <Button onClick={() => setTerm(keywords.trim())} disabled={!keywords.trim()}>
          检索已发布知识
        </Button>
        {entries.isError && <Alert type="error" description="已发布知识读取失败。" />}
        {entries.isSuccess && term && entries.data.items.length === 0 && (
          <p>没有找到已发布知识。</p>
        )}
        <ul>
          {entries.data?.items.map((entry) => (
            <li key={entry.id}>
              <Button
                tone="ghost"
                aria-pressed={selected?.id === entry.id}
                onClick={() => {
                  setSelected(entry);
                  pin.reset();
                }}
              >
                {entry.title ?? entry.id}
              </Button>
            </li>
          ))}
        </ul>
        {selected && revision.isError && <Alert type="error" description="固定版本读取失败。" />}
        {selected && revision.data && (
          <section aria-label="待引用知识">
            <h4>{revision.data.title}</h4>
            <ContentFields value={revision.data.body} />
            <Field>
              <span>引用用途</span>
              <Select
                aria-label="引用用途"
                value={chosen}
                onChange={(value) => setUse(value)}
                options={allowed.map((item) => ({ value: item, label: knowledgeUses[item] }))}
              />
            </Field>
            <Button disabled={pin.isPending || allowed.length === 0} onClick={() => pin.mutate()}>
              固定引用到项目
            </Button>
            {allowed.length === 0 && <p>这份知识没有可用于项目引用的用途。</p>}
            {pin.isError && <p role="alert">{pin.error.message}</p>}
            {pin.isSuccess && <p>已固定到本项目。</p>}
          </section>
        )}
        <ProjectKnowledgeReferences projectId={projectId} />
      </section>
    </Disclosure>
  );
}
