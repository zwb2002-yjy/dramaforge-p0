import { useMutation, useQuery } from "@tanstack/react-query";
import { useRef, useState } from "react";
import { EgressSummary } from "../../components/EgressSummary";
import { Alert, Button, Disclosure, Field, Select } from "../../components/ui";
import { listWorkspaceModelBindings } from "../model-controls/api";
import { ApiError, apiSend, fetchCsrf } from "../../lib/api";
import { executionModelBlockerLabel } from "../../lib/modelResolutionLabels";
import { getSelectedWorkspaceId } from "../../lib/navigationPreferences";
import { queryKeys } from "../../lib/queryKeys";
import type { components } from "../../shared/api/generated";
import { agentErrorCode } from "./agentPanelLabels";
import { deliveryGoalPath } from "./deliveryGoalQueries";

type Plan = components["schemas"]["PlanRead"];
type Goal = components["schemas"]["RunRead"];
const bindingLabel = (model: { model_id: string; connection_name?: string | null }) =>
  [model.model_id, model.connection_name].filter(Boolean).join(" · ");

export function FilmModelChoiceSummary({
  plan,
  showEgress = false,
}: {
  plan: Plan;
  showEgress?: boolean;
}) {
  const revision = plan.film_revision;
  const change = revision?.changes[0];
  const flowKey = revision?.model_choice_flow_key;
  const episode = plan.complete_film?.episodes.find(
    (item) => item.episode_number === change?.episode_number,
  );
  const generation = episode?.generations?.find((item) => item.key === change?.generation_key);
  const facts =
    generation &&
    episode &&
    episode.steps.some(
      (step) => step.flow_key === flowKey && step.generation_key === generation.key,
    )
      ? episode.generation_facts[generation.key]
      : undefined;
  const workspace = getSelectedWorkspaceId();
  const models = useQuery({
    queryKey: queryKeys.model.workspaceBindings(workspace),
    queryFn: () => listWorkspaceModelBindings(workspace!),
    enabled: Boolean(workspace && facts),
    retry: false,
  });
  if (!facts || !generation || !episode || !("draft_shot" in generation)) return null;
  const chosen = models.data?.find((item) => item.id === facts.binding_id);
  return (
    <>
      <p>
        第 {episode.episode_number} 集 · 第 {generation.draft_shot.scene_number} 场第{" "}
        {generation.draft_shot.shot_number} 镜 · 更换为{" "}
        {chosen ? bindingLabel(chosen) : facts.model_id}
        {facts.model_revision && "（修订 " + facts.model_revision + "）"}
        。原参考素材和输出规格不变。
      </p>
      {showEgress && <EgressSummary egress={facts.egress} />}
    </>
  );
}

const availableStages = {
  image_keyframe: { media: "image", purpose: "keyframe", label: "画面" },
  video: { media: "video", purpose: "video", label: "视频" },
} as const;

const filmModelChoiceErrors: Record<string, string> = {
  FILM_MODEL_CHOICE_EXISTING_EXECUTION: "有相关制作步骤已经开始或结果待核实，请先查看原任务。",
  FILM_MODEL_CHOICE_UNRELATED_CHANGE: "其他生成项也发生了变化，请重新核对完整方案。",
  FILM_MODEL_CHOICE_INPUT_CHANGED:
    "更换这个模型还会改变参考、输出规格或资料交付方式，请单独核对改稿范围。",
  FILM_MODEL_CHOICE_UNSUPPORTED: "这项制作不能在这里改选模型。",
  MASTER_RUN_PLAN_STALE: "方案已变化，请重新读取当前方案。",
  MASTER_RUN_STATE_CONFLICT: "请在方案确认前，或暂停制作后更换模型。",
  MODEL_INPUT_COMBINATION_UNSUPPORTED: "所选模型不支持这项制作所用的参考和生成方式。",
  COMPLETE_FILM_REFERENCE_TRANSPORT_UNSUPPORTED: "所选模型没有本方案要求的参考图片传输方式。",
  SOURCE_USE_BLOCKED: "现有素材未获准交给这个模型处理。",
  EGRESS_DESTINATION_REQUIRED: "所选模型尚缺已核对的处理位置。",
  EGRESS_LOCATION_UNVERIFIED: "尚未确认所选模型的处理位置。",
};

function previewFailure(error: unknown) {
  if (!(error instanceof ApiError)) return "暂时无法核对新预览，请重新读取方案。";
  const code = agentErrorCode(error) ?? "";
  return filmModelChoiceErrors[code] ?? executionModelBlockerLabel(code);
}

export function FilmModelChoices({
  projectId,
  goal,
  plan,
  disabled,
  onBusy,
  onPreview,
}: {
  projectId: string;
  goal: Goal;
  plan: Plan;
  disabled: boolean;
  onBusy: (busy: boolean) => void;
  onPreview: () => Promise<unknown>;
}) {
  const [open, setOpen] = useState(false);
  const [slotId, setSlot] = useState("");
  const [bindingId, setBinding] = useState("");
  const submitting = useRef(false);
  const workspaceId = getSelectedWorkspaceId();
  const slots = (plan.complete_film?.episodes ?? []).flatMap((episode) =>
    (episode.generations ?? []).flatMap((generation) => {
      const stage = generation.execution.stage;
      if (!("draft_shot" in generation) || (stage !== "image_keyframe" && stage !== "video"))
        return [];
      const fact = episode.generation_facts[generation.key];
      const step = episode.steps.find(
        (entry) => entry.generation_key === generation.key && entry.key === "generate_media",
      );
      if (!fact || !step || step.receipt || !["proposed", "pending", "ready"].includes(step.status))
        return [];
      return [
        {
          id: step.flow_key,
          episodeNumber: episode.episode_number,
          key: generation.key,
          bindingId: fact.binding_id,
          modelId: fact.model_id,
          stage: availableStages[stage],
          label:
            "第 " +
            episode.episode_number +
            " 集 · 第 " +
            generation.draft_shot.scene_number +
            " 场第 " +
            generation.draft_shot.shot_number +
            " 镜 · " +
            availableStages[stage].label,
        },
      ];
    }),
  );
  const slot = slots.find((item) => item.id === slotId);
  const bindings = useQuery({
    queryKey: queryKeys.model.workspaceBindings(workspaceId),
    queryFn: () => listWorkspaceModelBindings(workspaceId!),
    enabled: Boolean(open && slot && workspaceId),
    retry: false,
  });
  const matches = (bindings.data ?? []).filter(
    (row) => slot && row.media_type === slot.stage.media && row.purpose === slot.stage.purpose,
  );
  const options = matches.filter((row) => row.id !== slot?.bindingId);
  const current = matches.find((row) => row.id === slot?.bindingId);
  const preview = useMutation({
    retry: false,
    mutationFn: async () => {
      if (!slot || !workspaceId || !options.some((row) => row.enabled && row.id === bindingId))
        throw new Error("没有可核对的选项");
      const csrf = await fetchCsrf();
      const result = await apiSend<Plan>(
        "POST",
        deliveryGoalPath(projectId) + "/" + goal.id + "/plans/complete-film",
        {
          expected_run_revision: goal.revision,
          base: {
            kind: plan.decision_status === "accepted" ? "accepted" : "pending",
            plan_id: plan.id,
            plan_revision: plan.revision,
            plan_hash: plan.plan_hash,
            run_revision: goal.revision,
          },
          model_choice: {
            episode_number: slot.episodeNumber,
            generation_key: slot.key,
            requested_binding_id: bindingId,
          },
        },
        csrf,
        undefined,
        workspaceId,
      );
      const changed = result.complete_film?.episodes.find(
        (episode) => episode.episode_number === slot.episodeNumber,
      )?.generation_facts[slot.key];
      if (
        result.master_run_id !== goal.id ||
        result.decision_status !== "pending" ||
        result.revision <= plan.revision ||
        changed?.binding_id !== bindingId
      )
        throw new Error("新方案与选择不匹配");
    },
    onSuccess: async () => {
      await onPreview();
    },
    onSettled: () => {
      submitting.current = false;
      onBusy(false);
    },
  });
  if (!slots.length) return null;
  return (
    <Disclosure title="更换本次制作模型" open={open} onOpenChange={setOpen} lazy>
      <p>只改选尚未开始的画面或视频。先核对模型、原参考和参数，确认新方案后才会制作。</p>
      <Field>
        <span>要调整的制作项</span>
        <Select
          aria-label="要调整的制作项"
          value={slotId}
          disabled={disabled}
          onChange={(value) => {
            setSlot(value);
            setBinding("");
            preview.reset();
          }}
          options={[
            { value: "", label: "请选择" },
            ...slots.map((item) => ({ value: item.id, label: item.label })),
          ]}
        />
      </Field>
      {slot && (
        <>
          <p>原模型：{current ? bindingLabel(current) : slot.modelId}</p>
          {bindings.isError || !workspaceId ? (
            <p role="alert">暂时无法读取当前工作空间的模型，请查看模型设置。</p>
          ) : bindings.isPending ? (
            <p role="status">正在读取已配置的模型……</p>
          ) : (
            <Field>
              <span>另一个已配置模型</span>
              <Select
                aria-label="另一个已配置模型"
                value={bindingId}
                disabled={disabled}
                onChange={(value) => {
                  setBinding(value);
                  preview.reset();
                }}
                options={[
                  { value: "", label: "请选择" },
                  ...options.map((row) => ({
                    value: row.id,
                    label: bindingLabel(row) + (row.enabled ? " · 待核验" : " · 已停用"),
                    disabled: !row.enabled,
                  })),
                ]}
              />
              {!options.some((row) => row.enabled) && <p>没有其他已启用的候选，请查看模型设置。</p>}
            </Field>
          )}
          <Button
            disabled={
              disabled ||
              bindings.isError ||
              !options.some((row) => row.enabled && row.id === bindingId)
            }
            onClick={() => {
              if (submitting.current) return;
              submitting.current = true;
              onBusy(true);
              preview.mutate();
            }}
          >
            {preview.isPending ? "正在核对……" : "重新预览制作方案"}
          </Button>
        </>
      )}
      {preview.isError && (
        <Alert role="alert" type="warning" description={previewFailure(preview.error)} />
      )}
    </Disclosure>
  );
}
