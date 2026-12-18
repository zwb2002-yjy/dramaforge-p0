import { useMutation, useQuery } from "@tanstack/react-query";
import { useState } from "react";

import { Alert, Button, Disclosure, Field, Select } from "../../components/ui";
import { queryKeys } from "../../lib/queryKeys";
import { appendResearchRevision, readResearchRevision, type ResearchRevisionRead } from "./api";
import { ComparisonSide } from "./ResearchComparisonFields";
import { evidenceCandidate, type ResearchComparisonProps } from "./researchComparisonEvidence";

type Decision = "different" | "unknown";

function originalCitations(revision: ResearchRevisionRead) {
  return revision.citations.filter(
    (citation) => citation.source_available && citation.claim_key === "root",
  );
}

export function ResearchIdentityComparison(props: ResearchComparisonProps) {
  const label = props.selected.kind === "person" ? "人物" : "地点";
  return (
    <Disclosure title={`对照同名${label}`} lazy>
      <IdentityComparison {...props} label={label} />
    </Disclosure>
  );
}

function IdentityComparison({
  projectId,
  selected,
  current,
  entries,
  hasUnsavedCorrection,
  onSaved,
  label,
}: ResearchComparisonProps & { label: string }) {
  const [otherId, setOtherId] = useState("");
  const [firstId, setFirstId] = useState("");
  const [secondId, setSecondId] = useState("");
  const [decision, setDecision] = useState<Decision | "">("");
  const candidates = entries
    .filter(
      (result) =>
        result.kind === selected.kind &&
        result.id !== selected.id &&
        !result.archived_at &&
        result.current_revision_id &&
        result.current,
    )
    .sort(
      (a, b) =>
        Number(b.current?.summary === selected.current?.summary) -
        Number(a.current?.summary === selected.current?.summary),
    );
  const otherResult = candidates.find(({ id }) => id === otherId);
  const otherRevision = otherResult?.current_revision_id ?? null;
  const other = useQuery({
    queryKey: queryKeys.research.revision(projectId, otherRevision),
    queryFn: () => readResearchRevision(projectId, otherRevision!),
    enabled: Boolean(otherRevision),
    retry: false,
  });
  const left = originalCitations(current);
  const right = other.data ? originalCitations(other.data) : [];
  const first = left.find(({ id }) => id === firstId);
  const second = right.find(({ id }) => id === secondId);
  const sameVersion = Boolean(
    first && second && first.file_revision_id === second.file_revision_id,
  );
  const ready = Boolean(
    first &&
    second &&
    !sameVersion &&
    other.data?.id === otherRevision &&
    other.data?.result_id === otherResult?.id &&
    decision &&
    selected.current_revision_id === current.id &&
    !hasUnsavedCorrection,
  );
  const save = useMutation({
    mutationFn: () => {
      if (!ready || !first || !second || !other.data) {
        throw new Error("请先核对两份原文再保存判断。");
      }
      return appendResearchRevision(projectId, selected.id, {
        requestKey: `research-identity:${crypto.randomUUID()}`,
        expectedVersion: selected.version,
        baseRevisionId: current.id,
        verification: "user_asserted",
        citations: current.citations
          .filter(({ claim_key }) => claim_key !== "identity")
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
          identity_review: {
            decision,
            evidence: [evidenceCandidate(first, current), evidenceCandidate(second, other.data)],
          },
        },
      });
    },
    onSuccess: onSaved,
  });
  return (
    <section aria-label={`同名${label}对照`}>
      <p>名称相同不等于同一{label}。核对两条原文后，可记录为不同或待确认；不合并记录。</p>
      <Field>
        <span>{`另一条${label}记录`}</span>
        <Select
          id="research-identity-other"
          value={otherId}
          disabled={save.isPending}
          onChange={(value) => {
            setOtherId(value);
            setSecondId("");
            setDecision("");
            save.reset();
          }}
          options={[
            { value: "", label: `选择另一条${label}记录` },
            ...candidates.map(({ id, current: version }) => ({
              value: id,
              label: `${version?.summary || label} · 条目 ${id.slice(-6)}`,
            })),
          ]}
        />
      </Field>
      {!candidates.length && <p>请先从另一份原文保存另一条{label}记录。</p>}
      {other.isError && <Alert type="warning" description="另一条研究版本暂不可读。" />}
      {other.data && (
        <>
          <div className="df-resource-compare">
            <ComparisonSide
              projectId={projectId}
              revision={current}
              label="第一条记录"
              choices={left}
              inputLabel="第一份原文依据"
              inputId="research-identity-first"
              value={firstId}
              disabled={save.isPending}
              onChange={(value) => {
                setFirstId(value);
                setDecision("");
                save.reset();
              }}
            />
            <ComparisonSide
              projectId={projectId}
              revision={other.data}
              label="第二条记录"
              choices={right}
              inputLabel="第二份原文依据"
              inputId="research-identity-second"
              value={secondId}
              disabled={save.isPending}
              onChange={(value) => {
                setSecondId(value);
                setDecision("");
                save.reset();
              }}
            />
          </div>
          {(!left.length || !right.length) && (
            <p>身份仍待确认。请先给两条记录各补一份可读的原文依据。</p>
          )}
          {sameVersion && <p>同一原件不能当作两份证据。</p>}
          <Field>
            <span>人工判断</span>
            <Select
              id="research-identity-decision"
              value={decision}
              disabled={!first || !second || sameVersion || save.isPending}
              onChange={(value) => {
                if (value === "different" || value === "unknown" || value === "") {
                  setDecision(value);
                  save.reset();
                }
              }}
              options={[
                { value: "", label: "选择判断" },
                { value: "different", label: `不同${label}，分别保留` },
                { value: "unknown", label: "依据不足，身份待确认" },
              ]}
            />
          </Field>
          {hasUnsavedCorrection && <p>请先保存或清除已有正文修改。</p>}
          <Button disabled={!ready || save.isPending} onClick={() => save.mutate()}>
            保存判断为新版本
          </Button>
          {save.error && <Alert type="warning" description={save.error.message} />}
        </>
      )}
    </section>
  );
}
