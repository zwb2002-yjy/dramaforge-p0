import { EventTimeComparison } from "./EventTimeComparison";
import type { ResearchComparisonProps } from "./researchComparisonEvidence";
import { ResearchIdentityComparison } from "./ResearchIdentityComparison";

export function ResearchComparison({
  onSaved,
  ...props
}: Omit<ResearchComparisonProps, "onSaved"> & { onSaved: (notice: string) => void }) {
  if (props.selected.archived_at) return null;
  if (props.selected.kind === "event") {
    return (
      <EventTimeComparison
        {...props}
        onSaved={() => onSaved("已保留两条原文，并保存用户的年代判断。")}
      />
    );
  }
  if (props.selected.kind === "person" || props.selected.kind === "place") {
    return (
      <ResearchIdentityComparison
        {...props}
        onSaved={() => onSaved("已保存同名对照，两个条目仍各自保留。")}
      />
    );
  }
  return null;
}
