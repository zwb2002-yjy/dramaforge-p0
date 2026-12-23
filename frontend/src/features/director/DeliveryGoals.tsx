import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { FilmVersionImpact } from "../../components/FilmVersionImpact";
import { Alert, Badge, Button, Dialog, Disclosure } from "../../components/ui";
import type { DirectorGoalFocus } from "../../components/workstation/projectChatLayout";
import { ApiError, apiGet } from "../../lib/api";
import { queryKeys } from "../../lib/queryKeys";
import type { components } from "../../shared/api/generated";
import {
  applyDirectorAgentProposal,
  controlMasterRun,
  retryMasterRunStep,
  type MasterRunControl,
} from "./api";
import { BusinessFlowPanel } from "./BusinessFlowPanel";
import { CompleteFilmPlanCard } from "./CompleteFilmPlanCard";
import { FilmModelChoices, FilmModelChoiceSummary } from "./FilmModelChoices";
import { FilmPlanRevision, FilmRevisionImpact, OriginalFilmPlan } from "./FilmPlanRevision";
import { filmStepNames, filmStepWaitReasons } from "./completeFilmLabels";
import { agentErrorMessage } from "./agentPanelLabels";
import {
  deliveryGoalPath as base,
  deliveryGoalKey,
  useDeliveryGoal,
  useDeliveryGoalPage,
  useDeliveryGoalPlan,
  type DeliveryGoal as Goal,
} from "./deliveryGoalQueries";

export type GoalDiscussion = Pick<Goal, "id" | "goal" | "source_thread_id">;
type DiscussGoal = (goal: GoalDiscussion, episodeNumber?: number) => void;
export type DeliveredFilmBase = components["schemas"]["DeliveredFilmBase"];
export type GoalDeliveryRevision = {
  goal: string;
  source_thread_id: string;
  base: DeliveredFilmBase;
};
type Plan = components["schemas"]["PlanRead"];

type RequestedControl = {
  operation: MasterRunControl;
  revision: number;
  epoch: number;
};

type PlanDecision = {
  plan: Plan;
  runRevision: number;
  controlEpoch: number;
  continueAfterApply: boolean;
  label: string;
};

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
  ...filmStepWaitReasons,
  media_download_failed: "原任务已生成，等待重新下载素材",
  user_decision: "等待你的确认",
  failed: "制作中有步骤未完成",
  permission_revoked: "制作所需的访问权限已变化",
  definition_unavailable: "当前制作流程暂不可用",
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

const progressFields = {
  waiting_user: "待确认",
  waiting_execution: "等待执行",
  blocked_steps: "受阻",
};
const planStates: Record<string, string> = {
  pending: "待确认",
  accepted: "已确认",
  rejected: "已拒绝",
  stale: "已失效",
};
const PLAN_HISTORY_PAGE_SIZE = 5;

function GoalPlanHistory({ projectId, goal }: { projectId: string; goal: Goal }) {
  const [offset, setOffset] = useState(1);
  const plans = useQuery({
    queryKey: [...queryKeys.director.goals(projectId), goal.id, "plan-history", offset],
    queryFn: ({ signal }) =>
      apiGet<Plan[]>(
        `${base(projectId)}/${goal.id}/plans?limit=${PLAN_HISTORY_PAGE_SIZE + 1}&offset=${offset}`,
        undefined,
        signal,
      ),
    retry: false,
  });
  if (plans.isPending) return <p role="status">正在读取历史方案…</p>;
  if (plans.isError) {
    return <Button onClick={() => void plans.refetch()}>重新读取历史方案</Button>;
  }
  return (
    <>
      {plans.data.length === 0 && <p>暂无更早的方案。</p>}
      {plans.data.slice(0, PLAN_HISTORY_PAGE_SIZE).map((plan) => (
        <Disclosure
          key={plan.id}
          title={`v${plan.revision} · ${planStates[plan.decision_status] ?? "状态待核对"}${plan.id === goal.current_plan_id ? " · 当前执行版本" : ""}`}
          compact
        >
          {plan.complete_film ? (
            <CompleteFilmPlanCard projectId={projectId} plan={plan.complete_film} />
          ) : (
            <p>此版本没有可展开的制作预览。</p>
          )}
        </Disclosure>
      ))}
      {offset > 1 && (
        <Button onClick={() => setOffset(offset - PLAN_HISTORY_PAGE_SIZE)}>较新方案</Button>
      )}
      {plans.data.length > PLAN_HISTORY_PAGE_SIZE && (
        <Button onClick={() => setOffset(offset + PLAN_HISTORY_PAGE_SIZE)}>更早方案</Button>
      )}
    </>
  );
}

function GoalProgress({ goal }: { goal: Goal }) {
  const progress = goal.progress;
  const pending = Object.entries(progressFields).flatMap(([key, label]) =>
    progress?.[key] > 0 ? [`${label} ${progress[key]} 项`] : [],
  );
  return (
    <div role="status">
      {progress?.required_steps > 0 && (
        <p>
          已完成 {progress.completed_steps} / {progress.required_steps} 项
        </p>
      )}
      {goal.wait_reason && <p>当前状态 · {reasons[goal.wait_reason] ?? "请查看流程与执行记录"}</p>}
      {pending.length > 0 && <p>{pending.join(" · ")}</p>}
      {goal.unresolved_external_count > 0 && !goal.production_stop && (
        <p>{goal.unresolved_external_count} 项外部结果待核对</p>
      )}
    </div>
  );
}

function planBasisMatches(plan: Plan, goal: Goal) {
  const basis = plan.plan_data?.decision_basis as Record<string, unknown> | undefined;
  return (
    basis?.current_plan_id === goal.current_plan_id &&
    basis?.current_plan_revision === goal.current_plan_revision &&
    basis?.expected_run_revision === goal.revision &&
    basis?.expected_control_epoch === goal.control_epoch
  );
}

function replacementDetails(plan: Plan, goal: Goal) {
  const baseId = plan.plan_data?.supersedes_plan_id;
  if (typeof baseId !== "string") return null;
  const data = plan.plan_data;
  const dispositions = data.flow_dispositions;
  const effects = Array.isArray(dispositions)
    ? dispositions.map((item) => (item as { disposition?: string } | null)?.disposition)
    : dispositions && typeof dispositions === "object"
      ? Object.values(dispositions)
      : [];
  return {
    applicable: baseId === goal.current_plan_id && planBasisMatches(plan, goal),
    reason: typeof data.change_reason === "string" ? data.change_reason : null,
    objective: typeof data.goal === "string" ? data.goal : null,
    retain: effects.filter((effect) => effect === "retain").length,
    supersede: effects.filter((effect) => effect === "supersede").length,
    cancel: effects.filter((effect) => effect === "cancel").length,
  };
}

function GoalDetail({
  projectId,
  goal,
  unread,
  onDiscuss,
  onReviseDelivery,
  focusSection,
  onReadyPlanChange,
}: {
  projectId: string;
  goal: Goal;
  unread: boolean;
  onDiscuss: DiscussGoal;
  onReviseDelivery?: (target: GoalDeliveryRevision) => void;
  focusSection?: DirectorGoalFocus["section"];
  onReadyPlanChange?: (goalId: string | null) => void;
}) {
  const client = useQueryClient();
  const [requested, setRequested] = useState<RequestedControl | null>(null);
  const [controlOpen, setControlOpen] = useState(false);
  const [decision, setDecision] = useState<PlanDecision | null>(null);
  const [decisionOpen, setDecisionOpen] = useState(false);
  const [checkingDecision, setCheckingDecision] = useState(false);
  const [decisionCheckFailed, setDecisionCheckFailed] = useState(false);
  const heading = useRef<HTMLElement>(null);
  const focusAfterDecision = useRef(false);
  const submitting = useRef(false);
  const actions = (Object.keys(controls) as MasterRunControl[]).filter((operation) =>
    goal.available_actions?.includes(operation),
  );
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
      await client.invalidateQueries({
        queryKey: queryKeys.director.goals(projectId),
      });
      submitting.current = false;
    },
  });
  const plans = useDeliveryGoalPlan(projectId, goal.id);
  const refreshPlan = plans.refetch;
  const progressVersion = JSON.stringify([
    goal.revision,
    goal.status,
    goal.wait_reason,
    goal.progress,
  ]);
  const previousProgress = useRef(progressVersion);
  useEffect(() => {
    if (previousProgress.current !== progressVersion) {
      previousProgress.current = progressVersion;
      void refreshPlan({ cancelRefetch: false });
    }
  }, [progressVersion, refreshPlan]);
  const plan = plans.data?.[0];
  const readyPlanGoalId =
    plan?.master_run_id === goal.id &&
    plan.complete_film &&
    (plan.decision_status === "pending" || plan.decision_status === "accepted")
      ? goal.id
      : null;
  useEffect(() => {
    onReadyPlanChange?.(readyPlanGoalId);
  }, [onReadyPlanChange, readyPlanGoalId]);
  const canDiscuss = ["planning", "waiting", "running", "paused"].includes(goal.status);
  const delivered =
    goal.status === "succeeded" &&
    plan?.decision_status === "accepted" &&
    goal.project_id === projectId &&
    plan.master_run_id === goal.id &&
    plan.id === goal.current_plan_id &&
    plan.revision === goal.current_plan_revision &&
    (plan.complete_film?.episodes.length ?? 0) > 0 &&
    plan.complete_film?.episodes.every(
      (episode) =>
        episode.retained_delivery ||
        episode.steps.some(
          (step) =>
            step.key === "deliver" &&
            step.status === "succeeded" &&
            typeof step.receipt?.export_id === "string" &&
            typeof step.receipt.artifact_id === "string",
        ),
    )
      ? plan
      : null;
  const replacement = plan?.decision_status === "pending" ? replacementDetails(plan, goal) : null;
  const canDecidePlan =
    (plan?.complete_film || plan?.shot_batch) &&
    plan?.master_run_id === goal.id &&
    plan?.decision_status === "pending" &&
    !["cancelled", "succeeded", "failed", "stopping"].includes(goal.status) &&
    (replacement !== null || !goal.current_plan_id);
  const verification = goal.last_verification;
  const culture = verification?.culture_review;
  const decide = useMutation({
    mutationFn: async ({
      target,
      action,
      continueAfterApply = false,
    }: {
      target: Plan;
      action: "accepted" | "rejected";
      continueAfterApply?: boolean;
    }) => {
      const result = await applyDirectorAgentProposal(projectId, target.proposal_id, {
        decisions: [{ item_id: target.decision_ref, decision: action }],
        continue_after_apply: continueAfterApply,
        ...(action === "accepted" &&
          target.shot_batch && {
            shot_batch_approval: {
              plan_hash: target.plan_hash,
              max_provider_calls: target.shot_batch.max_provider_calls,
            },
          }),
      });
      if (!result[action]?.includes(target.decision_ref)) {
        const failure = result.failed?.find((entry) => entry.item_id === target.decision_ref);
        throw new ApiError(
          "无法确认方案决定",
          409,
          typeof failure?.code === "string" ? failure.code : "PLAN_CONFIRMATION_UNAVAILABLE",
        );
      }
      return null;
    },
    retry: false,
    onSettled: async (_data, error, { action }) => {
      await client.invalidateQueries({ queryKey: queryKeys.director.goals(projectId) });
      if (action === "accepted") {
        focusAfterDecision.current = true;
        setDecisionOpen(false);
      } else if (!error) {
        heading.current?.focus();
      }
      submitting.current = false;
    },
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
    onSettled: () =>
      client.invalidateQueries({
        queryKey: queryKeys.director.goals(projectId),
      }),
  });
  const [modelChoicePending, setModelChoicePending] = useState(false);
  const busy =
    unread || decide.isPending || control.isPending || retryStep.isPending || modelChoicePending;
  const planStale =
    Boolean(plan?.complete_film?.input_stale_reasons?.length) ||
    Boolean(plan?.decision_status === "pending" && !planBasisMatches(plan, goal)) ||
    replacement?.applicable === false;
  const batchPreview = decision?.plan.shot_batch;
  const filmPreview = decision?.plan.complete_film;
  const decisionIsCurrent =
    canDecidePlan &&
    !planStale &&
    decision?.plan.id === plan?.id &&
    decision?.plan.plan_hash === plan?.plan_hash &&
    decision?.plan.decision_ref === plan?.decision_ref &&
    decision?.runRevision === goal.revision &&
    decision?.controlEpoch === goal.control_epoch;
  async function requestDecision(continueAfterApply: boolean, label: string) {
    if (!plan || busy || plans.isError || planStale || submitting.current) return;
    decide.reset();
    setDecision({
      plan,
      runRevision: goal.revision,
      controlEpoch: goal.control_epoch,
      label,
      continueAfterApply,
    });
    setDecisionOpen(true);
    setCheckingDecision(true);
    setDecisionCheckFailed(false);
    try {
      await Promise.all([
        client.refetchQueries(
          { queryKey: deliveryGoalKey(projectId, goal.id), exact: true },
          { cancelRefetch: false, throwOnError: true },
        ),
        refreshPlan({ cancelRefetch: false, throwOnError: true }),
      ]);
    } catch {
      setDecisionCheckFailed(true);
    } finally {
      setCheckingDecision(false);
    }
  }
  const requestIsCurrent =
    requested &&
    actions.includes(requested.operation) &&
    requested.revision === goal.revision &&
    requested.epoch === goal.control_epoch;
  function startControl(operation: MasterRunControl) {
    if (busy || submitting.current) return;
    control.reset();
    const request = {
      operation,
      revision: goal.revision,
      epoch: goal.control_epoch,
    };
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
      <strong ref={heading} tabIndex={-1}>
        {goal.goal}
      </strong>{" "}
      <Badge>{statuses[goal.status] ?? goal.status}</Badge>
      <GoalProgress goal={goal} />
      {(goal.retryable_steps ?? []).map((target) => (
        <Button
          key={`${target.instance_id}:${target.step_key}`}
          disabled={busy}
          onClick={() => retryStep.mutate(target)}
        >
          重试 · {filmStepNames[target.step_key]}
        </Button>
      ))}
      {retryStep.isError && <p role="alert">{agentErrorMessage(retryStep.error)}</p>}
      {canDiscuss && (
        <Button disabled={busy} onClick={() => onDiscuss(goal)}>
          继续讨论这个目标
        </Button>
      )}
      {delivered && onReviseDelivery && (
        <Button
          disabled={busy}
          onClick={() =>
            onReviseDelivery({
              goal: goal.goal,
              source_thread_id: goal.source_thread_id,
              base: {
                master_run_id: goal.id,
                plan_id: delivered.id,
                plan_revision: delivered.revision,
                plan_hash: delivered.plan_hash,
              },
            })
          }
        >
          在这版成片上修改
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
      {plans.isError && (
        <p role="alert">
          无法读取计划 <Button onClick={() => void refreshPlan()}>重新读取</Button>
        </p>
      )}
      {plan?.film_revision && <FilmModelChoiceSummary plan={plan} />}
      {plan?.film_revision && (
        <FilmPlanRevision
          key={plan.id}
          projectId={projectId}
          runId={goal.id}
          revision={plan.film_revision}
          deliveredBase={plan.delivered_film_base}
        />
      )}
      {plan?.delivered_film_base && !plan.film_revision && (
        <OriginalFilmPlan
          key={plan.id}
          projectId={projectId}
          runId={plan.delivered_film_base.master_run_id}
          identity={plan.delivered_film_base}
        />
      )}
      {plan?.complete_film && (
        <CompleteFilmPlanCard
          projectId={projectId}
          plan={plan.complete_film}
          onReviseEpisode={canDiscuss ? (episode) => onDiscuss(goal, episode) : undefined}
          allowActions={
            !unread &&
            !plans.isError &&
            plan.id === goal.current_plan_id &&
            plan.revision === goal.current_plan_revision &&
            plan.decision_status === "accepted" &&
            ["waiting", "running"].includes(goal.status)
          }
          showDeliveryFirst={
            focusSection === "delivery" || goal.status === "succeeded" || Boolean(culture)
          }
        />
      )}
      {plan?.complete_film &&
        !plan.delivered_film_base &&
        !goal.archived_at &&
        !plans.isError &&
        !planStale &&
        plan.master_run_id === goal.id &&
        goal.unresolved_external_count === 0 &&
        ((goal.status === "planning" &&
          !goal.current_plan_id &&
          plan.decision_status === "pending") ||
          (goal.status === "paused" &&
            (plan.decision_status === "pending" ||
              (plan.id === goal.current_plan_id && plan.decision_status === "accepted")))) && (
          <FilmModelChoices
            key={plan.id + ":" + goal.revision}
            projectId={projectId}
            goal={goal}
            plan={plan}
            disabled={busy}
            onBusy={setModelChoicePending}
            onPreview={() => refreshPlan({ cancelRefetch: false, throwOnError: true })}
          />
        )}
      {plan && canDecidePlan && (
        <div aria-label={replacement ? "计划变更" : "完整制作方案决定"}>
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
              {goal.status === "paused" && <p>可选择确认后继续制作，或先保持暂停。</p>}
              {!replacement.applicable && (
                <p role="alert">这个替换计划的依据已变化，请重新制定。</p>
              )}
            </>
          )}
          <Button
            disabled={busy || plans.isError || planStale}
            onClick={() =>
              void requestDecision(false, replacement ? "确认更换计划" : "确认方案并持续制作")
            }
          >
            {replacement ? "确认更换计划" : "确认方案并持续制作"}
          </Button>
          {replacement && goal.status === "paused" && (
            <Button
              disabled={busy || plans.isError || planStale}
              onClick={() => void requestDecision(true, "确认更换并继续制作")}
            >
              确认更换并继续制作
            </Button>
          )}
          <Button
            disabled={busy || plans.isError}
            onClick={() => {
              if (submitting.current) return;
              submitting.current = true;
              decide.mutate({ target: plan, action: "rejected" });
            }}
          >
            拒绝计划
          </Button>
        </div>
      )}
      {decision && (filmPreview || batchPreview) && (
        <Dialog
          open={decisionOpen}
          title="核对制作授权"
          testId="director-authorization"
          onClose={() => {
            if (!submitting.current) setDecisionOpen(false);
          }}
          afterClose={() => {
            setDecision(null);
            if (focusAfterDecision.current) {
              focusAfterDecision.current = false;
              heading.current?.focus();
            }
          }}
          actions={
            <>
              <Button disabled={decide.isPending} onClick={() => setDecisionOpen(false)}>
                返回核对方案
              </Button>
              <Button
                tone="primary"
                disabled={
                  !decisionIsCurrent ||
                  checkingDecision ||
                  decisionCheckFailed ||
                  plans.isFetching ||
                  busy
                }
                onClick={() => {
                  if (
                    !decisionIsCurrent ||
                    checkingDecision ||
                    decisionCheckFailed ||
                    plans.isFetching ||
                    plans.isError ||
                    busy ||
                    submitting.current
                  )
                    return;
                  submitting.current = true;
                  decide.mutate({
                    target: decision.plan,
                    action: "accepted",
                    continueAfterApply: decision.continueAfterApply,
                  });
                }}
              >
                {decision.label}
              </Button>
            </>
          }
        >
          {filmPreview && (
            <>
              <p>
                {filmPreview.title} · v{decision.plan.revision}
              </p>
              <FilmModelChoiceSummary plan={decision.plan} showEgress />
              <FilmVersionImpact
                impacts={decision.plan.film_revision?.character_version_impacts ?? []}
              />
              <FilmVersionImpact
                impacts={decision.plan.film_revision?.scene_version_impacts ?? []}
                kind="scene"
              />
              {decision.plan.film_revision?.episode_impacts?.length ? (
                <FilmRevisionImpact impacts={decision.plan.film_revision.episode_impacts} />
              ) : (
                <p>
                  {decision.plan.delivered_film_base ? "交付范围" : "制作范围"} ·{" "}
                  {filmPreview.episodes
                    .map((episode) => `第 ${episode.episode_number} 集`)
                    .join("、")}
                  {decision.plan.delivered_film_base &&
                    "。本方案没有逐集影响记录，请返回查看改动再确认。"}
                </p>
              )}
              <p>
                本次预计新增 {filmPreview.new_provider_calls} 次供应商操作，目标累计上限{" "}
                {filmPreview.max_provider_calls} 次。
              </p>
            </>
          )}
          {batchPreview && (
            <>
              <p>
                {batchPreview.stage === "video" ? "批量视频" : "批量关键帧"} ·{" "}
                {batchPreview.shots.length} 个镜头， 最多 {batchPreview.max_provider_calls}{" "}
                次供应商操作。
              </p>
              <ul aria-label="批量镜头与生成设置">
                {batchPreview.shots.map((shot) => (
                  <li key={shot.shot_id}>
                    <strong>
                      镜头 {shot.shot_number} · {shot.model_id}
                    </strong>
                    <p>{shot.prompt}</p>
                    {shot.references.length > 0 && (
                      <ul aria-label="参考素材">
                        {shot.references.map((ref, index) => (
                          <li
                            key={`${ref.artifact_id ?? ref.asset_version_id ?? ref.purpose}:${index}`}
                          >
                            {ref.purpose}
                            {ref.role && ` · ${ref.role}`} ·{" "}
                            {ref.artifact_id ?? ref.asset_version_id ?? "无可用素材"}
                            {ref.delivery === "approximate" && " · 近似传递"}
                            {ref.delivery === "unsupported" && " · 不发送"}
                          </li>
                        ))}
                      </ul>
                    )}
                    <dl>
                      {Object.entries(shot.options).map(([key, value]) => (
                        <div key={key}>
                          <dt>{key}</dt>
                          <dd>{typeof value === "string" ? value : JSON.stringify(value)}</dd>
                        </div>
                      ))}
                    </dl>
                    {shot.approximations.length > 0 && (
                      <p>兼容调整 · {shot.approximations.join("、")}</p>
                    )}
                  </li>
                ))}
              </ul>
            </>
          )}
          <p>
            素材下载失败可恢复原任务。提交结果未知、可能已计费时，继续核对原任务。
            超出本次批准的生成次数、外发或修改范围时，导演会把变化列入新方案供你确认。
          </p>
          <p>
            {replacement && !decision.continueAfterApply
              ? "更换方案后保持暂停，恢复后按新方案制作。"
              : batchPreview
                ? "确认后，导演只为方案中的镜头创建候选。正式采用仍需你的确认。"
                : "确认后，导演按本方案的范围继续制作和交付。"}
          </p>
          {checkingDecision && <p role="status">正在核对最新方案和目标…</p>}
          {decisionCheckFailed && <p role="alert">无法读取当前方案，请返回后重新读取。</p>}
          {!decisionIsCurrent && <p role="alert">计划或目标状态已变化，请返回核对。</p>}
        </Dialog>
      )}
      {plan?.decision_status === "rejected" && <p>此计划已拒绝</p>}
      {decide.isError && (
        <Alert type="error" role="alert" description={agentErrorMessage(decide.error)} />
      )}
      {canDiscuss && (planStale || decide.isError) && (
        <Button onClick={() => onDiscuss(goal)}>按最新状态重新拟定方案</Button>
      )}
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
      {plan && plan.revision > 1 && (
        <Disclosure title="查看历史方案" lazy compact>
          <GoalPlanHistory projectId={projectId} goal={goal} />
        </Disclosure>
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
  focusRequest,
  canFocus = true,
  onDiscuss,
  onReviseDelivery,
  onReadyPlanChange,
}: {
  projectId: string;
  threadId: string;
  goalId: string;
  focusRequest?: DirectorGoalFocus | null;
  canFocus?: boolean;
  onDiscuss: DiscussGoal;
  onReviseDelivery?: (target: GoalDeliveryRevision) => void;
  onReadyPlanChange?: (goalId: string | null) => void;
}) {
  const goal = useDeliveryGoal(projectId, goalId);
  const card = useRef<HTMLElement>(null);
  const appliedFocus = useRef<DirectorGoalFocus | null>(null);
  useEffect(() => {
    if (!canFocus || !focusRequest || appliedFocus.current === focusRequest || !card.current)
      return;
    card.current.focus();
    appliedFocus.current = focusRequest;
  }, [canFocus, focusRequest, goal.data, goal.isError]);
  if (goal.isPending) return <p role="status">正在读取制作方案与进度…</p>;
  if (goal.isError)
    return (
      <section ref={card} tabIndex={-1} aria-label="制作目标读取失败">
        <Alert
          type="error"
          description="暂时无法读取制作目标。"
          action={<Button onClick={() => void goal.refetch()}>重新读取</Button>}
        />
      </section>
    );
  if (
    goal.data.id !== goalId ||
    goal.data.source_thread_id !== threadId ||
    goal.data.project_id !== projectId
  )
    return null;
  return (
    <section
      ref={card}
      className="director-action-card"
      tabIndex={-1}
      aria-label="本次制作方案与进度"
    >
      <GoalDetail
        key={goal.data.id}
        projectId={projectId}
        goal={goal.data}
        unread={false}
        onDiscuss={onDiscuss}
        onReviseDelivery={onReviseDelivery}
        focusSection={focusRequest?.section}
        onReadyPlanChange={onReadyPlanChange}
      />
    </section>
  );
}

export function DeliveryGoals({
  projectId,
  onDiscuss,
  onReviseDelivery,
}: {
  projectId: string;
  onDiscuss: DiscussGoal;
  onReviseDelivery?: (target: GoalDeliveryRevision) => void;
}) {
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState<string | null>(null);
  const goals = useDeliveryGoalPage(projectId, offset);
  const current = goals.data?.items.find((item) => item.id === selected) ?? goals.data?.items[0];
  const currentRead = useDeliveryGoal(projectId, current?.id);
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
          goal={currentRead.data ?? current}
          projectId={projectId}
          unread={goals.isError || currentRead.isError}
          onDiscuss={onDiscuss}
          onReviseDelivery={onReviseDelivery}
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
