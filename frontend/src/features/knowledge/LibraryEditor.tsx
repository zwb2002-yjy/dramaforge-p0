import { useRef, useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { Button, Field, Input, Textarea } from "../../components/ui";
import { Drawer } from "../../components/ui/Drawer";
import {
  appendKnowledgeRevision,
  createKnowledgeEntry,
  knowledgeUses,
  readFixedKnowledge,
  readKnowledgeEntry,
  type KnowledgeRevisionRead,
  type ResearchKind,
} from "../research/api";
import { KnowledgePublicationDialog, type PublicationSnapshot } from "./KnowledgePublicationDialog";
import { bodyText, correctedBody } from "../research/body";
import { requestKey, type LibraryItem, type LibraryPermission } from "./libraryApi";

type OriginalText = { kind: ResearchKind; revision: KnowledgeRevisionRead };
type EditorProps = {
  item?: LibraryItem;
  workspaceId: string;
  onClose: () => void;
  onSaved: (id: string, operation: "save_draft" | "publish") => void;
};

export function LibraryEditor(props: EditorProps) {
  const { item } = props;
  const original = useQuery({
    queryKey: ["library-edit", props.workspaceId, item?.source_id, item?.revision_id],
    queryFn: async ({ signal }): Promise<OriginalText> => {
      const [entry, version] = await Promise.all([
        readKnowledgeEntry(item!.source_id),
        readFixedKnowledge(item!.source_id, item!.revision_id, signal),
      ]);
      if (
        !version ||
        version.shared_content_state !== "complete" ||
        entry.current_revision_id !== version.id
      )
        throw new Error("资料已更新或原文不可编辑，请重新打开。");
      return { kind: entry.kind as ResearchKind, revision: version };
    },
    enabled: Boolean(item),
    retry: false,
  });
  return (
    <Drawer open title={item ? "编辑知识条目" : "写知识条目"} onClose={props.onClose}>
      {item && original.isPending ? (
        <p role="status">正在读取原文…</p>
      ) : original.isError ? (
        <p role="alert">{original.error.message}</p>
      ) : (
        <TextForm {...props} original={original.data} />
      )}
    </Drawer>
  );
}

function TextForm({
  item,
  workspaceId,
  original,
  onClose,
  onSaved,
}: EditorProps & { original?: OriginalText }) {
  const [title, setTitle] = useState(item?.title ?? "");
  const [text, setText] = useState(original ? bodyText(original.revision.body) : "");
  const [tagText, setTagText] = useState(item?.tags?.join("，") ?? "");
  const [permission, setPermission] = useState<LibraryPermission>(
    item?.permission ?? "ai_reference",
  );
  const [preview, setPreview] = useState<PublicationSnapshot | null>(null);
  const attempt = useRef<{ signature: string; key: string } | null>(null);
  const canSaveDraft = item?.status !== "published";
  function snapshot(): PublicationSnapshot {
    const kind = original?.kind ?? "summary";
    const previous = original?.revision;
    return {
      workspaceId,
      kind,
      title: title.trim(),
      body: item?.has_original
        ? original!.revision.body
        : correctedBody(kind, previous?.body ?? { schema_version: 1 }, text.trim()),
      tags: [
        ...new Set(
          tagText
            .split(/[,，、]/)
            .map((tag) => tag.trim())
            .filter(Boolean),
        ),
      ],
      allowedUses: previous?.allowed_uses ?? Object.keys(knowledgeUses),
      publicSourceNotes: previous?.public_source_notes,
      ...(item
        ? { entry: { id: item.source_id, version: item.version } }
        : { allowAi: permission === "ai_reference" }),
    };
  }
  const save = useMutation({
    retry: false,
    mutationFn: (content: PublicationSnapshot) => {
      const signature = JSON.stringify(content);
      if (attempt.current?.signature !== signature)
        attempt.current = { signature, key: requestKey() };
      const input = {
        ...content,
        requestKey: attempt.current.key,
        operation: "save_draft" as const,
      };
      return content.entry
        ? appendKnowledgeRevision(content.entry.id, {
            ...input,
            expectedVersion: content.entry.version,
          })
        : createKnowledgeEntry(input);
    },
    onSuccess: (receipt) => onSaved(receipt.entry_id, "save_draft"),
  });
  const invalid = save.isPending || !title.trim() || (!item?.has_original && !text.trim());
  return (
    <>
      <form
        className="library-form"
        onSubmit={(e) => {
          e.preventDefault();
          if (!invalid && canSaveDraft) save.mutate(snapshot());
        }}
      >
        <Field>
          标题
          <Input value={title} maxLength={240} onChange={(e) => setTitle(e.target.value)} />
        </Field>
        {!item?.has_original && (
          <Field>
            正文
            <Textarea value={text} rows={12} onChange={(e) => setText(e.target.value)} />
          </Field>
        )}
        <Field>
          标签
          <Input
            value={tagText}
            placeholder="用逗号分隔"
            onChange={(e) => setTagText(e.target.value)}
          />
        </Field>
        {!item && (
          <label>
            使用范围{" "}
            <select
              value={permission}
              onChange={(e) => setPermission(e.target.value as LibraryPermission)}
            >
              <option value="ai_reference">允许 AI 引用</option>
              <option value="internal_only">仅内部存档</option>
            </select>
          </label>
        )}
        {save.isError && <p role="alert">{save.error.message}</p>}
        <div className="knowledge-actions">
          {canSaveDraft && (
            <Button type="submit" disabled={invalid}>
              保存草稿
            </Button>
          )}
          <Button
            type="button"
            tone="accent"
            disabled={invalid}
            onClick={() => setPreview(snapshot())}
          >
            预览发布
          </Button>
          <Button onClick={onClose} disabled={save.isPending}>
            取消
          </Button>
        </div>
      </form>
      {preview && (
        <KnowledgePublicationDialog
          snapshot={preview}
          onClose={() => setPreview(null)}
          onPublished={(id) => onSaved(id, "publish")}
        />
      )}
    </>
  );
}
