import { EgressSummary } from "../../components/EgressSummary";
import { Alert, Button, MetadataList } from "../../components/ui";
import type { AnalysisPreviewRead } from "./api";

function modelIdOf(preview: AnalysisPreviewRead): string {
  const identity = preview.model_identity as { model_id?: string } | null | undefined;
  return identity?.model_id ?? "不可用";
}

export function ResearchAnalysisPreview({
  preview,
  accepting,
  onConfirm,
}: {
  preview: AnalysisPreviewRead;
  accepting: boolean;
  onConfirm: () => void;
}) {
  return (
    <div aria-label="分析预览结果">
      {preview.egress && <EgressSummary egress={preview.egress} />}
      <MetadataList
        items={[
          { label: "指纹", value: preview.preview_fingerprint.slice(0, 12) },
          { label: "模型", value: modelIdOf(preview) },
          { label: "最大调用", value: String(preview.max_model_calls) },
          {
            label: "缺失类别",
            value: preview.missing_categories.length ? preview.missing_categories.join("、") : "无",
          },
        ]}
      />
      {preview.blockers.length > 0 ? (
        <Alert type="warning" description={`阻断：${preview.blockers.join("、")}`} />
      ) : (
        <Button disabled={accepting} onClick={onConfirm}>
          确认分析
        </Button>
      )}
    </div>
  );
}
