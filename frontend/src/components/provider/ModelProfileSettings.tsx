import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import {
  getProjectModelProfile,
  listModelSlots,
  listModels,
  putProjectModelProfile,
  type ProfileBindingInput,
  type ProjectProfileRead,
  type ProjectProfileUpdate,
} from "../../features/model-controls/api";
import { ApiError } from "../../lib/api";
import { queryKeys } from "../../lib/queryKeys";
import { Alert, Button, Disclosure, Field, Select } from "../ui";
import { MediaConfigSection } from "./MediaConfigSection";

export function ModelProfileSettings({ projectId }: { projectId: string }) {
  const profile = useQuery({
    queryKey: queryKeys.model.projectProfile(projectId),
    queryFn: () => getProjectModelProfile(projectId),
    retry: false,
  });
  return (
    <section data-testid="model-profile-settings">
      {profile.isPending && <p role="status">正在读取项目模型配置…</p>}
      {profile.isError && (
        <Alert
          role="alert"
          type="error"
          description="无法读取项目模型配置。"
          action={<Button onClick={() => void profile.refetch()}>重新读取</Button>}
        />
      )}
      {profile.data && (
        <>
          <MediaConfigSection
            key={projectId}
            profile={profile.data}
            configReadFailed={profile.isError}
          />
          <Disclosure title="语言模型" lazy>
            <ProjectPlanningSettings
              key={projectId}
              profile={profile.data}
              configReadFailed={profile.isError}
            />
          </Disclosure>
        </>
      )}
    </section>
  );
}

function ProjectPlanningSettings({
  profile,
  configReadFailed,
}: {
  profile: ProjectProfileRead;
  configReadFailed: boolean;
}) {
  const { project_id: projectId, workspace_id: workspaceId } = profile;
  const queryClient = useQueryClient();
  const [draft, setDraft] = useState<{ version: number; models: Record<string, string> }>();
  const slots = useQuery({
    queryKey: queryKeys.model.slots(),
    queryFn: listModelSlots,
    retry: false,
  });
  const models = useQuery({
    queryKey: queryKeys.model.catalog(workspaceId),
    queryFn: ({ signal }) => listModels(undefined, workspaceId, signal),
    retry: false,
  });

  const save = useMutation({
    retry: false,
    mutationFn: (body: ProjectProfileUpdate) => putProjectModelProfile(projectId, body),
    onSuccess: async (saved) => {
      setDraft(undefined);
      queryClient.setQueryData(queryKeys.model.projectProfile(projectId), saved);
      await queryClient.invalidateQueries({
        queryKey: queryKeys.model.effectiveBindings(projectId),
      });
    },
    onError: async (error) => {
      if (error instanceof ApiError && error.status === 409) {
        await queryClient.invalidateQueries({
          queryKey: queryKeys.model.projectProfile(projectId),
        });
      }
    },
  });

  const stale = draft !== undefined && draft.version !== profile.version;
  const apply = () => {
    if (!draft) return;
    const updated: Record<string, ProfileBindingInput> = {};
    for (const [slot, current] of Object.entries(profile.bindings)) {
      updated[slot] = {
        model_id: current.model_id,
        native_options: current.native_options,
        enabled: current.enabled,
      };
    }
    for (const [slot, modelId] of Object.entries(draft.models)) {
      if (modelId) updated[slot] = { model_id: modelId, enabled: true };
      else delete updated[slot];
    }
    save.mutate({ expected_version: draft.version, bindings: updated });
  };

  if (slots.isError || models.isError) {
    return (
      <Alert
        role="alert"
        type="error"
        description="无法读取可用的语言模型。"
        action={
          <Button
            onClick={() => {
              void slots.refetch();
              void models.refetch();
            }}
          >
            重新读取
          </Button>
        }
      />
    );
  }
  if (slots.isPending || models.isPending) return <p role="status">正在读取语言模型…</p>;

  return (
    <>
      {slots.data.map((slot) => {
        const value = draft?.models[slot.id] ?? profile.bindings?.[slot.id]?.model_id ?? "";
        const options = models.data
          .filter(
            (model) =>
              (model.available &&
                model.source === "workspace" &&
                model.capabilities.includes("text.generate")) ||
              model.id === value,
          )
          .map((model) => ({
            value: model.id,
            label: model.display_name,
            disabled: !model.available,
          }));
        if (value && !options.some((option) => option.value === value)) {
          options.push({ value, label: "已保存模型 · 当前不可用", disabled: true });
        }
        return (
          <Field key={slot.id}>
            <span>{slot.display_name}</span>
            <Select
              aria-label={slot.display_name}
              value={value}
              disabled={stale || save.isPending}
              options={[{ value: "", label: "未单独设置" }, ...options]}
              onChange={(id) => {
                save.reset();
                setDraft((previous) => ({
                  version: previous?.version ?? profile.version,
                  models: { ...previous?.models, [slot.id]: id },
                }));
              }}
            />
          </Field>
        );
      })}
      <Button
        tone="primary"
        disabled={!draft || stale || save.isPending || configReadFailed}
        onClick={apply}
      >
        保存语言模型
      </Button>
      {stale && (
        <Button
          onClick={() => {
            setDraft(undefined);
            save.reset();
          }}
        >
          放弃本次修改并加载最新配置
        </Button>
      )}
      {save.isSuccess && <p role="status">语言模型已保存。</p>}
      {save.isError && <Alert type="error" description={save.error.message} />}
    </>
  );
}
