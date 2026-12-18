import { useQuery } from "@tanstack/react-query";
import { listWorkspaceModelBindings } from "../../features/model-controls/api";
import { getSelectedWorkspaceId } from "../../lib/navigationPreferences";
import { queryKeys } from "../../lib/queryKeys";
import { Field, Input, Select } from "../ui";
import { MEDIA_LABEL, type MediaKind } from "./providerSetup";

export function ExecutionBindingSelect({
  kind,
  bindingId,
  onChange,
  disabled,
  voiceId,
  onVoiceChange,
}: {
  kind: MediaKind;
  bindingId: string;
  onChange: (id: string) => void;
  disabled?: boolean;
  voiceId?: string;
  onVoiceChange?: (id: string) => void;
}) {
  const workspace = getSelectedWorkspaceId();
  const bindings = useQuery({
    queryKey: queryKeys.model.workspaceBindings(workspace),
    queryFn: () => listWorkspaceModelBindings(workspace!),
    enabled: Boolean(workspace),
  });
  const rows = (Array.isArray(bindings.data) ? bindings.data : []).filter(
    (row) => row.media_type === kind,
  );
  const selected = rows.find((row) => row.id === bindingId);
  const voices = selected?.voice_ids ?? [];
  return (
    <>
      <Field>
        <span>本次{MEDIA_LABEL[kind]}模型</span>
        <Select
          value={bindingId}
          onChange={onChange}
          disabled={disabled}
          options={[
            { value: "", label: "使用项目默认" },
            ...rows.map((row) => ({
              value: row.id,
              label: [row.model_id, row.connection_name].filter(Boolean).join(" · "),
              disabled: !row.enabled,
            })),
          ]}
        />
      </Field>
      {bindings.isError && <p role="alert">可选模型读取失败，请重新读取或打开模型设置。</p>}
      {kind === "voice" && bindingId && onVoiceChange && (
        <Field>
          <span>本次音色</span>
          {voices.length ? (
            <Select
              value={voiceId || undefined}
              disabled={disabled}
              onChange={onVoiceChange}
              options={voices.map((v) => ({ value: v, label: v }))}
            />
          ) : (
            <Input
              value={voiceId ?? ""}
              disabled={disabled}
              onChange={(e) => onVoiceChange(e.target.value)}
              placeholder="输入该语音模型支持的音色 ID"
            />
          )}
        </Field>
      )}
    </>
  );
}
