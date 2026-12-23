import { Field, Select } from "../../components/ui";
import type { ResearchRevisionRead } from "./api";
import { RevisionDetails } from "./ResearchContent";

import { evidenceOptions, type Citation } from "./researchComparisonEvidence";

export function ComparisonSide({
  projectId,
  revision,
  label,
  choices,
  inputLabel,
  inputId,
  value,
  onChange,
  disabled = false,
}: {
  projectId: string;
  revision: ResearchRevisionRead;
  label: string;
  choices: Citation[];
  inputLabel: string;
  inputId: string;
  value: string;
  onChange: (value: string) => void;
  disabled?: boolean;
}) {
  return (
    <article aria-label={label}>
      <h3>
        {label} · 研究版本 {revision.number}
      </h3>
      <RevisionDetails projectId={projectId} revision={revision} />
      <Field>
        <span>{inputLabel}</span>
        <Select
          id={inputId}
          value={value}
          onChange={onChange}
          options={evidenceOptions(choices)}
          disabled={disabled}
        />
      </Field>
    </article>
  );
}
