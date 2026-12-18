import { FileUsageHistory } from "./FileUsageHistory";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useContext, useState } from "react";

import { Alert, Badge, Button, Dialog, MetadataList, SectionHeader } from "../../components/ui";
import { AttachToProjectDirector } from "../../components/workstation/StudioSelection";
import "../../components/workstation/resource-browser.css";
import { ApiError } from "../../lib/api";
import { queryKeys } from "../../lib/queryKeys";
import {
  acceptExtraction,
  fetchSourceCapabilities,
  fetchProjectFile,
  fetchSourceRevision,
  listFragments,
  sourceOriginalUrl,
  unlinkSource,
  type ProjectFileRead,
} from "./api";

import { locatorText } from "./locatorText";

const STATUS_LABELS: Record<string, string> = {
  pending: "等待本地解析",
  parsed: "已完成本地解析",
  failed: "解析失败",
};

const COMPONENT_LABELS: Record<string, string> = {
  pdf_text: "PDF 文本层",
  pdf_ocr: "PDF 扫描页 OCR",
  xlsx: "XLSX 表格",
  image_ocr: "图片 OCR",
  audio_transcript: "音频转写",
  video_transcript: "视频音轨转写",
  video_frames: "视频画面取样",
};

function requestKey(prefix: string): string {
  return `${prefix}-${crypto.randomUUID()}`;
}

export type ResearchSource = {
  revision?: string;
  extraction?: string;
  fragment?: string;
  offset?: number;
};

export function ProjectFilesPanel({
  projectId,
  fileId,
  onResearch,
}: {
  projectId: string;
  fileId: string;
  onResearch: (source: ResearchSource) => void;
}) {
  const queryClient = useQueryClient();
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [unlinkTarget, setUnlinkTarget] = useState<ProjectFileRead | null>(null);
  const [unlinkOpen, setUnlinkOpen] = useState(false);

  const files = useQuery({
    queryKey: [...queryKeys.source.files(projectId), fileId],
    queryFn: () => fetchProjectFile(projectId, fileId),
    refetchInterval: (q) => (q.state.data?.status === "pending" ? 2000 : false),
    retry: false,
  });
  const capabilities = useQuery({
    queryKey: queryKeys.source.capabilities(projectId),
    queryFn: () => fetchSourceCapabilities(projectId),
    retry: false,
  });
  const missingComponents = Object.entries(capabilities.data?.components ?? {})
    .filter(([key, ready]) => !ready && key in COMPONENT_LABELS)
    .map(([key]) => COMPONENT_LABELS[key]);

  const selected = files.data;
  const revision = useQuery({
    queryKey: [
      ...queryKeys.source.revision(projectId, selected?.revision_id),
      selected?.attempt,
      selected?.status,
      selected?.current_extraction_id,
    ],
    queryFn: () => fetchSourceRevision(projectId, selected!.revision_id),
    enabled: Boolean(selected?.revision_id),
    retry: false,
  });
  const [page, setPage] = useState<{ extraction: string; offset: number } | null>(null);
  const extractionId = revision.data?.extraction?.id ?? null;
  const extractionLimitations = revision.data?.extraction?.coverage.limitations;
  const speechNotDetected =
    Array.isArray(extractionLimitations) && extractionLimitations.includes("no_speech_detected");
  const attachToDirector = useContext(AttachToProjectDirector);
  const offset = page?.extraction === extractionId ? page.offset : 0;
  const fragments = useQuery({
    queryKey: queryKeys.source.fragments(projectId, extractionId, offset, ""),
    queryFn: () => listFragments(projectId, extractionId!, { limit: 200, offset }),
    enabled: Boolean(extractionId),
    retry: false,
  });

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ["library"] });
    void queryClient.invalidateQueries({ queryKey: queryKeys.source.root(projectId) });
  };

  const acceptance = useMutation({
    mutationFn: (input: { item: ProjectFileRead; action: "retry" | "reparse" }) =>
      acceptExtraction(projectId, input.item.revision_id, input.action, {
        requestKey: requestKey(input.action),
        expectedFileVersion: input.item.version,
        expectedAttempt: input.item.attempt,
        expectedExtractionId: input.item.current_extraction_id,
        processorProfileRevision: capabilities.data?.profile_revision ?? "",
      }),
    onSuccess: (accepted, variables) => {
      setError(null);
      setNotice(
        variables.action === "retry"
          ? `已重新排入本地解析（第 ${accepted.accepted_attempt} 次尝试）。`
          : `已受理重新识别（第 ${accepted.accepted_attempt} 次尝试）；旧解析结果保留到新结果完成。`,
      );
      refresh();
    },
    onError: (caught) => {
      if (caught instanceof ApiError && caught.status === 409) {
        setError("资料已变化或处理器配置已更新，请刷新后重新确认。");
        void queryClient.invalidateQueries({
          queryKey: queryKeys.source.capabilities(projectId),
        });
        refresh();
        return;
      }
      setError(caught instanceof Error ? caught.message : "受理失败");
    },
  });

  const unlink = useMutation({
    mutationFn: (item: ProjectFileRead) => unlinkSource(projectId, item.id, item.version),
    onSuccess: () => {
      setError(null);
      setNotice("已解除关联；原件与历史修订仍然保留。");
      setUnlinkOpen(false);
      refresh();
    },
    onError: (caught) => {
      if (caught instanceof ApiError && caught.status === 409) {
        setError("资料已发生变化，请刷新后重新确认解除关联。");
        setUnlinkOpen(false);
        refresh();
        return;
      }
    },
  });

  return (
    <section className="df-resource-page" aria-label="项目资料">
      {missingComponents.length > 0 && (
        <p className="muted" role="status">
          本机缺少处理组件：{missingComponents.join("、")}。相应格式当前不可识别。
        </p>
      )}

      {notice && <p role="status">{notice}</p>}
      {(error || files.isError) && (
        <Alert
          role="alert"
          type="error"
          showIcon
          description={
            error ?? (files.error instanceof Error ? files.error.message : "无法读取资料")
          }
          action={<Button onClick={() => void files.refetch()}>重试</Button>}
        />
      )}

      <div>
        {selected && (
          <section className="df-resource-reader" aria-label="解析结果">
            <SectionHeader title={selected.filename} />
            <MetadataList
              items={[
                { label: "原件版本", value: `第 ${selected.content_version} 版` },
                {
                  label: "大小",
                  value: new Intl.NumberFormat("zh-CN", { style: "unit", unit: "byte" }).format(
                    selected.byte_size,
                  ),
                },
                {
                  label: "解析状态",
                  value: (
                    <Badge
                      tone={
                        selected.status === "parsed"
                          ? "success"
                          : selected.status === "failed"
                            ? "danger"
                            : "info"
                      }
                    >
                      {STATUS_LABELS[selected.status] ?? selected.status}
                    </Badge>
                  ),
                },
              ]}
            />
            {selected.status === "failed" && (
              <p role="status">解析失败：{selected.error_code ?? "未知原因"}。原件仍保留。</p>
            )}
            {selected.source_available ? (
              <div className="df-resource-actions">
                <a href={sourceOriginalUrl(projectId, selected.revision_id)} download>
                  下载此版本原件
                </a>
                {["failed", "parsed"].includes(selected.status) && (
                  <Button
                    tone="ghost"
                    disabled={acceptance.isPending || !capabilities.data}
                    onClick={() =>
                      acceptance.mutate({
                        item: selected,
                        action: selected.status === "failed" ? "retry" : "reparse",
                      })
                    }
                  >
                    {selected.status === "failed" ? "重试解析" : "重新识别"}
                  </Button>
                )}
                <Button
                  tone="danger"
                  onClick={() => {
                    unlink.reset();
                    setUnlinkTarget(selected);
                    setUnlinkOpen(true);
                  }}
                >
                  解除关联
                </Button>
              </div>
            ) : (
              <p>此原件已解除关联，可继续核对保留的解析记录。</p>
            )}
            <FileUsageHistory projectId={projectId} revisionId={selected.revision_id} />
            {revision.isLoading && <p role="status">正在读取解析状态…</p>}
            {revision.isError && (
              <Alert role="alert" type="error" showIcon description="无法读取解析结果，请重试。" />
            )}
            {revision.data && !revision.data.extraction && (
              <p role="status">
                {selected.status === "failed"
                  ? "本次解析未产生结果，原件保留。"
                  : "尚未产生解析结果。"}
              </p>
            )}
            {revision.data?.extraction && (
              <div className="df-resource-divider">
                <SectionHeader title="证据片段" />
                <p className="muted">
                  {revision.data.extraction.parser_key} · 定位版本{" "}
                  {revision.data.extraction.extraction_schema_version}· 覆盖{" "}
                  {revision.data.extraction.coverage.complete ? "完整" : "部分"} · 尝试{" "}
                  {revision.data.extraction.attempt}
                </p>
                {revision.data.extraction.coverage.complete === false &&
                  typeof revision.data.extraction.coverage.omitted_units === "number" && (
                    <p role="status">
                      {revision.data.extraction.coverage.omitted_units}{" "}
                      个处理单元未覆盖，原件仍可查看。
                    </p>
                  )}
                {speechNotDetected && <p role="status">未识别到语音，未生成转写文本。</p>}
                {selected.source_available &&
                  selected.status === "parsed" &&
                  capabilities.data?.auto_analysis?.enabled === true &&
                  extractionId &&
                  extractionId === selected.current_extraction_id && (
                    <Button
                      onClick={() =>
                        onResearch({ revision: selected.revision_id, extraction: extractionId })
                      }
                    >
                      预览该资料的研究分析
                    </Button>
                  )}
                {fragments.isLoading && <p role="status">正在读取证据片段…</p>}
                <ol aria-label="证据片段">
                  {fragments.data?.items.map((fragment) => (
                    <li key={fragment.id} data-testid="source-fragment">
                      <strong>
                        {locatorText(fragment.locator, fragment.extraction_schema_version)}
                      </strong>
                      <p className="df-resource-prose">{fragment.text_content}</p>
                      {selected.source_available && fragment.source_available && (
                        <Button
                          tone="ghost"
                          onClick={() =>
                            onResearch({
                              revision: selected.revision_id,
                              extraction: fragment.extraction_id,
                              fragment: fragment.id,
                              offset: offset || undefined,
                            })
                          }
                        >
                          引用此段进行研究
                        </Button>
                      )}
                      {attachToDirector &&
                        selected.source_available &&
                        fragment.source_available &&
                        (fragment.locator_kind === "page_region" ||
                          fragment.locator_kind === "image_region") && (
                          <Button
                            tone="ghost"
                            onClick={() => {
                              attachToDirector({
                                part: {
                                  kind: "file",
                                  file_revision_id: selected.revision_id,
                                  source_fragment_id: fragment.id,
                                  expected_content_hash: selected.content_hash,
                                },
                                label:
                                  selected.filename +
                                  " · " +
                                  locatorText(fragment.locator, fragment.extraction_schema_version),
                              });
                            }}
                          >
                            附到导演对话
                          </Button>
                        )}
                      <span className="muted">
                        方法 {fragment.extraction_method} · 处理器 {fragment.processor_ref}
                        {(fragment.limitations ?? []).length > 0
                          ? ` · 复核提示 ${(fragment.limitations ?? []).join("、")}`
                          : ""}
                      </span>
                    </li>
                  ))}
                </ol>
                {fragments.isError && (
                  <Alert
                    type="error"
                    description="未能读取证据片段。"
                    action={<Button onClick={() => void fragments.refetch()}>重新读取</Button>}
                  />
                )}
                {extractionId &&
                  fragments.data &&
                  (offset > 0 || fragments.data.next_offset != null) && (
                    <div aria-label="片段分页">
                      <Button
                        disabled={offset === 0}
                        onClick={() =>
                          setPage({ extraction: extractionId, offset: Math.max(0, offset - 200) })
                        }
                      >
                        上一页
                      </Button>
                      <span>
                        第 {offset + 1}–{offset + fragments.data.items.length} 段，共{" "}
                        {fragments.data.total} 段
                      </span>
                      <Button
                        disabled={fragments.data.next_offset == null}
                        onClick={() => {
                          const next = fragments.data?.next_offset;
                          if (next != null) setPage({ extraction: extractionId, offset: next });
                        }}
                      >
                        下一页
                      </Button>
                    </div>
                  )}
                {fragments.data && fragments.data.items.length === 0 && (
                  <p role="status">本次解析没有可定位的文字片段。</p>
                )}
              </div>
            )}
          </section>
        )}
      </div>
      <Dialog
        title="解除资料关联"
        open={unlinkOpen}
        onClose={() => {
          if (!unlink.isPending) setUnlinkOpen(false);
        }}
        afterClose={() => setUnlinkTarget(null)}
        actions={
          <>
            <Button disabled={unlink.isPending} onClick={() => setUnlinkOpen(false)}>
              取消
            </Button>
            <Button
              tone="danger"
              disabled={unlink.isPending || !unlinkTarget}
              onClick={() => {
                if (unlinkTarget) unlink.mutate(unlinkTarget);
              }}
            >
              确认解除关联
            </Button>
          </>
        }
      >
        <p>
          解除「{unlinkTarget?.filename}」后，项目将无法继续使用这个原件。已有解析和引用记录保留。
        </p>
        {unlink.isError && <p role="alert">{unlink.error.message}</p>}
      </Dialog>
    </section>
  );
}
