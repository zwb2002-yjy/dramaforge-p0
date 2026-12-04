import { useRef, useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { Button, Field, Input, Textarea } from "../../components/ui";
import { Drawer } from "../../components/ui/Drawer";
import { apiSend, fetchCsrf } from "../../lib/api";
import { listKnowledgeRevisions, readKnowledgeEntry, type ResearchKind } from "../research/api";
import { bodyText, correctedBody } from "../research/body";
import { requestKey, type LibraryItem, type LibraryPermission } from "./libraryApi";

type OriginalText = { kind: ResearchKind; body: Record<string, unknown> };
type EditorProps = {
  item?: LibraryItem;
  workspaceId: string;
  onClose: () => void;
  onSaved: (id: string) => void;
};

export function LibraryEditor(props: EditorProps) {
  const { item } = props;
  const original = useQuery({
    queryKey: ["library-edit", props.workspaceId, item?.source_id, item?.revision_id],
    queryFn: async (): Promise<OriginalText> => {
      const [entry, revisions] = await Promise.all([
        readKnowledgeEntry(item!.source_id),
        listKnowledgeRevisions(item!.source_id),
      ]);
      const version = revisions.items.find((r) => r.id === item!.revision_id);
      if (
        !version ||
        version.shared_content_state !== "complete" ||
        entry.current_revision_id !== version.id
      )
        throw new Error("资料已更新或原文不可编辑，请重新打开。");
      return { kind: entry.kind as ResearchKind, body: version.body };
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
  const [text, setText] = useState(original ? bodyText(original.body) : "");
  const [tagText, setTagText] = useState(item?.tags?.join("，") ?? "");
  const [permission, setPermission] = useState<LibraryPermission>(
    item?.permission ?? "ai_reference",
  );
  const attempt = useRef<{ signature: string; key: string } | null>(null);
  const save = useMutation({
    retry: false,
    mutationFn: async () => {
      const kind = original?.kind ?? "summary";
      const body = item?.has_original
        ? original!.body
        : correctedBody(kind, original?.body ?? { schema_version: 1 }, text.trim());
      const payload = {
        title: title.trim(),
        body,
        tags: [
          ...new Set(
            tagText
              .split(/[,，、]/)
              .map((t) => t.trim())
              .filter(Boolean),
          ),
        ],
        ...(item
          ? { expected_version: item.version }
          : { workspace_id: workspaceId, kind, allow_ai: permission === "ai_reference" }),
      };
      const signature = JSON.stringify(payload);
      if (attempt.current?.signature !== signature)
        attempt.current = { signature, key: requestKey() };
      const path = item
        ? `/api/v1/knowledge/entries/${item.source_id}/revisions`
        : "/api/v1/knowledge/entries";
      return apiSend<{ entry_id: string }>(
        "POST",
        path,
        { ...payload, request_key: attempt.current.key },
        await fetchCsrf(),
        undefined,
        workspaceId,
      );
    },
    onSuccess: (receipt) => onSaved(receipt.entry_id),
  });
  return (
    <form
      className="library-form"
      onSubmit={(e) => {
        e.preventDefault();
        if (!save.isPending) save.mutate();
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
        <Button
          type="submit"
          tone="accent"
          disabled={save.isPending || !title.trim() || (!item?.has_original && !text.trim())}
        >
          保存
        </Button>
        <Button onClick={onClose} disabled={save.isPending}>
          取消
        </Button>
      </div>
    </form>
  );
}
