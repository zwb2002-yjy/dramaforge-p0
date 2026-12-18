import { useMutation, useQuery } from "@tanstack/react-query";
import { useState } from "react";

import { Alert, Button, Disclosure, Field, Select, Textarea } from "../../components/ui";
import { queryKeys } from "../../lib/queryKeys";
import { appendResearchRevision, readResearchRevision } from "./api";
import type { ResearchResultRead, ResearchRevisionRead } from "./api";
import { RevisionDetails } from "./ResearchContent";

type Citation = ResearchRevisionRead["citations"][number];
type Phase = "first_build" | "rebuild" | "other";
type Choice = "first" | "second" | "unknown";

const phases = [
  { value: "", label: "选择事件阶段" },
  { value: "first_build", label: "初建" },
  { value: "rebuild", label: "复建" },
  { value: "other", label: "其他明确事件" },
];

function evidenceOptions(citations: Citation[]) {
  const available = citations.filter((citation) => citation.source_available);
  return [
    { value: "", label: "选择固定引文" },
    ...available.map((citation, index) => ({
      value: citation.id,
      label: `${citation.filename} · 版本 ${citation.file_version} · 引文 ${index + 1}`,
    })),
  ];
}

function evidenceCandidate(citation: Citation, revision: ResearchRevisionRead) {
  return { revision_id: revision.id, citation_id: citation.id };
}

type TimeComparisonProps = {
  projectId: string;
  selected: ResearchResultRead;
  current: ResearchRevisionRead;
  entries: ResearchResultRead[];
  hasUnsavedCorrection: boolean;
  onSaved: () => void;
};

export function EventTimeComparison(props: TimeComparisonProps) {
  return (
    <Disclosure title="对照事件年代" lazy>
      <TimeComparison {...props} />
    </Disclosure>
  );
}

function TimeComparison({
  projectId,
  selected,
  current,
  entries,
  hasUnsavedCorrection,
  onSaved,
}: TimeComparisonProps) {
  const [comparisonId, setComparisonId] = useState("");
  const [firstId, setFirstId] = useState("");
  const [secondId, setSecondId] = useState("");
  const [relation, setRelation] = useState("");
  const [stage, setStage] = useState<Phase | "">("");
  const [choice, setChoice] = useState<Choice | "">("");
  const [year, setYear] = useState("");
  const alternatives = entries.filter(
    (entry) =>
      entry.kind === "event" && !entry.archived_at && entry.id !== selected.id && entry.current,
  );
  const alternate = alternatives.find((entry) => entry.id === comparisonId);
  const alternateRevision = alternate?.current_revision_id ?? null;
  const other = useQuery({
    queryKey: queryKeys.research.revision(projectId, alternateRevision),
    queryFn: () => readResearchRevision(projectId, alternateRevision!),
    enabled: Boolean(alternateRevision),
    retry: false,
  });
  const first = current.citations.find((cite) => cite.id === firstId && cite.source_available);
  const second = other.data?.citations.find(
    (cite) => cite.id === secondId && cite.source_available,
  );
  const tooClose = first && second && first.file_revision_id === second.file_revision_id;
  const ready =
    alternate &&
    other.data?.id === alternateRevision &&
    first &&
    second &&
    !tooClose &&
    selected.current_revision_id === current.id &&
    !hasUnsavedCorrection &&
    relation === "same_stage" &&
    stage &&
    choice &&
    (choice === "unknown" || /^[1-9][0-9]{3}$/u.test(year));
  const save = useMutation({
    mutationFn: () => {
      if (!ready || !other.data || !first || !second) throw new Error("请先完成有依据的对照");
      return appendResearchRevision(projectId, selected.id, {
        requestKey: `research-time:${crypto.randomUUID()}`,
        expectedVersion: selected.version,
        baseRevisionId: current.id,
        verification: "user_asserted",
        citations: current.citations.map(
          ({ source_fragment_id, file_revision_id, claim_key, locator_override, quoted_text }) => ({
            source_fragment_id,
            file_revision_id,
            claim_key,
            locator_override,
            quoted_text,
          }),
        ),
        body: {
          ...current.body,
          time_review: {
            stage,
            evidence: [evidenceCandidate(first, current), evidenceCandidate(second, other.data)],
            choice,
            year: choice === "unknown" ? null : year,
          },
        },
      });
    },
    onSuccess: onSaved,
  });

  return (
    <section aria-label="事件年代对照">
      <p>
        只有确认是同一地点、同一事件阶段才合并判断。同名不是同一个人或地点，初建与复建分别保留。
      </p>
      <Field>
        <span>另一条事件研究</span>
        <Select
          id="research-time-alternate"
          value={comparisonId}
          onChange={(id) => {
            setComparisonId(id);
            setSecondId("");
            setRelation("");
            setChoice("");
          }}
          options={[
            { value: "", label: "选择事件条目" },
            ...alternatives.map(({ id, current }) => ({
              value: id,
              label: current?.summary || "事件研究",
            })),
          ]}
        />
      </Field>
      {!alternatives.length && <p>先用另一份资料建立带原文引用的事件研究条目。</p>}
      {other.isError && <Alert type="warning" description="另一条研究版本暂不可读。" />}
      {other.data && (
        <>
          <div className="df-resource-compare">
            <article aria-label="第一条说法">
              <h3>第一条说法 · 研究版本 {current.number}</h3>
              <RevisionDetails projectId={projectId} revision={current} />
              <Field>
                <span>第一条引文</span>
                <Select
                  id="research-time-first-citation"
                  value={firstId}
                  onChange={setFirstId}
                  options={evidenceOptions(current.citations)}
                />
              </Field>
            </article>
            <article aria-label="第二条说法">
              <h3>第二条说法 · 研究版本 {other.data.number}</h3>
              <RevisionDetails projectId={projectId} revision={other.data} />
              <Field>
                <span>第二条引文</span>
                <Select
                  id="research-time-second-citation"
                  value={secondId}
                  onChange={setSecondId}
                  options={evidenceOptions(other.data.citations)}
                />
              </Field>
            </article>
          </div>
          {!evidenceOptions(current.citations).slice(1).length ||
          !evidenceOptions(other.data.citations).slice(1).length ? (
            <p>两条事件都需要可读的固定原文引用，才能保存对照判断。</p>
          ) : null}
          {tooClose && <p>请选择两个不同的原件版本。</p>}
          <Field>
            <span>这两条说法的关系</span>
            <Select
              id="research-time-relation"
              value={relation}
              onChange={setRelation}
              options={[
                { value: "", label: "先核对身份和事件阶段" },
                { value: "same_stage", label: "同一地点、同一事件阶段" },
                { value: "different", label: "不同人、不同地点或不同阶段" },
                { value: "unsure", label: "暂不能判断" },
              ]}
            />
          </Field>
          {(relation === "different" || relation === "unsure") && (
            <p>分开保留这两条说法，不合并、不补写年份。</p>
          )}
          {relation === "same_stage" && (
            <>
              <Field>
                <span>共同事件阶段</span>
                <Select
                  id="research-time-stage"
                  value={stage}
                  onChange={(value) => setStage(value as Phase | "")}
                  options={phases}
                />
              </Field>
              <Field>
                <span>人工判断</span>
                <Select
                  id="research-time-choice"
                  value={choice}
                  onChange={(value) => setChoice(value as Choice | "")}
                  options={[
                    { value: "", label: "选择采用或保留未知" },
                    { value: "first", label: "采用第一条引文的年份" },
                    { value: "second", label: "采用第二条引文的年份" },
                    { value: "unknown", label: "年份未知，不作为确定事实使用" },
                  ]}
                />
              </Field>
              {(choice === "first" || choice === "second") && (
                <Field>
                  <span>所选引文写明的四位年份</span>
                  <Textarea
                    id="research-time-year"
                    rows={1}
                    maxLength={4}
                    value={year}
                    onChange={(event) => setYear(event.target.value)}
                  />
                </Field>
              )}
              {hasUnsavedCorrection && <p>请先保存或清空正在编辑的修正。</p>}
              <Button disabled={!ready || save.isPending} onClick={() => save.mutate()}>
                保存年代判断为新版本
              </Button>
              {save.error && <Alert type="warning" description={save.error.message} />}
            </>
          )}
        </>
      )}
    </section>
  );
}
