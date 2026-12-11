import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import {
  listWorkspaceModelBindings,
  putProjectModelProfile,
  type ProjectProfileRead,
  type ProjectProfileUpdate,
} from "../../features/model-controls/api";
import { ApiError } from "../../lib/api";
import { queryKeys } from "../../lib/queryKeys";
import { ActionLink, Alert, Button, Card, Field, Input, Select } from "../ui";
import { literalLabel, parameterLabel } from "./modelKnowledge";

const PURPOSES = [
  { id: "image", bindingPurpose: "keyframe", label: "图片默认" },
  { id: "video", bindingPurpose: "video", label: "视频默认" },
  { id: "voice", bindingPurpose: "voice", label: "语音默认" },
] as const;

const UNSELECTED = "__unselected__";

type MediaUpdate = NonNullable<ProjectProfileUpdate["media"]>;
type VoiceOptions = NonNullable<NonNullable<MediaUpdate["voice"]>["options"]>;

function editableVoiceOptions(options: Record<string, unknown> | undefined): VoiceOptions {
  return {
    voice_id: typeof options?.voice_id === "string" ? options.voice_id : undefined,
  };
}

export function MediaConfigSection({
  profile,
  configReadFailed = false,
}: {
  profile: ProjectProfileRead;
  configReadFailed?: boolean;
}) {
  const { project_id: projectId, workspace_id: workspaceId } = profile;
  const queryClient = useQueryClient();
  const [draft, setDraft] = useState<{ version: number; choices: MediaUpdate } | null>(null);
  const bindings = useQuery({
    queryKey: queryKeys.model.workspaceBindings(workspaceId),
    queryFn: () => listWorkspaceModelBindings(workspaceId),
    retry: false,
  });
  const needsReview = profile.migration_state === "needs_review";
  const choices = draft?.choices ?? {};
  const stale = draft != null && draft.version !== profile.version;
  const complete = !needsReview || PURPOSES.every(({ id }) => id in choices);
  const save = useMutation({
    retry: false,
    mutationFn: (update: ProjectProfileUpdate) => putProjectModelProfile(projectId, update),
    onSuccess: async (saved) => {
      setDraft(null);
      queryClient.setQueryData(queryKeys.model.projectProfile(projectId), saved);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: queryKeys.model.executionPreflight(projectId) }),
        queryClient.invalidateQueries({ queryKey: queryKeys.model.effectiveBindings(projectId) }),
        queryClient.invalidateQueries({ queryKey: queryKeys.shot.voiceOptions(projectId) }),
        queryClient.invalidateQueries({
          queryKey: queryKeys.model.generationOptionsRoot(projectId),
        }),
      ]);
    },
    onError: async (error) => {
      if (error instanceof ApiError && error.status === 409) {
        await queryClient.invalidateQueries({
          queryKey: queryKeys.model.projectProfile(projectId),
        });
      }
    },
  });

  const edit = (patch: MediaUpdate) => {
    save.reset();
    setDraft((previous) => ({
      version: previous?.version ?? profile.version,
      choices: { ...previous?.choices, ...patch },
    }));
  };

  const savedMedia = profile.media ?? {};
  const voice = "voice" in choices ? choices.voice : savedMedia.voice;
  const voiceId = voice?.model_binding_id;
  const voiceOptions = editableVoiceOptions(voice?.options);
  const voices = bindings.data?.find((item) => item.id === voiceId)?.voice_ids ?? [];

  return (
    <Card aria-label="项目媒体默认">
      <h3>项目媒体默认</h3>
      {bindings.isError && (
        <Alert
          role="alert"
          type="error"
          description="无法读取可用模型。"
          action={<Button onClick={() => void bindings.refetch()}>重新读取模型</Button>}
        />
      )}
      {needsReview && (
        <Alert
          type="warning"
          description={
            <>
              <p>请核对旧配置，逐项选择模型或明确留下空项。</p>
              {Boolean(profile.configuration_conflicts?.length) && (
                <ul>
                  {profile.configuration_conflicts?.map((item, index) => {
                    const binding = bindings.data?.find(({ id }) => id === item.model_binding_id);
                    const name = binding
                      ? [binding.model_id, binding.connection_name].filter(Boolean).join(" · ")
                      : item.model_id;
                    const parameters = Object.entries(item.parameters ?? {});
                    return (
                      <li key={index}>
                        {PURPOSES.find(({ id }) => id === item.purpose)?.label ?? item.purpose}
                        {item.reason === "saved_project_default" ? "（已保存）" : "（旧记录）"}
                        {name ? ` · ${name}` : ""}
                        {parameters.map(
                          ([key, value]) => ` · ${parameterLabel(key)} ${literalLabel(value)}`,
                        )}
                        {item.has_saved_parameters && "。请在需要的镜头重新核对并保存参数。"}
                      </li>
                    );
                  })}
                </ul>
              )}
            </>
          }
        />
      )}
      {PURPOSES.map(({ id, bindingPurpose, label }) => {
        const saved = savedMedia[id];
        const choice = id in choices ? choices[id] : needsReview ? undefined : saved;
        const value =
          choice?.model_binding_id ?? (choice === undefined && needsReview ? UNSELECTED : "");
        const options = (bindings.data ?? [])
          .filter((item) => item.media_type === id && item.purpose === bindingPurpose)
          .map((item) => ({
            value: item.id,
            label: [item.model_id, item.connection_name].filter(Boolean).join(" · "),
            disabled: !item.enabled,
          }));
        if (
          saved?.status === "unavailable" ||
          (saved && !options.some((item) => item.value === saved.model_binding_id))
        ) {
          const savedLabel = [saved.display_name, saved.connection_display_name]
            .filter(Boolean)
            .join(" · ");
          const index = options.findIndex((item) => item.value === saved.model_binding_id);
          const option = {
            value: saved.model_binding_id,
            label: `${savedLabel || "已保存模型"} · 当前不可用`,
            disabled: true,
          };
          if (index < 0) options.push(option);
          else options[index] = option;
        }
        return (
          <Field key={id} id={`project-${id}-default`}>
            <span>{label}</span>
            <Select
              aria-label={label}
              value={value}
              disabled={bindings.isPending || save.isPending || stale}
              onChange={(bindingId) =>
                edit({ [id]: bindingId ? { model_binding_id: bindingId } : null })
              }
              options={[
                ...(needsReview ? [{ value: UNSELECTED, label: "请选择", disabled: true }] : []),
                { value: "", label: "未配置" },
                ...options,
              ]}
            />
          </Field>
        );
      })}
      {voiceId && (
        <Field>
          <span>默认音色</span>
          {voices.length ? (
            <Select
              aria-label="默认音色"
              value={voiceOptions.voice_id ?? ""}
              disabled={
                save.isPending ||
                stale ||
                (savedMedia.voice?.status === "unavailable" && !("voice" in choices))
              }
              onChange={(value) =>
                edit({
                  voice: {
                    model_binding_id: voiceId,
                    options: { ...voiceOptions, voice_id: value || undefined },
                  },
                })
              }
              options={[
                { value: "", label: "模型默认音色" },
                ...voices.map((id) => ({ value: id, label: id })),
              ]}
            />
          ) : (
            <Input
              aria-label="默认音色"
              value={voiceOptions.voice_id ?? ""}
              disabled={
                save.isPending ||
                stale ||
                (savedMedia.voice?.status === "unavailable" && !("voice" in choices))
              }
              onChange={(event) =>
                edit({
                  voice: {
                    model_binding_id: voiceId,
                    options: { ...voiceOptions, voice_id: event.target.value || undefined },
                  },
                })
              }
              placeholder="音色 ID（选填）"
            />
          )}
        </Field>
      )}
      {bindings.isSuccess && !bindings.data.some((item) => item.enabled) && (
        <p>
          <ActionLink
            to="/projects/$projectId"
            params={{ projectId }}
            search={(previous) => ({ ...previous, settings: "models", settingsProject: undefined })}
          >
            前往平台模型设置接入服务
          </ActionLink>
        </p>
      )}
      <div className="toolbar">
        <Button
          type="button"
          tone="primary"
          disabled={
            !bindings.isSuccess ||
            !draft ||
            stale ||
            !complete ||
            save.isPending ||
            configReadFailed ||
            (needsReview && !profile.review_fingerprint)
          }
          onClick={() => {
            if (!draft) return;
            save.mutate({
              expected_version: draft.version,
              media: draft.choices,
              ...(needsReview && profile.review_fingerprint
                ? { resolve_configuration: { review_fingerprint: profile.review_fingerprint } }
                : {}),
            });
          }}
        >
          {needsReview ? "确认并保存三项默认" : "保存媒体默认"}
        </Button>
        {stale && (
          <Button
            type="button"
            onClick={() => {
              setDraft(null);
              save.reset();
            }}
          >
            放弃本次修改并加载最新配置
          </Button>
        )}
      </div>
      {stale && <p role="status">项目配置已更新，本次修改仍保留。</p>}
      {save.isSuccess && <p role="status">媒体默认已保存。</p>}
      {save.isError && <Alert type="error" description={save.error.message} />}
    </Card>
  );
}
