import { useMutation, useQuery } from "@tanstack/react-query";
import { useState } from "react";

import { Alert, Button, Disclosure, Field, Select, Textarea } from "../../components/ui";
import { queryKeys } from "../../lib/queryKeys";
import { appendResearchRevision, readResearchRevision } from "./api";
import { ComparisonSide } from "./ResearchComparisonFields";
import { evidenceCandidate, type ResearchComparisonProps } from "./researchComparisonEvidence";

type Phase = "first_build" | "rebuild" | "other";
type Choice = "first" | "second" | "unknown";
type Relation = "" | "same_stage" | "different" | "unsure";

const phases = [
  { value: "", label: "选择事件阶段" },
  { value: "first_build", label: "初建" },
  { value: "rebuild", label: "复建" },
  { value: "other", label: "其他明确事件" },
];

export function EventTimeComparison(props: ResearchComparisonProps) {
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
}: ResearchComparisonProps) {
  const [comparisonId, setComparisonId] = useState("");
  const [firstId, setFirstId] = useState("");
  const [secondId, setSecondId] = useState("");
  const [relation, setRelation] = useState<Relation>("");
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
  const direct = (citations: typeof current.citations) =>
    citations.filter(
      (cite) => cite.source_available && (cite.claim_key === "root" || cite.claim_key === "time"),
    );
  const left = direct(current.citations);
  const right = other.data ? direct(other.data.citations) : [];
  const first = left.find((cite) => cite.id === firstId);
  const second = right.find((cite) => cite.id === secondId);
  const tooClose = first && second && first.file_revision_id === second.file_revision_id;
  const disagreement = relation === "different" || relation === "unsure";
  const ready = Boolean(
    alternate &&
    other.data?.id === alternateRevision &&
    other.data?.result_id === alternate.id &&
    first &&
    second &&
    !tooClose &&
    selected.current_revision_id === current.id &&
    !hasUnsavedCorrection &&
    (disagreement ||
      (relation === "same_stage" &&
        stage &&
        choice &&
        (choice === "unknown" || /^[1-9][0-9]{3}$/u.test(year)))),
  );
  const save = useMutation({
    mutationFn: () => {
      if (!ready || !other.data || !first || !second) throw new Error("请先完成有依据的对照");
      const evidence = [evidenceCandidate(first, current), evidenceCandidate(second, other.data)];
      return appendResearchRevision(projectId, selected.id, {
        requestKey: `research-${disagreement ? "event-stage" : "time"}:${crypto.randomUUID()}`,
        expectedVersion: selected.version,
        baseRevisionId: current.id,
        verification: "user_asserted",
        citations: disagreement
          ? []
          : current.citations
              .filter(({ claim_key }) => claim_key !== "event_stage")
              .map(
                ({
                  source_fragment_id,
                  file_revision_id,
                  claim_key,
                  locator_override,
                  quoted_text,
                }) => ({
                  source_fragment_id,
                  file_revision_id,
                  claim_key,
                  locator_override,
                  quoted_text,
                }),
              ),
        body: {
          ...current.body,
          ...(disagreement
            ? {
                event_stage_review: {
                  evidence,
                  decision: relation === "different" ? "different" : "unknown",
                },
              }
            : {
                time_review: {
                  stage,
                  evidence,
                  choice,
                  year: choice === "unknown" ? null : year,
                },
              }),
        },
      });
    },
    onSuccess: onSaved,
  });

  function resetJudgment() {
    setRelation("");
    setStage("");
    setChoice("");
    setYear("");
    save.reset();
  }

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
          disabled={save.isPending}
          onChange={(id) => {
            setComparisonId(id);
            setSecondId("");
            resetJudgment();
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
            <ComparisonSide
              projectId={projectId}
              revision={current}
              label="第一条说法"
              choices={left}
              inputLabel="第一条引文"
              inputId="research-time-first-citation"
              value={firstId}
              disabled={save.isPending}
              onChange={(id) => {
                setFirstId(id);
                resetJudgment();
              }}
            />
            <ComparisonSide
              projectId={projectId}
              revision={other.data}
              label="第二条说法"
              choices={right}
              inputLabel="第二条引文"
              inputId="research-time-second-citation"
              value={secondId}
              disabled={save.isPending}
              onChange={(id) => {
                setSecondId(id);
                resetJudgment();
              }}
            />
          </div>
          {!left.length || !right.length ? (
            <p>两条事件都需要可读的固定原文引用，才能保存对照判断。</p>
          ) : null}
          {tooClose && <p>请选择两个不同的原件版本。</p>}
          <Field>
            <span>这两条说法的关系</span>
            <Select
              id="research-time-relation"
              value={relation}
              disabled={save.isPending}
              onChange={(value) => {
                if (
                  value === "" ||
                  value === "same_stage" ||
                  value === "different" ||
                  value === "unsure"
                ) {
                  setRelation(value);
                  save.reset();
                }
              }}
              options={[
                { value: "", label: "先核对身份和事件阶段" },
                { value: "same_stage", label: "同一地点、同一事件阶段" },
                { value: "different", label: "不同事件阶段，例如初建和复建" },
                { value: "unsure", label: "阶段待确认" },
              ]}
            />
          </Field>
          {disagreement && (
            <>
              <p>分开保留这两条说法，不合并、不补写年份。</p>
              {Boolean(current.body.time_review) && (
                <p>本次对照不覆盖已保存的年代判断。若两者冲突，请先分别核对出处。</p>
              )}
              <Button disabled={!ready || save.isPending} onClick={() => save.mutate()}>
                保存阶段对照为新版本
              </Button>
            </>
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
              <Button disabled={!ready || save.isPending} onClick={() => save.mutate()}>
                保存年代判断为新版本
              </Button>
            </>
          )}
          {hasUnsavedCorrection && <p>请先保存或清空正在编辑的修正。</p>}
          {save.error && <Alert type="warning" description={save.error.message} />}
        </>
      )}
    </section>
  );
}
