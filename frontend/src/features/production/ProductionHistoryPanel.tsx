import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
import {
  Button,
  Dialog,
  Disclosure,
  MetadataList,
  RecordItem,
  RecordList,
  ExternalLink,
} from "../../components/ui";
import { RunStatusBadge } from "../../components/shared/RunStatusBadge";
import { artifactContentUrl } from "../../lib/api";
import { formatFileSize } from "../../lib/formatMedia";
import { historyCopy as copy } from "./historyCopy";
import { queryKeys } from "../../lib/queryKeys";
import { zhNode } from "../../lib/zh";
import {
  fetchArtifactHistory,
  fetchCandidateBranchHistory,
  fetchRunHistory,
  requestCancelProductionRun,
  type ProductionRunPage,
} from "./api";

/** History is explicit and paged: mounting a monitor never downloads it. */
export function ProductionHistoryPanel({
  projectId,
  active = true,
}: {
  projectId: string;
  active?: boolean;
}) {
  return <ProjectHistory key={projectId} projectId={projectId} active={active} />;
}

function ProjectHistory({ projectId, active }: { projectId: string; active: boolean }) {
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(false);
  const [kind, setKind] = useState<"runs" | "artifacts" | "branches">("runs");
  const [cursors, setCursors] = useState<Array<string | null>>([null]);
  const [page, setPage] = useState(0);
  const [confirm, setConfirm] = useState<{ id: string; label: string } | null>(null);
  const [receiptId, setReceiptId] = useState<string | null>(null);
  const [cancelError, setCancelError] = useState<string | null>(null);
  const submitting = useRef(false);
  const cancel = useMutation({
    mutationFn: (id: string) => requestCancelProductionRun(projectId, id),
    retry: false,
    onSuccess: (receipt, id) => {
      if (
        receipt.id !== id ||
        !["cancel_requested", "completed_after_cancel", "cancelled"].includes(receipt.status)
      ) {
        setCancelError("无法核实取消回执，请刷新历史核对。");
        return;
      }
      queryClient.setQueriesData<ProductionRunPage>(
        { queryKey: queryKeys.production.runHistory(projectId) },
        (prev) =>
          prev && {
            ...prev,
            items: prev.items.map((r) => (r.id === id ? { ...r, status: receipt.status } : r)),
          },
      );
      setReceiptId(id);
    },
    onError: () => setCancelError("未能确认取消结果，请刷新历史查看当前任务状态。"),
    onSettled: () => {
      submitting.current = false;
      setConfirm(null);
      void queryClient.invalidateQueries({ queryKey: queryKeys.production.runHistory(projectId) });
      void queryClient.invalidateQueries({ queryKey: queryKeys.production.summary(projectId) });
    },
  });
  const cursor = cursors[page] ?? null;
  const runs = useQuery({
    queryKey: [...queryKeys.production.runHistory(projectId), cursor],
    queryFn: ({ signal }) => fetchRunHistory(projectId, cursor, signal),
    enabled: active && open && kind === "runs" && Boolean(projectId),
    refetchInterval: (q) =>
      active &&
      open &&
      kind === "runs" &&
      q.state.data?.items.some((r) => r.status === "cancel_requested")
        ? 2500
        : false,
  });
  const artifacts = useQuery({
    queryKey: [...queryKeys.production.artifactHistory(projectId), cursor],
    queryFn: ({ signal }) => fetchArtifactHistory(projectId, cursor, signal),
    enabled: active && open && kind === "artifacts" && Boolean(projectId),
  });
  const branches = useQuery({
    queryKey: [...queryKeys.production.candidateHistory(projectId), cursor],
    queryFn: ({ signal }) => fetchCandidateBranchHistory(projectId, cursor, signal),
    enabled: active && open && kind === "branches" && Boolean(projectId),
  });
  const current = { runs, artifacts, branches }[kind];
  const receiptStatus = runs.data?.items.find((run) => run.id === receiptId)?.status;
  function changeKind(next: "runs" | "artifacts" | "branches") {
    setKind(next);
    setPage(0);
    setCursors([null]);
  }
  return (
    <section aria-label="生产历史" data-testid="production-history">
      <Button aria-expanded={open} onClick={() => setOpen(!open)}>
        {open ? "收起任务历史" : "查看任务历史与媒体结果"}
      </Button>
      {open && (
        <div>
          <div
            className="df-section-actions"
            role="group"
            aria-label="历史记录类型"
            title={copy.bounded}
          >
            <Button aria-pressed={kind === "runs"} onClick={() => changeKind("runs")}>
              {copy.runs}
            </Button>
            <Button aria-pressed={kind === "artifacts"} onClick={() => changeKind("artifacts")}>
              {copy.artifacts}
            </Button>
            <Button aria-pressed={kind === "branches"} onClick={() => changeKind("branches")}>
              候选分支历史
            </Button>
            <Button
              onClick={() => {
                setPage(0);
                setCursors([null]);
                void queryClient.invalidateQueries({
                  queryKey: [
                    ...{
                      runs: queryKeys.production.runHistory,
                      artifacts: queryKeys.production.artifactHistory,
                      branches: queryKeys.production.candidateHistory,
                    }[kind](projectId),
                    null,
                  ],
                  exact: true,
                });
              }}
            >
              {copy.refresh}
            </Button>
          </div>
          {cancelError && <p role="alert">{cancelError}</p>}
          {kind === "runs" && receiptStatus === "cancel_requested" && (
            <p role="status">已请求取消，正在等候执行端确认。</p>
          )}
          {kind === "runs" && receiptStatus === "completed_after_cancel" && (
            <p role="status">任务在请求取消后完成，结果已保留。</p>
          )}
          {kind === "runs" && receiptStatus === "cancelled" && <p role="status">任务已取消。</p>}
          {confirm && (
            <Dialog
              open
              title="取消制作任务"
              onClose={() => {
                if (!cancel.isPending) setConfirm(null);
              }}
              actions={
                <>
                  <Button disabled={cancel.isPending} onClick={() => setConfirm(null)}>
                    返回
                  </Button>
                  <Button
                    tone="danger"
                    disabled={cancel.isPending}
                    onClick={() => {
                      if (submitting.current) return;
                      submitting.current = true;
                      cancel.mutate(confirm.id);
                    }}
                  >
                    确认取消
                  </Button>
                </>
              }
            >
              <p>
                取消「{confirm.label}
                」的本次执行？已经提交给模型的操作可能仍然完成，已有回执和结果会保留。
              </p>
            </Dialog>
          )}
          {current.isPending && <p role="status">正在读取历史…</p>}
          {current.isError && <p role="alert">历史读取失败，请重试；这不代表没有记录。</p>}
          {current.data?.items.length === 0 && <p>暂无历史记录。</p>}
          {kind === "runs" && (
            <RecordList aria-label="任务历史列表">
              {runs.data?.items.map((run) => (
                <RecordItem
                  key={run.id}
                  title={zhNode(run.node_key)}
                  status={<RunStatusBadge status={run.status} />}
                  meta={copy.attempt(run.attempt_no)}
                  actions={
                    ["queued", "running"].includes(run.status) ? (
                      <Button
                        tone="ghost"
                        disabled={cancel.isPending}
                        onClick={() => {
                          setCancelError(null);
                          setReceiptId(null);
                          setConfirm({ id: run.id, label: zhNode(run.node_key) });
                        }}
                      >
                        取消任务
                      </Button>
                    ) : undefined
                  }
                >
                  <Disclosure title={copy.details} compact>
                    <code>{run.id}</code>
                  </Disclosure>
                </RecordItem>
              ))}
            </RecordList>
          )}
          {kind === "artifacts" && (
            <RecordList aria-label="媒体结果历史">
              {artifacts.data?.items.map((artifact) => (
                <RecordItem
                  key={artifact.id}
                  title={artifact.mime_type}
                  meta={formatFileSize(artifact.byte_size)}
                  actions={
                    artifact.storage_state === "available" ? (
                      <ExternalLink
                        type="text"
                        href={artifactContentUrl(projectId, artifact.id)}
                        target="_blank"
                        rel="noreferrer"
                      >
                        {copy.view}
                      </ExternalLink>
                    ) : (
                      <span className="muted">{copy.unavailable}</span>
                    )
                  }
                >
                  <Disclosure title={copy.details} compact>
                    <MetadataList
                      items={[
                        { label: copy.artifactId, value: artifact.id },
                        { label: copy.hash, value: artifact.content_hash },
                      ]}
                    />
                  </Disclosure>
                </RecordItem>
              ))}
            </RecordList>
          )}
          {kind === "branches" && (
            <RecordList aria-label="候选分支历史">
              {branches.data?.items.map((branch) => (
                <RecordItem key={branch.id} title={branch.name} meta={branch.status}>
                  <Disclosure title="查看原始分支记录" compact>
                    <MetadataList
                      items={[
                        { label: "分支身份", value: branch.id },
                        { label: "原始镜头", value: branch.source_shot_id ?? "—" },
                        { label: "原提交标识", value: branch.idempotency_key ?? "—" },
                        { label: "原模型", value: branch.selected_model ?? "—" },
                        { label: "来源素材", value: branch.source_artifact_ids.join("、") || "—" },
                        {
                          label: "候选素材",
                          value: branch.candidate_artifact_ids.join("、") || "—",
                        },
                        { label: "采纳镜头", value: branch.adopted_shot_ids.join("、") || "—" },
                        { label: "决定时间", value: branch.decided_at ?? "—" },
                      ]}
                    />
                    <pre>
                      {JSON.stringify(
                        {
                          parameters: branch.parameters,
                          comparison: branch.comparison,
                          promoted_run_id: branch.promoted_run_id,
                          promoted_artifact_id: branch.promoted_artifact_id,
                          downstream_run_ids: branch.downstream_run_ids,
                          runs: branch.runs,
                        },
                        null,
                        2,
                      )}
                    </pre>
                  </Disclosure>
                </RecordItem>
              ))}
            </RecordList>
          )}
          <nav className="df-section-actions" aria-label="历史分页">
            <Button disabled={page === 0 || current.isFetching} onClick={() => setPage(page - 1)}>
              上一页
            </Button>
            <span>第 {page + 1} 页</span>
            <Button
              disabled={!current.data?.next_cursor || current.isFetching || current.isError}
              onClick={() => {
                const next = current.data?.next_cursor;
                if (next) {
                  setCursors([...cursors.slice(0, page + 1), next]);
                  setPage(page + 1);
                }
              }}
            >
              下一页
            </Button>
          </nav>
        </div>
      )}
    </section>
  );
}
