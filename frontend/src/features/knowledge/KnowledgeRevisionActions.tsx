import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button, Dialog } from "../../components/ui";
import { queryKeys } from "../../lib/queryKeys";
import {
  listKnowledgeRevisions,
  readFixedKnowledge,
  withdrawKnowledgeEntry,
  type KnowledgeRevisionRead,
} from "../research/api";
import { ContentFields } from "../research/ResearchContent";
import { requestKey, type LibraryItem } from "./libraryApi";

export function KnowledgeRevisionActions({
  item,
  workspaceId,
  refresh,
}: {
  item: LibraryItem;
  workspaceId: string;
  refresh: () => Promise<unknown>;
}) {
  const client = useQueryClient();
  const [compare, setCompare] = useState(false);
  const [withdrawKey, setWithdrawKey] = useState<string | null>(null);
  const withdraw = useMutation({
    retry: false,
    mutationFn: (key: string) =>
      withdrawKnowledgeEntry(item.source_id, {
        requestKey: key,
        expectedVersion: item.version,
        workspaceId,
      }),
    onSuccess: async () => {
      setWithdrawKey(null);
      await Promise.all([
        refresh(),
        client.invalidateQueries({ queryKey: queryKeys.knowledge.root() }),
      ]);
    },
  });
  return (
    <>
      <Button onClick={() => setCompare(true)}>版本比较</Button>
      {item.status === "published" && (
        <Button
          onClick={() => {
            withdraw.reset();
            setWithdrawKey(requestKey());
          }}
        >
          撤回发布
        </Button>
      )}
      {compare && (
        <RevisionComparison
          item={item}
          workspaceId={workspaceId}
          onClose={() => setCompare(false)}
        />
      )}
      {withdrawKey && (
        <Dialog
          open
          title="撤回发布"
          onClose={() => {
            if (!withdraw.isPending) setWithdrawKey(null);
          }}
          actions={
            <Button
              tone="primary"
              disabled={withdraw.isPending}
              onClick={() => withdraw.mutate(withdrawKey)}
            >
              确认撤回
            </Button>
          }
        >
          <p>撤回「{item.title}」后，该条目将从共享检索中移除。</p>
          {withdraw.isError && <p role="alert">{withdraw.error.message}</p>}
        </Dialog>
      )}
    </>
  );
}

function RevisionComparison({
  item,
  workspaceId,
  onClose,
}: {
  item: LibraryItem;
  workspaceId: string;
  onClose: () => void;
}) {
  const [offset, setOffset] = useState(0);
  const [comparison, setComparison] = useState<KnowledgeRevisionRead | null>(null);
  const current = useQuery({
    queryKey: ["library-current-revision", workspaceId, item.source_id, item.revision_id],
    queryFn: ({ signal }) => readFixedKnowledge(item.source_id, item.revision_id, signal),
    retry: false,
  });
  const history = useQuery({
    queryKey: ["library-revisions", workspaceId, item.source_id, item.revision_id, offset],
    queryFn: ({ signal }) => listKnowledgeRevisions(item.source_id, offset, signal),
    retry: false,
  });
  const choices = history.data?.items.filter((revision) => revision.id !== item.revision_id) ?? [];
  const previous = comparison ?? choices[0];
  return (
    <Dialog open title="知识版本比较" size="wide" onClose={onClose}>
      {(current.isPending || history.isPending) && <p role="status">正在读取版本…</p>}
      {(current.isError || history.isError) && <p role="alert">无法读取版本。</p>}
      {history.isSuccess && !choices.length && !offset && <p>暂无其他版本。</p>}
      {!!choices.length && (
        <label>
          对比版本{" "}
          <select
            value={previous?.id ?? ""}
            onChange={(event) => {
              setComparison(choices.find((revision) => revision.id === event.target.value) ?? null);
            }}
          >
            {choices.map((revision) => (
              <option key={revision.id} value={revision.id}>
                版本 {revision.number}
              </option>
            ))}
          </select>
        </label>
      )}
      {(offset > 0 || history.data?.next_offset != null) && (
        <div className="knowledge-pager">
          <Button
            disabled={!offset}
            onClick={() => {
              setComparison(null);
              setOffset(Math.max(0, offset - 30));
            }}
          >
            上一页版本
          </Button>
          <Button
            disabled={history.data?.next_offset == null}
            onClick={() => {
              setComparison(null);
              setOffset(history.data!.next_offset!);
            }}
          >
            下一页版本
          </Button>
        </div>
      )}
      {current.data && previous && (
        <div className="knowledge-publish-layout">
          {[current.data, previous].map((revision, index) => (
            <section key={revision.id}>
              <h3>
                {index === 0 ? "当前" : "历史"}版本 {revision.number}
              </h3>
              <p>{revision.title}</p>
              {revision.shared_content_state !== "complete" && <p>部分或全部内容当前不可读取。</p>}
              <ContentFields value={revision.body} />
            </section>
          ))}
        </div>
      )}
    </Dialog>
  );
}
