/** Project cultural research: typed findings, corrections and analysis acceptance. */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo, useState, useContext, useEffect } from "react";

import {
  Alert,
  Badge,
  Button,
  Checkbox,
  Card,
  EmptyState,
  Field,
  MetadataList,
  PageHeader,
  Select,
  SectionHeader,
  Textarea,
} from "../../components/ui";
import { AttachToProjectDirector } from "../../components/workstation/StudioSelection";
import "../../components/workstation/resource-browser.css";
import { ApiError } from "../../lib/api";
import { queryKeys } from "../../lib/queryKeys";
import type { ResearchExcerptPreview, ResearchExcerptRef } from "../../shared/researchExcerpts";
import { readBusinessFlow } from "../director/api";
import { listAllProjectFiles } from "../project-files/api";
import {
  RESEARCH_KINDS,
  acceptAnalysis,
  acceptResearchCandidate,
  appendResearchRevision,
  listAnalyses,
  listResearchResults,
  listResearchRevisions,
  previewAnalysis,
  readAnalysis,
  readResearchRevision,
  restoreResearchRevision,
  type AnalysisPreviewRead,
  type AnalysisInput,
  type ResearchKind,
  type ResearchResultRead,
} from "./api";

import { correctedBody, bodyText } from "./body";

import { RevisionDetails } from "./ResearchContent";
import { ResearchComparison } from "./ResearchComparison";
import { ResearchAnalysisPreview } from "./ResearchAnalysisPreview";
import { ResearchDraftCard } from "./ResearchDraftCard";
import { ResearchSynthesisActions } from "./ResearchSynthesisActions";
import { requestKey, type ResearchSourceLink } from "./researchDraftSources";
import { getSelectedWorkspaceId } from "../../lib/navigationPreferences";
import { KnowledgeReferencePicker } from "../knowledge/KnowledgeReferencePicker";
import {
  KnowledgePublicationDialog,
  type PublicationSnapshot,
} from "../knowledge/KnowledgePublicationDialog";

export function ResearchPanel({
  projectId,
  source,
}: {
  projectId: string;
  source?: ResearchSourceLink;
}) {
  const queryClient = useQueryClient();
  const [kind, setKind] = useState<ResearchKind | "">("");
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [historyRevision, setHistoryRevision] = useState<{
    resultId: string;
    revisionId: string;
    baseVersion: number;
  } | null>(null);
  const [publication, setPublication] = useState<PublicationSnapshot | null>(null);
  const [correctionDraft, setCorrectionDraft] = useState<{
    resultId: string;
    text: string;
    suggestion?: { revisionId: string; contentHash: string };
  } | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [target, setTarget] = useState<{ result_id: string; base_revision_id: string } | null>(
    null,
  );
  const [decision, setDecision] = useState<{
    revisionId: string;
    input: AnalysisInput;
    read: AnalysisPreviewRead;
    requestKey: string;
  } | null>(null);
  const [sourceRevisionId, setSourceRevisionId] = useState<string | null>(source?.revision ?? null);
  const [expectedExtraction, setExpectedExtraction] = useState(source?.extraction);
  const [acceptedFlow, setAcceptedFlow] = useState<{ id: string; revisionId: string } | null>(null);

  const results = useQuery({
    queryKey: queryKeys.research.results(projectId, kind, ""),
    queryFn: () => listResearchResults(projectId, { kind: kind || undefined }),
    retry: false,
  });
  const selected: ResearchResultRead | undefined =
    results.data?.items.find((item) => item.id === selectedId) ?? results.data?.items[0];
  const correction =
    correctionDraft?.resultId === selected?.id ? (correctionDraft?.text ?? "") : "";
  const currentRevision = useQuery({
    queryKey: queryKeys.research.revision(projectId, selected?.current_revision_id),
    queryFn: () => readResearchRevision(projectId, selected!.current_revision_id!),
    enabled: Boolean(selected?.current_revision_id),
    retry: false,
  });

  // A reopened result still knows the file it cites, so the analysis card can
  // start from that citation instead of asking the owner to pick the file again.
  const citationRevision =
    source?.revision ?? currentRevision.data?.citations[0]?.file_revision_id ?? null;
  const effectiveRevisionId = sourceRevisionId ?? citationRevision;
  const flowId = acceptedFlow?.revisionId === effectiveRevisionId ? acceptedFlow.id : null;
  const analysisFlow = useQuery({
    queryKey: ["business-flow", projectId, flowId],
    queryFn: ({ signal }) => readBusinessFlow(projectId, flowId!, signal),
    enabled: Boolean(flowId),
    refetchInterval: (query) => {
      const status = query.state.data?.status;
      return status && ["succeeded", "failed", "cancelled"].includes(status) ? false : 1500;
    },
    retry: false,
  });

  const attachToDirector = useContext(AttachToProjectDirector);
  function attachForDiscussion(
    prompt: string,
    excerpts?: { passages: ResearchExcerptRef[]; preview: ResearchExcerptPreview },
  ) {
    const rev = currentRevision.data;
    if (
      !attachToDirector ||
      !selected ||
      selected.archived_at ||
      !rev?.content_hash ||
      rev.id !== selected.current_revision_id ||
      rev.result_id !== selected.id
    )
      return;
    const discussionBody = { ...rev.body };
    delete discussionBody.identity_review;
    delete discussionBody.event_stage_review;
    attachToDirector({
      label: `研究版本 ${rev.number} · ${selected.current?.summary || "文化研究"}`,
      research_ref: {
        result_id: selected.id,
        revision_id: rev.id,
        content_hash: rev.content_hash,
        ...(excerpts && {
          excerpts: {
            passages: excerpts.passages,
            preview_fingerprint: excerpts.preview.preview_fingerprint,
          },
        }),
      },
      ...(excerpts && { excerptPreview: excerpts.preview }),
      body: excerpts ? {} : discussionBody,
      prompt,
    });
  }
  const revisions = useQuery({
    queryKey: queryKeys.research.revisions(projectId, selected?.id),
    queryFn: () => listResearchRevisions(projectId, selected!.id),
    enabled: Boolean(selected?.id),
    retry: false,
  });
  const historyId =
    historyRevision?.resultId === selected?.id ? historyRevision?.revisionId : undefined;
  const historical = useQuery({
    queryKey: queryKeys.research.revision(projectId, historyId),
    queryFn: () => readResearchRevision(projectId, historyId!),
    enabled: Boolean(historyId),
    retry: false,
  });
  const staleCandidate =
    historical.data?.applied_result_version === null &&
    historical.data.base_revision_id !== selected?.current_revision_id;
  const files = useQuery({
    queryKey: queryKeys.source.files(projectId),
    queryFn: () => listAllProjectFiles(projectId),
    retry: false,
  });
  const analyses = useQuery({
    queryKey: queryKeys.research.analyses(projectId, effectiveRevisionId),
    queryFn: () => listAnalyses(projectId, effectiveRevisionId!),
    enabled: Boolean(effectiveRevisionId),
    retry: false,
  });
  const analysisDetail = useQuery({
    queryKey: queryKeys.research.analysis(projectId, analyses.data?.items[0]?.id),
    queryFn: () => readAnalysis(projectId, analyses.data!.items[0].id),
    enabled: Boolean(analyses.data?.items[0]?.id),
    retry: false,
  });

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: queryKeys.research.root(projectId) });
  };
  useEffect(() => {
    if (["succeeded", "failed"].includes(analysisFlow.data?.status ?? "")) {
      void queryClient.invalidateQueries({ queryKey: queryKeys.research.root(projectId) });
    }
  }, [analysisFlow.data?.status, projectId, queryClient]);
  const parsedFiles = useMemo(
    () => (files.data ?? []).filter((item) => item.status === "parsed" && item.source_available),
    [files.data],
  );
  const effectiveExtraction =
    expectedExtraction ??
    parsedFiles.find((item) => item.revision_id === citationRevision)?.current_extraction_id;
  const sourceFile = parsedFiles.find((item) => item.revision_id === effectiveRevisionId);
  const sourceChanged =
    Boolean(effectiveExtraction && files.isSuccess) &&
    sourceFile?.current_extraction_id !== effectiveExtraction;

  const correct = useMutation({
    mutationFn: (draft: NonNullable<typeof correctionDraft>) => {
      if (
        !selected ||
        draft.resultId !== selected.id ||
        !currentRevision.data ||
        currentRevision.data.id !== selected.current_revision_id
      )
        throw new Error("无法核对当前研究版本，草稿仍然保留。");
      if (
        draft.suggestion &&
        (draft.suggestion.revisionId !== currentRevision.data.id ||
          draft.suggestion.contentHash !== currentRevision.data.content_hash)
      )
        throw new Error("研究版本已更新；请核对保留的草稿，旧建议不会覆盖新版。");
      return appendResearchRevision(projectId, selected.id, {
        requestKey: requestKey("research-correct"),
        expectedVersion: selected.version,
        baseRevisionId: selected.current_revision_id,
        body: correctedBody(
          selected.kind as ResearchKind,
          currentRevision.data.body,
          draft.text.trim(),
        ),
        verification: draft.suggestion ? "unverified" : "user_asserted",
        citations: currentRevision.data.citations.map(
          ({ source_fragment_id, file_revision_id, claim_key, locator_override, quoted_text }) => ({
            source_fragment_id,
            file_revision_id,
            claim_key,
            locator_override,
            quoted_text,
          }),
        ),
      });
    },
    onSuccess: (_, savedDraft) => {
      setError(null);
      setNotice(savedDraft.suggestion ? "已另存为待核实的新版本。" : "已保存用户修正为新版本。");
      setCorrectionDraft((current) => (current === savedDraft ? null : current));
      refresh();
    },
    onError: (caught) => setError(caught instanceof Error ? caught.message : "修正失败"),
  });

  const restore = useMutation({
    mutationFn: () => {
      if (
        !selected ||
        !historical.data ||
        historical.data.result_id !== selected.id ||
        historyRevision?.baseVersion !== selected.version
      )
        throw new Error("请选择要恢复的版本");
      if (historical.data.applied_result_version === null) {
        if (staleCandidate) throw new Error("旧候选只能查看；请根据当前版本重新分析。");
        return acceptResearchCandidate(projectId, selected.id, {
          request_key: requestKey("research-accept"),
          expected_version: selected.version,
          base_revision_id: selected.current_revision_id,
          candidate_revision_id: historical.data.id,
        });
      }
      return restoreResearchRevision(projectId, selected.id, {
        requestKey: requestKey("research-restore"),
        expectedVersion: selected.version,
        baseRevisionId: selected.current_revision_id,
        restoreRevisionId: historical.data.id,
      });
    },
    onSuccess: () => {
      setHistoryRevision(null);
      setError(null);
      setNotice("已保存选定内容为新版本。");
      refresh();
    },
    onError: (caught) => {
      setError(caught instanceof Error ? caught.message : "恢复失败");
      refresh();
    },
  });

  const currentTarget =
    target &&
    !selected?.archived_at &&
    selected?.id === target.result_id &&
    selected.current_revision_id === target.base_revision_id
      ? target
      : null;
  const analysisInput: AnalysisInput | null =
    !sourceChanged && sourceFile?.current_extraction_id
      ? {
          source_extraction_id: sourceFile.current_extraction_id,
          expected_file_version: sourceFile.version,
          category_set: currentTarget && selected ? [selected.kind] : [],
          target_results: currentTarget ? [currentTarget] : [],
        }
      : null;
  const preview =
    decision &&
    decision.revisionId === sourceFile?.revision_id &&
    JSON.stringify(decision.input) === JSON.stringify(analysisInput)
      ? decision.read
      : null;
  const previewMutation = useMutation({
    mutationFn: async () => {
      if (!analysisInput || !sourceFile) throw new Error("请选择已完成本地解析的资料");
      const read = await previewAnalysis(projectId, sourceFile.revision_id, analysisInput);
      return {
        revisionId: sourceFile.revision_id,
        input: analysisInput,
        read,
        requestKey: requestKey("analysis"),
      };
    },
    onSuccess: (value) => {
      setError(null);
      setDecision(value);
      setNotice(null);
    },
    onError: (caught) => setError(caught instanceof Error ? caught.message : "预览失败"),
  });

  const accept = useMutation({
    retry: false,
    mutationFn: () => {
      if (!decision || !preview || preview.blockers.length) throw new Error("请先生成可执行的预览");
      return acceptAnalysis(projectId, decision.revisionId, {
        requestKey: decision.requestKey,
        preview: decision.input,
        previewFingerprint: decision.read.preview_fingerprint,
      });
    },
    onSuccess: (acceptance) => {
      setError(null);
      if (acceptance.flow_instance_id && decision) {
        setAcceptedFlow({ id: acceptance.flow_instance_id, revisionId: decision.revisionId });
      }
      setNotice(`已受理分析（Turn ${acceptance.turn_id.slice(0, 8)}）。`);
      setDecision(null);
      refresh();
    },
    onError: (caught) => {
      if (caught instanceof ApiError && caught.status === 409) {
        setError("预览已过期或存在阻断项，请重新预览。");
        setDecision(null);
        return;
      }
      setError(caught instanceof Error ? caught.message : "受理失败");
    },
  });

  return (
    <section className="df-resource-page df-resource-stack" aria-label="文化研究">
      <PageHeader title="文化研究" description="查看研究条目及原文依据，保存修正或对照历史版本。" />
      {notice && <p role="status">{notice}</p>}
      {error && <Alert type="error" description={error} />}
      <div className="df-resource-browser">
        <section className="df-resource-picker" aria-label="研究条目">
          <SectionHeader title="研究条目" />
          <Field>
            <span>类别</span>
            <Select
              id="research-kind-filter"
              value={kind}
              onChange={(value) => setKind(value as ResearchKind | "")}
              options={[
                { value: "", label: "全部类别" },
                ...RESEARCH_KINDS.map((item) => ({ value: item.value, label: item.label })),
              ]}
            />
          </Field>
          {results.isLoading && <p role="status">正在读取研究条目…</p>}
          {results.data && results.data.items.length === 0 && (
            <EmptyState
              title="还没有研究条目"
              description="可新建条目，或根据已解析资料生成研究建议。"
            />
          )}
          <ul aria-label="研究结果列表">
            {results.data?.items.map((item) => (
              <li key={item.id}>
                <Button
                  tone="ghost"
                  block
                  className="df-resource-select"
                  aria-pressed={selected?.id === item.id}
                  onClick={() => {
                    setSelectedId(item.id);
                  }}
                >
                  <strong>{item.current?.summary || "（无摘要）"}</strong>
                  <span className="muted">
                    {RESEARCH_KINDS.find((entry) => entry.value === item.kind)?.label} · 版本{" "}
                    {item.version}
                  </span>
                </Button>
              </li>
            ))}
          </ul>
        </section>
        <section className="df-resource-reader" aria-label="研究详情">
          {selected && currentRevision.data ? (
            <>
              <SectionHeader title={selected.current?.summary || "研究详情"} />
              <MetadataList
                items={[
                  {
                    label: "类别",
                    value:
                      RESEARCH_KINDS.find((e) => e.value === selected.kind)?.label ?? selected.kind,
                  },
                  { label: "版本", value: String(selected.version) },
                ]}
              />
              <RevisionDetails projectId={projectId} revision={currentRevision.data} />
              <ResearchComparison
                key={`comparison:${currentRevision.data.id}`}
                projectId={projectId}
                selected={selected}
                current={currentRevision.data}
                entries={results.data?.items ?? []}
                hasUnsavedCorrection={Boolean(correction.trim()) || correct.isPending}
                onSaved={(notice) => {
                  setNotice(notice);
                  refresh();
                }}
              />
              {attachToDirector &&
                selected.current_revision_id === currentRevision.data.id &&
                currentRevision.data.content_hash &&
                !selected.archived_at && (
                  <div className="df-resource-actions">
                    <Button onClick={() => attachForDiscussion("请解释这条研究的含义与依据。")}>
                      请导演解释
                    </Button>
                    <Button
                      onClick={() =>
                        attachForDiscussion(
                          "请建议这条研究还可以补充哪些内容，并指出需要核实的地方。",
                        )
                      }
                    >
                      请导演建议补充
                    </Button>
                  </div>
                )}
              {attachToDirector &&
                !selected.archived_at &&
                selected.kind === "summary" &&
                selected.current_revision_id === currentRevision.data.id &&
                currentRevision.data.content_hash &&
                new Set(
                  currentRevision.data.citations
                    .filter(({ source_available }) => source_available)
                    .map(({ file_revision_id }) => file_revision_id),
                ).size >= 2 && (
                  <ResearchSynthesisActions
                    key={currentRevision.data.id}
                    projectId={projectId}
                    revision={currentRevision.data}
                    canDraft={!correction.trim() && !correct.isPending}
                    onAsk={() =>
                      attachForDiscussion(
                        "只根据这版已整理的研究正文提出一条综合修订建议。区分原文记录、推断和仍待核实的问题；不同人物、地点或事件阶段不要仅因同名合并。未见依据的日期留作未知。未读取的引文原文不能说已经核对。不要改写已有版本或启动制作。",
                      )
                    }
                    files={parsedFiles}
                    onAskExcerpts={(passages, preview) =>
                      attachForDiscussion(
                        "只比较本次选中的原文。分别说清楚各资料写了什么、哪里矛盾、哪些缺证待核。不要因同名合并、不补未知年份。逐条引用实际读到的片段，给我一份待核实草稿，不启动制作。",
                        { passages, preview },
                      )
                    }
                    onDraft={({ text, revisionId, contentHash }) => {
                      if (correction.trim() || correct.isPending) return;
                      setCorrectionDraft({
                        resultId: selected.id,
                        text,
                        suggestion: { revisionId, contentHash },
                      });
                      setError(null);
                      setNotice("已带入修正草稿。请核对内容，保存前不会改动研究版本。");
                    }}
                  />
                )}
              <Button
                onClick={() => {
                  const workspaceId = getSelectedWorkspaceId();
                  if (!workspaceId) {
                    setError("请先选择工作区");
                    return;
                  }
                  const revision = currentRevision.data;
                  if (!revision || revision.id !== selected.current_revision_id) return;
                  // Private research associations never become public knowledge relationships.
                  const body = { ...revision.body };
                  delete body.related_person_ids;
                  delete body.related_place_ids;
                  delete body.time_review;
                  delete body.identity_review;
                  delete body.event_stage_review;
                  setPublication({
                    workspaceId,
                    kind: selected.kind as ResearchKind,
                    title: revision.summary.slice(0, 240),
                    body,
                    allowedUses: ["research"],
                    sourceLabel: `来源：研究版本 ${revision.number}`,
                    sourceLinks: [{ project_id: projectId, research_revision_id: revision.id }],
                  });
                }}
              >
                预览发布为知识
              </Button>
              <Field>
                <span>修正内容</span>
                <Textarea
                  id="research-correct-text"
                  value={correction}
                  onChange={(event) => {
                    const text = event.target.value;
                    setCorrectionDraft((current) => ({
                      resultId: selected.id,
                      text,
                      ...(text &&
                        current?.resultId === selected.id &&
                        current.suggestion && {
                          suggestion: current.suggestion,
                        }),
                    }));
                  }}
                  rows={3}
                  placeholder={bodyText(currentRevision.data.body) || "输入修正内容"}
                />
              </Field>
              <Button
                disabled={!correction.trim() || correct.isPending}
                onClick={() => {
                  if (correctionDraft) correct.mutate(correctionDraft);
                }}
              >
                保存修正为新版本
              </Button>
              <div className="df-resource-divider">
                <SectionHeader title="历史版本" />
                <ul aria-label="研究历史版本">
                  {revisions.data?.items.map((revision) => (
                    <li key={revision.id}>
                      <Badge>{revision.origin}</Badge> 版本 {revision.number} ·{" "}
                      {revision.summary || "（无摘要）"}
                      {revision.id !== selected.current_revision_id && (
                        <Button
                          tone="ghost"
                          onClick={() =>
                            setHistoryRevision({
                              resultId: selected.id,
                              revisionId: revision.id,
                              baseVersion: selected.version,
                            })
                          }
                        >
                          查看版本 {revision.number}
                        </Button>
                      )}
                    </li>
                  ))}
                </ul>
                {historyId && (
                  <section aria-label="历史版本对照">
                    {historical.isError && <Alert type="error" description="无法读取历史版本。" />}
                    {historical.data && (
                      <>
                        <div className="df-resource-compare">
                          <article>
                            <h3>当前版本 {currentRevision.data.number}</h3>
                            <RevisionDetails
                              projectId={projectId}
                              revision={currentRevision.data}
                            />
                          </article>
                          <article>
                            <h3>
                              {historical.data.applied_result_version === null
                                ? "研究候选"
                                : "历史版本"}{" "}
                              {historical.data.number}
                            </h3>
                            <RevisionDetails projectId={projectId} revision={historical.data} />
                          </article>
                        </div>
                        {correction.trim() && <p>请先保存或清空正在编辑的修正。</p>}
                        {historyRevision?.baseVersion !== selected.version && (
                          <p>研究已更新，请重新选择版本对照。</p>
                        )}
                        {staleCandidate ? (
                          <p role="status">旧候选只能查看；请根据当前版本重新分析。</p>
                        ) : (
                          historical.data.applied_result_version === null &&
                          selected.kind === "event" &&
                          Boolean(
                            currentRevision.data.body.time_review ||
                            currentRevision.data.body.event_stage_review,
                          ) && <p>采纳会更新待核实的正文；原有年代、阶段判断及对应引文会保留。</p>
                        )}
                        <Button
                          disabled={
                            restore.isPending ||
                            historyRevision?.baseVersion !== selected.version ||
                            staleCandidate ||
                            !!correction.trim() ||
                            historical.data.id === selected.current_revision_id
                          }
                          onClick={() => restore.mutate()}
                        >
                          {historical.data.applied_result_version === null
                            ? "采纳候选为新版本"
                            : "恢复此版本为新版本"}
                        </Button>
                      </>
                    )}
                    <Button tone="ghost" onClick={() => setHistoryRevision(null)}>
                      关闭对照
                    </Button>
                  </section>
                )}
              </div>
            </>
          ) : selected && currentRevision.isError ? (
            <Alert
              type="error"
              description="无法读取所选研究版本。"
              action={<Button onClick={() => void currentRevision.refetch()}>重新读取版本</Button>}
            />
          ) : selected?.current_revision_id ? (
            <p role="status">正在读取所选研究版本…</p>
          ) : selected ? (
            <EmptyState title="暂无可查看的研究版本" />
          ) : results.isError ? (
            <Alert
              type="error"
              description="无法读取研究条目。"
              action={<Button onClick={() => void results.refetch()}>重新读取条目</Button>}
            />
          ) : results.isLoading ? (
            <p role="status">正在读取研究条目…</p>
          ) : (
            <EmptyState title="选择研究条目" description="选择条目后查看正文与引用。" />
          )}
        </section>
      </div>
      <div className="df-resource-compare">
        <ResearchDraftCard
          key={projectId}
          projectId={projectId}
          source={source}
          onError={setError}
          onSaved={(resultId) => {
            setError(null);
            setNotice("已保存研究条目。");
            setSelectedId(resultId);
            refresh();
          }}
        />
        <Card aria-label="机器分析">
          <SectionHeader title="机器分析" />
          <Field>
            <span>资料</span>
            <Select
              id="analysis-source"
              value={effectiveRevisionId ?? ""}
              onChange={(value) => {
                setSourceRevisionId(value || null);
                setExpectedExtraction(undefined);
                setDecision(null);
              }}
              options={[
                { value: "", label: "选择已解析资料" },
                ...parsedFiles.map((item) => ({ value: item.revision_id, label: item.filename })),
              ]}
            />
          </Field>
          {sourceChanged && (
            <Alert
              type="warning"
              description="该资料的解析结果已变化。请重新选择资料后预览当前解析。"
              action={
                sourceFile && (
                  <Button onClick={() => setExpectedExtraction(undefined)}>使用当前解析</Button>
                )
              }
            />
          )}
          {sourceFile && analysisInput && (
            <p className="muted">
              {sourceFile.filename} · 原件第 {sourceFile.content_version} 版 · 解析第{" "}
              {sourceFile.attempt} 次
            </p>
          )}
          {selected?.current_revision_id && !selected.archived_at && (
            <Field>
              <Checkbox
                checked={!!currentTarget}
                disabled={accept.isPending}
                onChange={(e) => {
                  setTarget(
                    e.target.checked
                      ? { result_id: selected.id, base_revision_id: selected.current_revision_id! }
                      : null,
                  );
                  setDecision(null);
                }}
              />
              对当前研究版本生成修改建议
            </Field>
          )}
          {currentTarget && (
            <p>
              再分析目标：{selected?.current?.summary} · 研究版本 {selected?.current?.number}
              。新建议保留为候选。
            </p>
          )}
          <Button
            disabled={!analysisInput || previewMutation.isPending || accept.isPending}
            onClick={() => previewMutation.mutate()}
          >
            分析预览
          </Button>
          {preview && (
            <ResearchAnalysisPreview
              preview={preview}
              accepting={accept.isPending}
              onConfirm={() => accept.mutate()}
            />
          )}
          {analysisFlow.data?.wait_reason === "unknown_submission" && (
            <Alert type="warning" description="分析提交结果未知，系统保留原操作并等待确认。" />
          )}
          {analysisFlow.data?.status === "failed" && (
            <Alert type="warning" description="本次分析未完成。原件和已有研究结果仍可查看。" />
          )}
          {analysisDetail.data && (
            <div aria-label="最近分析">
              <h5>最近分析</h5>
              <MetadataList
                items={[
                  { label: "清单", value: analysisDetail.data.id.slice(0, 8) },
                  { label: "结果数", value: String(analysisDetail.data.results.length) },
                  {
                    label: "覆盖",
                    value:
                      analysisDetail.data.coverage.complete === true
                        ? "已处理所确认的来源范围"
                        : "仍有来源未覆盖",
                  },
                ]}
              />
            </div>
          )}
        </Card>
      </div>
      <KnowledgeReferencePicker projectId={projectId} />
      {publication && (
        <KnowledgePublicationDialog
          snapshot={publication}
          onClose={() => setPublication(null)}
          onPublished={() => {
            setPublication(null);
            setError(null);
            setNotice("已发布到文化知识库。");
          }}
        />
      )}
    </section>
  );
}
