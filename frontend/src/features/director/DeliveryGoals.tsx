import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
import {
  ActionLink,
  Alert,
  Badge,
  Button,
  Dialog,
  Disclosure,
  Field,
  Select,
  Textarea,
} from "../../components/ui";
import { apiGet } from "../../lib/api";
import { queryKeys } from "../../lib/queryKeys";
import type { components } from "../../shared/api/generated";
import {
  applyDirectorAgentProposal,
  controlMasterRun,
  proposeReplacementPlan,
  retryMasterRunStep,
  type MasterRunControl,
} from "./api";
import { BusinessFlowPanel } from "./BusinessFlowPanel";
import { CompleteFilmPlanCard } from "./CompleteFilmPlanCard";
import { filmStepNames } from "./completeFilmLabels";

type Goal = components["schemas"]["RunRead"];
export type GoalDiscussion = Pick<Goal, "id" | "goal" | "source_thread_id">;
type Plan = components["schemas"]["PlanRead"];
type Page = components["schemas"]["RunPage"];

type RequestedControl = {
  operation: MasterRunControl;
  revision: number;
  epoch: number;
};
type ReplacementBasis = { currentPlanId: string; revision: number; goal: string };

const controls = {
  pause: {
    label: "暂停目标",
  },
  resume: {
    label: "恢复目标",
  },
  cancel: {
    label: "取消目标",
    confirm: "确认取消目标",
    effect:
      "目标与未完成的流程将停止推进。已完成的成果和回执会保留，已经提交的远端执行仍可能完成。",
  },
} as const;

const statuses: Record<string, string> = {
  planning: "等待计划",
  waiting: "待交付",
  running: "进行中",
  paused: "已暂停",
  succeeded: "已完成",
  cancelled: "已取消",
  failed: "未完成",
  stopping: "正在停止",
};
const reasons: Record<string, string> = {
  review_required: "等待审核决定",
  authorization_required: "等待制作方案授权",
  unknown_submission: "已发送请求的结果仍在核对",
  input_stale: "创作依据已变化，需要核对方案",
  policy_denied: "当前素材许可或外发条件不满足",
  production_pending: "等待已受理的制作任务",
  STORY_EPISODE_CHANGED: "已采纳分集的版本有变化",
  STORY_RECEIPT_INVALID: "分集采纳回执无效",
  STORY_EPISODE_APPLY_MISSING: "还有分集未按计划采纳",
  DELIVERY_OUTPUT_SLOT_UNAVAILABLE: "计划交付步骤不可用",
  DELIVERY_PLAN_EXPORT_MISSING: "此剪辑版本尚未按本计划导出",
  DELIVERY_EPISODE_MISSING: "分集不存在",
  DELIVERY_SESSION_MISSING: "尚未保存剪辑",
  DELIVERY_CURRENT_EXPORT_MISSING: "当前剪辑尚无对应成片",
  DELIVERY_TIMELINE_CHANGED: "剪辑版本已改变",
  DELIVERY_MP4_MISSING: "缺少可用视频",
  DELIVERY_SRT_MISSING: "缺少可用字幕",
  DELIVERY_SRT_MISMATCH: "字幕与导出回执不符",
  DELIVERY_ITEMS_INCOMPLETE: "导出片段记录不完整",
  DELIVERY_RENDER_MISMATCH: "渲染与剪辑版本不符",
  DELIVERY_RESULT_MISMATCH: "导出结果不一致",
  DELIVERY_WORK_TYPE_CHANGED: "项目作品类型已改变",
  DELIVERY_EPISODE_COUNT_MISMATCH: "项目计划集数已改变",
  PLAN_INPUT_CHANGED: "计划所依据的版本已变化",
  PLAN_CONFIRMATION_UNAVAILABLE: "原交付确认已失效",
  DELIVERY_EPISODE_CHANGED: "分集安排已变化",
  WORK_STORY_APPLY_REQUIRED: "请先采用作品的剧本和分镜",
  WORK_STORY_SCOPE_CHANGED: "已采用的分镜范围发生变化，请核对目标计划",
  WORK_MEDIA_SELECTION_REQUIRED: "请选用已审片的镜头或可用素材并保存剪辑",
  WORK_MEDIA_AUTHORIZATION_REQUIRED: "请确认需要制作的镜头，或直接选用可用素材",
  WORK_SHOT_PRODUCTION_PENDING: "已有镜头制作中",
  WORK_SHOT_PRODUCTION_REQUIRED: "选用的镜头缺少可核对的生产成果",
  WORK_PRODUCTION_UNRESOLVED: "所选镜头存在待核对的提交",
  WORK_REVIEW_REQUIRED: "请完成所选镜头的审片与采用",
  WORK_EXPORT_REQUIRED: "请为当前剪辑确认导出",
};
const base = (projectId: string) => `/api/v1/projects/${projectId}/director/master-runs`;

function replacementDetails(plan: Plan, goal: Goal) {
  const baseId = plan.plan_data?.supersedes_plan_id;
  if (typeof baseId !== "string") return null;
  const data = plan.plan_data;
  const basis = data.decision_basis as Record<string, unknown> | undefined;
  const dispositions = data.flow_dispositions;
  const effects = Array.isArray(dispositions)
    ? dispositions.map((item) => (item as { disposition?: string } | null)?.disposition)
    : dispositions && typeof dispositions === "object"
      ? Object.values(dispositions)
      : [];
  return {
    applicable:
      baseId === goal.current_plan_id &&
      basis?.current_plan_id === goal.current_plan_id &&
      basis?.current_plan_revision === goal.current_plan_revision &&
      basis?.expected_run_revision === goal.revision &&
      basis?.expected_control_epoch === goal.control_epoch,
    reason: typeof data.change_reason === "string" ? data.change_reason : null,
    objective: typeof data.goal === "string" ? data.goal : null,
    retain: effects.filter((effect) => effect === "retain").length,
    supersede: effects.filter((effect) => effect === "supersede").length,
    cancel: effects.filter((effect) => effect === "cancel").length,
  };
}

function deliveryRange(check: NonNullable<Plan["delivery_check"]>) {
  if (check.awaiting_story) {
    return "采用正式剧本和分镜后确认实际交付范围";
  }
  if (check.output_slot?.field === "episode_ids") {
    return `交付剧本中实际采纳的第 1 至 ${check.planned_episode_count} 集`;
  }
  if (check.output_slot) {
    return `依次交付第 1 至 ${check.planned_episode_count} 集，逐集关联本计划导出`;
  }
  return (check.targets ?? [])
    .map((target) => {
      if (target.episode_id === null) return "项目成片";
      return target.episode_number ? `第 ${target.episode_number} 集` : target.episode_id;
    })
    .join("、");
}

function creativeScope(plan?: Plan) {
  const flows = plan?.plan_data?.flows;
  if (!Array.isArray(flows) || flows.length !== 1) return null;
  const flow = flows[0];
  if (typeof flow !== "object" || flow === null || typeof flow.input !== "object" || !flow.input)
    return null;
  if (flow.definition_key === "story_development_v1" && typeof flow.input.draft_text === "string") {
    return {
      kind: "story" as const,
      brief: typeof flow.input.brief === "string" ? flow.input.brief : "",
      text: flow.input.draft_text as string,
      research: Boolean(flow.input.research),
    };
  }
  if (flow.definition_key === "asset_preparation_v1") {
    const { asset_name, display_name, asset_version_number, public_link_id } = flow.input;
    return {
      kind: "asset" as const,
      label: String(asset_name ?? display_name ?? "所选素材"),
      version: typeof asset_version_number === "number" ? asset_version_number : null,
      publicLink: Boolean(public_link_id),
      needsMedia: flow.input.needs_new_media === true,
    };
  }
  return null;
}

function callLimit(plan: Plan | undefined, key: string) {
  const limits = plan?.plan_data?.limits;
  if (!limits || typeof limits !== "object") return 0;
  const maximum = (limits as Record<string, unknown>)[key];
  return typeof maximum === "number" && Number.isSafeInteger(maximum) ? maximum : 0;
}

function ReplacementPlanEditor({
  projectId,
  goal,
  basis,
  onClosed,
}: {
  projectId: string;
  goal: Goal;
  basis: ReplacementBasis;
  onClosed: () => void;
}) {
  const client = useQueryClient();
  const [open, setOpen] = useState(true);
  const [objective, setObjective] = useState(basis.goal);
  const [reason, setReason] = useState("");
  const [scope, setScope] =
    useState<components["schemas"]["DeliveryReplacementRequest"]["scope"]>("keep");
  const submitting = useRef(false);
  const current =
    goal.current_plan_id === basis.currentPlanId &&
    goal.revision === basis.revision &&
    goal.available_actions?.includes("replan");
  const draft = useMutation({
    mutationFn: () =>
      proposeReplacementPlan(projectId, goal.id, {
        expected_revision: basis.revision,
        current_plan_id: basis.currentPlanId,
        goal: objective.trim(),
        change_reason: reason.trim(),
        scope,
      }),
    retry: false,
    onSuccess: () => setOpen(false),
    onSettled: async () => {
      await client.invalidateQueries({ queryKey: queryKeys.director.goals(projectId) });
      submitting.current = false;
    },
  });
  return (
    <Dialog
      open={open}
      title="拟定新计划"
      afterClose={onClosed}
      onClose={() => {
        if (!submitting.current) setOpen(false);
      }}
      actions={
        <>
          <Button disabled={draft.isPending} onClick={() => setOpen(false)}>
            返回
          </Button>
          <Button
            tone="primary"
            disabled={!current || !objective.trim() || draft.isPending}
            onClick={() => {
              if (!current || !objective.trim() || submitting.current) return;
              submitting.current = true;
              draft.mutate();
            }}
          >
            拟定交付计划
          </Button>
        </>
      }
    >
      <p>从已确认计划继续调整。新计划待你确认，目标保持暂停。</p>
      <Field>
        新目标
        <Textarea
          aria-label="新目标"
          maxLength={16000}
          rows={3}
          value={objective}
          disabled={draft.isPending}
          onChange={(event) => setObjective(event.target.value)}
        />
      </Field>
      <Field>
        新计划的交付范围
        <Select
          aria-label="新计划的交付范围"
          value={scope}
          disabled={draft.isPending}
          onChange={(value) => setScope(value === "current_delivery" ? "current_delivery" : "keep")}
        >
          <option value="keep">保留原范围</option>
          <option value="current_delivery">按当前作品安排更新范围</option>
        </Select>
      </Field>
      <Field>
        调整说明（可选）
        <Textarea
          aria-label="调整说明"
          maxLength={1000}
          rows={2}
          value={reason}
          disabled={draft.isPending}
          onChange={(event) => setReason(event.target.value)}
        />
      </Field>
      {!current && <p role="alert">目标或计划已变化。请返回后重新调整。</p>}
      {draft.isError && (
        <p role="alert">
          未能拟定新计划。{draft.error instanceof Error ? draft.error.message : "请查看当前目标。"}
        </p>
      )}
    </Dialog>
  );
}

function GoalDetail({
  projectId,
  goal,
  unread,
  onDiscuss,
}: {
  projectId: string;
  goal: Goal;
  unread: boolean;
  onDiscuss: (goal: GoalDiscussion) => void;
}) {
  const client = useQueryClient();
  const [requested, setRequested] = useState<RequestedControl | null>(null);
  const [controlOpen, setControlOpen] = useState(false);
  const [replacementBasis, setReplacementBasis] = useState<ReplacementBasis | null>(null);
  const submitting = useRef(false);
  const actions = (Object.keys(controls) as MasterRunControl[]).filter((operation) =>
    goal.available_actions?.includes(operation),
  );
  const canReplan = goal.current_plan_id !== null && goal.available_actions?.includes("replan");
  const control = useMutation({
    mutationFn: async (request: RequestedControl) => {
      const receipt = await controlMasterRun(
        projectId,
        goal.id,
        request.operation,
        request.revision,
      );
      if (
        receipt.master_run_id !== goal.id ||
        receipt.operation !== request.operation ||
        receipt.expected_revision !== request.revision ||
        receipt.result_revision !== request.revision + 1 ||
        receipt.control_epoch !== request.epoch + 1
      )
        throw new Error("目标状态与所选操作不一致");
      return receipt;
    },
    retry: false,
    onSettled: async () => {
      setControlOpen(false);
      await client.invalidateQueries({ queryKey: queryKeys.director.goals(projectId) });
      submitting.current = false;
    },
  });
  const plans = useQuery({
    queryKey: [...queryKeys.director.goals(projectId), goal.id, "plans"],
    queryFn: ({ signal }) =>
      apiGet<Plan[]>(`${base(projectId)}/${goal.id}/plans?limit=1`, undefined, signal),
    retry: false,
  });
  const plan = plans.data?.[0];
  const check = plan?.delivery_check;
  const currentPlanId = goal.current_plan_id;
  const currentPlanQuery = useQuery({
    queryKey: [...queryKeys.director.goals(projectId), goal.id, "plans", currentPlanId],
    queryFn: ({ signal }) =>
      apiGet<Plan>(`${base(projectId)}/${goal.id}/plans/${currentPlanId}`, undefined, signal),
    enabled: currentPlanId !== null && !plans.isPending && plan?.id !== currentPlanId,
    retry: false,
  });
  const currentPlan = plan?.id === currentPlanId ? plan : currentPlanQuery.data;
  const currentCheck = currentPlan?.delivery_check;
  const proposedCreative = creativeScope(plan);
  const currentCreative = creativeScope(currentPlan);
  const providerLimit = callLimit(plan, "max_provider_calls");
  const modelLimit = callLimit(plan, "max_model_calls");
  const toolLimit = callLimit(plan, "max_tool_calls");
  const replacement = plan?.decision_status === "pending" ? replacementDetails(plan, goal) : null;
  const canDecidePlan =
    plan?.decision_status === "pending" &&
    !["cancelled", "succeeded", "failed", "stopping"].includes(goal.status) &&
    (replacement !== null ||
      ((check || proposedCreative || plan.complete_film) && !goal.current_plan_id));
  const activePlan =
    currentPlan?.decision_status === "accepted" &&
    currentPlanId === currentPlan.id &&
    goal.desired_state === "run" &&
    ["waiting", "running"].includes(goal.status);
  const verification = goal.last_verification;
  const culture = verification?.culture_review;
  const decideCulture = useMutation({
    mutationFn: async (decision: "accepted" | "rejected") => {
      if (culture?.status !== "pending") throw new Error("请先核对当前成片");
      const result = await applyDirectorAgentProposal(projectId, culture.proposal_id, {
        decisions: [{ item_id: culture.item_id, decision }],
      });
      if (!result[decision]?.includes(culture.item_id)) {
        throw new Error("成片或当前计划已变更，请刷新后重新核对");
      }
    },
    retry: false,
    onSettled: () => client.invalidateQueries({ queryKey: queryKeys.director.goals(projectId) }),
  });
  const decide = useMutation({
    mutationFn: async (action: "accepted" | "rejected") => {
      if (!plan) throw new Error("请先读取计划");
      const result = await applyDirectorAgentProposal(projectId, plan.proposal_id, {
        decisions: [{ item_id: plan.decision_ref, decision: action }],
      });
      if (!result[action]?.includes(plan.decision_ref))
        throw new Error(String(result.failed?.[0]?.error ?? "计划已变化，请重新查看"));
      return null;
    },
    retry: false,
    onSettled: () => client.invalidateQueries({ queryKey: queryKeys.director.goals(projectId) }),
  });
  const retryStep = useMutation({
    retry: false,
    mutationFn: (target: components["schemas"]["CompleteFilmRetryTarget"]) => {
      if (
        !(goal.retryable_steps ?? []).some(
          (step) => step.instance_id === target.instance_id && step.step_key === target.step_key,
        )
      )
        throw new Error("此步骤当前不能重试，请重新读取目标状态。");
      return retryMasterRunStep(projectId, goal.id, {
        expected_revision: goal.revision,
        instance_id: target.instance_id,
        step_key: target.step_key,
      });
    },
    onSettled: () => client.invalidateQueries({ queryKey: queryKeys.director.goals(projectId) }),
  });
  const busy = unread || decide.isPending || control.isPending || retryStep.isPending;
  const requestIsCurrent =
    requested &&
    actions.includes(requested.operation) &&
    requested.revision === goal.revision &&
    requested.epoch === goal.control_epoch;
  function startControl(operation: MasterRunControl) {
    if (busy || submitting.current) return;
    control.reset();
    const request = { operation, revision: goal.revision, epoch: goal.control_epoch };
    if (operation === "cancel") {
      setRequested(request);
      setControlOpen(true);
      return;
    }
    submitting.current = true;
    control.mutate(request);
  }
  return (
    <article aria-label={goal.goal}>
      <strong>{goal.goal}</strong> <Badge>{statuses[goal.status] ?? goal.status}</Badge>
      {(goal.retryable_steps ?? []).map((target) => (
        <Button
          key={`${target.instance_id}:${target.step_key}`}
          disabled={busy}
          onClick={() => retryStep.mutate(target)}
        >
          重试 · {filmStepNames[target.step_key]}
        </Button>
      ))}
      {retryStep.isError && <p role="alert">{retryStep.error.message}</p>}
      {["planning", "waiting", "running", "paused"].includes(goal.status) && (
        <Button disabled={busy} onClick={() => onDiscuss(goal)}>
          继续讨论这个目标
        </Button>
      )}
      {actions.length > 0 && (
        <div>
          <p>
            暂停会让后续步骤等待，恢复时系统重新核对当前计划和许可。已经提交的执行仍按原身份核对。
          </p>
          <div className="df-section-actions" role="group" aria-label="持续目标操作">
            {actions.map((operation) => (
              <Button key={operation} disabled={busy} onClick={() => startControl(operation)}>
                {controls[operation].label}
              </Button>
            ))}
            {canReplan && goal.current_plan_id && (
              <Button
                disabled={busy}
                onClick={() => {
                  if (!goal.current_plan_id) return;
                  setReplacementBasis({
                    currentPlanId: goal.current_plan_id,
                    revision: goal.revision,
                    goal: goal.goal,
                  });
                }}
              >
                调整目标或范围
              </Button>
            )}
          </div>
        </div>
      )}
      {control.isPending && <p role="status">正在更新目标状态…</p>}
      {goal.production_stop && (
        <p role="status">
          已请求停止 {goal.production_stop.cancellation_requested_count ?? 0} 个任务。 仍有{" "}
          {goal.production_stop.in_flight_count ?? 0} 个任务在途，
          {goal.production_stop.unresolved_external_count ?? 0} 个外部结果待核对。
          {Boolean(goal.production_stop.completed_after_cancel_count) &&
            `${goal.production_stop.completed_after_cancel_count} 个任务在停止后返回了完成结果。`}
        </p>
      )}
      {control.isError && <p role="alert">未能确认控制结果，请核对最新目标状态后再决定。</p>}
      {replacementBasis && (
        <ReplacementPlanEditor
          projectId={projectId}
          goal={goal}
          basis={replacementBasis}
          onClosed={() => setReplacementBasis(null)}
        />
      )}
      {requested && (
        <Dialog
          open={controlOpen}
          title={controls.cancel.label}
          onClose={() => {
            if (!submitting.current) setControlOpen(false);
          }}
          afterClose={() => setRequested((value) => (value === requested ? null : value))}
          actions={
            <>
              <Button disabled={control.isPending} onClick={() => setControlOpen(false)}>
                返回
              </Button>
              <Button
                tone="danger"
                disabled={!requestIsCurrent || busy}
                onClick={() => {
                  if (!requestIsCurrent || submitting.current) return;
                  submitting.current = true;
                  control.mutate(requested);
                }}
              >
                {controls.cancel.confirm}
              </Button>
            </>
          }
        >
          <p>「{goal.goal}」</p>
          <p>{controls.cancel.effect}</p>
          {typeof goal.unresolved_external_count === "number" &&
            goal.unresolved_external_count > 0 && (
              <p>还有 {goal.unresolved_external_count} 项外部执行待核对。</p>
            )}
          {!requestIsCurrent && <p role="alert">目标已变化。请返回后重新选择操作。</p>}
        </Dialog>
      )}
      {(plans.isError || currentPlanQuery.isError) && <p role="alert">无法读取计划</p>}
      {currentCheck && currentPlan?.id !== plan?.id && (
        <p>
          当前计划 v{currentPlan?.revision} · 交付范围 · {deliveryRange(currentCheck)}
        </p>
      )}
      {check && (
        <p>
          计划 v{plan.revision} · 交付范围 · {deliveryRange(check)}
        </p>
      )}
      {proposedCreative?.kind === "story" && (
        <div aria-label="故事发展范围">
          <p>{proposedCreative.brief}</p>
          <p>{proposedCreative.research ? "包含你选定的研究依据" : "依据当前创作想法"}</p>
          <Disclosure title="查看剧本草稿" lazy compact>
            <p style={{ whiteSpace: "pre-wrap" }}>{proposedCreative.text}</p>
          </Disclosure>
        </div>
      )}
      {proposedCreative?.kind === "asset" && (
        <p>
          {proposedCreative.publicLink ? "固定公共素材引用" : "项目素材"} · {proposedCreative.label}
          {proposedCreative.version === null ? "" : ` · 第 ${proposedCreative.version} 版`}
          {proposedCreative.needsMedia ? " · 制作后等待采纳" : ""}
        </p>
      )}
      {providerLimit > 0 && (
        <p>本目标累计最多 {providerLimit} 次模型生产请求。每项制作仍需确认该次预览。</p>
      )}
      {(modelLimit > 0 || toolLimit > 0) && (
        <p>
          本目标累计最多 {modelLimit} 次文本模型调用和 {toolLimit} 次工具调用。
        </p>
      )}
      {plan?.complete_film && (
        <CompleteFilmPlanCard projectId={projectId} plan={plan.complete_film} />
      )}
      {plan && canDecidePlan && (
        <div aria-label={replacement ? "计划变更" : check ? "交付计划决定" : "创作计划决定"}>
          {replacement && (
            <>
              <p>
                当前计划 v{goal.current_plan_revision}，待确认 v{plan.revision}。
              </p>
              {replacement.objective && <p>新目标 · {replacement.objective}</p>}
              {replacement.reason && <p>{replacement.reason}</p>}
              <p>
                确认后保留 {replacement.retain} 个流程、替换 {replacement.supersede} 个流程、取消{" "}
                {replacement.cancel} 个流程。已完成的成果和回执保留。
              </p>
              {goal.status === "paused" && <p>更换计划后，目标保持暂停。你可以在核对后恢复。</p>}
              {!replacement.applicable && (
                <p role="alert">这个替换计划的依据已变化，请重新制定。</p>
              )}
            </>
          )}
          <Button
            disabled={busy || replacement?.applicable === false}
            onClick={() => decide.mutate("accepted")}
          >
            {replacement
              ? "确认更换计划"
              : plan.complete_film
                ? "确认方案并持续制作"
                : check
                  ? "确认交付范围"
                  : "确认创作计划"}
          </Button>
          <Button disabled={busy} onClick={() => decide.mutate("rejected")}>
            拒绝计划
          </Button>
        </div>
      )}
      {plan?.decision_status === "rejected" && <p>此计划已拒绝</p>}
      {activePlan && currentCreative?.kind === "story" && (
        <ActionLink tone="ghost" to="/projects/$projectId/script" params={{ projectId }}>
          查看剧本提案
        </ActionLink>
      )}
      {activePlan && currentCreative?.kind === "asset" && (
        <ActionLink tone="ghost" to="/projects/$projectId/assets" params={{ projectId }}>
          查看素材设置与采纳
        </ActionLink>
      )}
      {currentPlan && currentCheck?.output_slot?.field === "episode_exports" && activePlan && (
        <ActionLink
          tone="ghost"
          to="/projects/$projectId/edit"
          params={{ projectId }}
          search={{ sessionId: undefined, goalId: goal.id, planId: currentPlan.id }}
        >
          按此计划导出分集
        </ActionLink>
      )}
      {currentPlan &&
        currentCheck?.output_slot?.field === "episode_ids" &&
        goal.progress &&
        goal.progress.completed_steps < goal.progress.required_steps &&
        activePlan && (
          <ActionLink
            tone="ghost"
            to="/projects/$projectId/script"
            params={{ projectId }}
            search={{ goalId: goal.id, planId: currentPlan.id, goalEpoch: goal.control_epoch }}
          >
            按此计划采纳分集
          </ActionLink>
        )}
      {decide.isError && <Alert type="error" role="alert" description={String(decide.error)} />}
      {activePlan && currentCheck && verification?.source !== "system" && <p>等待系统核对交付</p>}
      {verification && (
        <div aria-label={verification.source === "historical" ? "历史交付记录" : "交付结果"}>
          <strong>
            {verification.source === "historical"
              ? "历史交付核验"
              : verification.satisfied
                ? "交付已完成"
                : culture
                  ? "技术交付已核验"
                  : "交付待补齐"}
          </strong>
          {culture && (
            <section aria-label="宣传片文化表达核对">
              {culture.status === "pending" && <p>请核对成片的宣传重点和文化表达。</p>}
              {culture.status === "rejected" && <p>此版本的文化表达需要修改。</p>}
              {culture.status === "accepted" && <p>此版本的宣传重点和文化表达已确认。</p>}
              {activePlan && culture.status === "pending" && (
                <div className="df-section-actions">
                  <Button
                    disabled={decideCulture.isPending}
                    onClick={() => decideCulture.mutate("accepted")}
                  >
                    确认此成片的文化表达
                  </Button>
                  <Button
                    tone="ghost"
                    disabled={decideCulture.isPending}
                    onClick={() => decideCulture.mutate("rejected")}
                  >
                    此版本需要修改
                  </Button>
                </div>
              )}
              {decideCulture.isError && (
                <Alert type="error" role="alert" description={String(decideCulture.error)} />
              )}
            </section>
          )}
          {verification.checks.map((entry, index) => (
            <div key={index}>
              {entry.reason_code && <p>{reasons[entry.reason_code] ?? entry.reason_code}</p>}
              {entry.affected_episode_numbers?.length ? (
                <p>
                  需核对的分集{" "}
                  {entry.affected_episode_numbers.map((number) => `第 ${number} 集`).join("、")}
                </p>
              ) : null}
              {entry.missing_episode_ranges?.map(([first, last]) => (
                <p key={first}>
                  {first === last ? `第 ${first} 集` : `第 ${first}–${last} 集`} ·{" "}
                  {entry.reason_code?.startsWith("STORY_") ? "缺少有效采纳回执" : "尚未建立分集"}
                </p>
              ))}
              {entry.evidence_refs?.map((e, i) => (
                <p key={i}>
                  {e.episode_number
                    ? `第 ${e.episode_number} 集`
                    : e.episode_id
                      ? "指定分集"
                      : "项目成片"}{" "}
                  ·{" "}
                  {e.blockers.length
                    ? e.blockers.map((b) => reasons[b] ?? b).join("、")
                    : `v${e.timeline_version} · MP4 与字幕齐全`}
                </p>
              ))}
            </div>
          ))}
        </div>
      )}
      <Disclosure title="查看流程与执行记录" lazy compact>
        <BusinessFlowPanel key={goal.control_epoch} projectId={projectId} runId={goal.id} />
      </Disclosure>
    </article>
  );
}

export function ConversationGoalCard({
  projectId,
  threadId,
  goalId,
  onDiscuss,
}: {
  projectId: string;
  threadId: string;
  goalId: string;
  onDiscuss: (goal: GoalDiscussion) => void;
}) {
  const goal = useQuery({
    queryKey: [...queryKeys.director.goals(projectId), "discussion", goalId],
    queryFn: ({ signal }) => apiGet<Goal>(`${base(projectId)}/${goalId}`, undefined, signal),
    retry: false,
  });
  if (goal.isPending) return <p role="status">正在读取制作方案与进度…</p>;
  if (goal.isError)
    return (
      <Alert
        type="error"
        description="暂时无法读取制作目标。"
        action={<Button onClick={() => void goal.refetch()}>重新读取</Button>}
      />
    );
  if (goal.data.source_thread_id !== threadId || goal.data.project_id !== projectId) return null;
  return (
    <section aria-label="本次制作方案与进度">
      <GoalDetail projectId={projectId} goal={goal.data} unread={false} onDiscuss={onDiscuss} />
    </section>
  );
}

export function DeliveryGoals({
  projectId,
  onDiscuss,
}: {
  projectId: string;
  onDiscuss: (goal: GoalDiscussion) => void;
}) {
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState<string | null>(null);
  const goals = useQuery({
    queryKey: [...queryKeys.director.goals(projectId), "page", offset],
    queryFn: ({ signal }) =>
      apiGet<Page>(`${base(projectId)}?limit=10&offset=${offset}`, undefined, signal),
    retry: false,
  });
  const current = goals.data?.items.find((item) => item.id === selected) ?? goals.data?.items[0];
  return (
    <section aria-label="项目持续目标">
      {goals.isPending && <p role="status">正在读取目标…</p>}
      {goals.isError && <p role="alert">无法读取项目目标</p>}
      {goals.data?.items.length === 0 && <p>暂无持续目标</p>}
      {(goals.data?.items.length ?? 0) > 1 &&
        goals.data?.items.map((item) => (
          <Button
            key={item.id}
            aria-pressed={current?.id === item.id}
            onClick={() => setSelected(item.id)}
          >
            {item.goal}
          </Button>
        ))}
      {current && (
        <GoalDetail
          key={current.id}
          goal={current}
          projectId={projectId}
          unread={goals.isError}
          onDiscuss={onDiscuss}
        />
      )}
      {offset > 0 && (
        <Button onClick={() => setOffset(Math.max(0, offset - 10))}>上一页目标</Button>
      )}
      {goals.data?.next_offset != null && (
        <Button onClick={() => setOffset(goals.data!.next_offset!)}>下一页目标</Button>
      )}
    </section>
  );
}
