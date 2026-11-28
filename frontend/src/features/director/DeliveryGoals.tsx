import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
import { Alert, Badge, Button, Dialog, Disclosure } from "../../components/ui";
import { apiGet } from "../../lib/api";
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
import { FilmPlanRevision, OriginalFilmPlan } from "./FilmPlanRevision";
import { filmStepNames } from "./completeFilmLabels";

type Goal = components["schemas"]["RunRead"];
export type GoalDiscussion = Pick<Goal, "id" | "goal" | "source_thread_id">;
export type DeliveredFilmBase = NonNullable<
  components["schemas"]["AgentRequest"]["delivered_film_base"]
>;
export type GoalDeliveryRevision = {
  goal: string;
  source_thread_id: string;
  base: DeliveredFilmBase;
};
type Plan = components["schemas"]["PlanRead"];
type Page = components["schemas"]["RunPage"];

type RequestedControl = {
  operation: MasterRunControl;
  revision: number;
  epoch: number;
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
const base = (projectId: string) =>
  `/api/v1/projects/${projectId}/director/master-runs`;

function replacementDetails(plan: Plan, goal: Goal) {
  const baseId = plan.plan_data?.supersedes_plan_id;
  if (typeof baseId !== "string") return null;
  const data = plan.plan_data;
  const basis = data.decision_basis as Record<string, unknown> | undefined;
  const dispositions = data.flow_dispositions;
  const effects = Array.isArray(dispositions)
    ? dispositions.map(
        (item) => (item as { disposition?: string } | null)?.disposition,
      )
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

function GoalDetail({
  projectId,
  goal,
  unread,
  onDiscuss,
  onReviseDelivery,
}: {
  projectId: string;
  goal: Goal;
  unread: boolean;
  onDiscuss: (goal: GoalDiscussion) => void;
  onReviseDelivery?: (target: GoalDeliveryRevision) => void;
}) {
  const client = useQueryClient();
  const [requested, setRequested] = useState<RequestedControl | null>(null);
  const [controlOpen, setControlOpen] = useState(false);
  const submitting = useRef(false);
  const actions = (Object.keys(controls) as MasterRunControl[]).filter(
    (operation) => goal.available_actions?.includes(operation),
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
  const plans = useQuery({
    queryKey: [...queryKeys.director.goals(projectId), goal.id, "plans"],
    queryFn: ({ signal }) =>
      apiGet<Plan[]>(
        `${base(projectId)}/${goal.id}/plans?limit=1`,
        undefined,
        signal,
      ),
    retry: false,
  });
  const plan = plans.data?.[0];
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
  const replacement =
    plan?.decision_status === "pending" ? replacementDetails(plan, goal) : null;
  const canDecidePlan =
    Boolean(plan?.complete_film) &&
    plan?.decision_status === "pending" &&
    !["cancelled", "succeeded", "failed", "stopping"].includes(goal.status) &&
    (replacement !== null || (plan.complete_film && !goal.current_plan_id));
  const verification = goal.last_verification;
  const culture = verification?.culture_review;
  const decide = useMutation({
    mutationFn: async ({
      action,
      continueAfterApply = false,
    }: {
      action: "accepted" | "rejected";
      continueAfterApply?: boolean;
    }) => {
      if (!plan) throw new Error("请先读取计划");
      const result = await applyDirectorAgentProposal(
        projectId,
        plan.proposal_id,
        {
          decisions: [{ item_id: plan.decision_ref, decision: action }],
          continue_after_apply: continueAfterApply,
        },
      );
      if (!result[action]?.includes(plan.decision_ref))
        throw new Error(
          String(result.failed?.[0]?.error ?? "计划已变化，请重新查看"),
        );
      return null;
    },
    retry: false,
    onSettled: () =>
      client.invalidateQueries({
        queryKey: queryKeys.director.goals(projectId),
      }),
  });
  const retryStep = useMutation({
    retry: false,
    mutationFn: (target: components["schemas"]["CompleteFilmRetryTarget"]) => {
      if (
        !(goal.retryable_steps ?? []).some(
          (step) =>
            step.instance_id === target.instance_id &&
            step.step_key === target.step_key,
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
  const busy =
    unread || decide.isPending || control.isPending || retryStep.isPending;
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
      <strong>{goal.goal}</strong>{" "}
      <Badge>{statuses[goal.status] ?? goal.status}</Badge>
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
          <div
            className="df-section-actions"
            role="group"
            aria-label="持续目标操作"
          >
            {actions.map((operation) => (
              <Button
                key={operation}
                disabled={busy}
                onClick={() => startControl(operation)}
              >
                {controls[operation].label}
              </Button>
            ))}
          </div>
        </div>
      )}
      {control.isPending && <p role="status">正在更新目标状态…</p>}
      {goal.production_stop && (
        <p role="status">
          已请求停止 {goal.production_stop.cancellation_requested_count ?? 0}{" "}
          个任务。 仍有 {goal.production_stop.in_flight_count ?? 0} 个任务在途，
          {goal.production_stop.unresolved_external_count ?? 0}{" "}
          个外部结果待核对。
          {Boolean(goal.production_stop.completed_after_cancel_count) &&
            `${goal.production_stop.completed_after_cancel_count} 个任务在停止后返回了完成结果。`}
        </p>
      )}
      {control.isError && (
        <p role="alert">未能确认控制结果，请核对最新目标状态后再决定。</p>
      )}
      {requested && (
        <Dialog
          open={controlOpen}
          title={controls.cancel.label}
          onClose={() => {
            if (!submitting.current) setControlOpen(false);
          }}
          afterClose={() =>
            setRequested((value) => (value === requested ? null : value))
          }
          actions={
            <>
              <Button
                disabled={control.isPending}
                onClick={() => setControlOpen(false)}
              >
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
          {!requestIsCurrent && (
            <p role="alert">目标已变化。请返回后重新选择操作。</p>
          )}
        </Dialog>
      )}
      {plans.isError && <p role="alert">无法读取计划</p>}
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
        <CompleteFilmPlanCard projectId={projectId} plan={plan.complete_film} />
      )}
      {plan && canDecidePlan && (
        <div aria-label={replacement ? "计划变更" : "完整制作方案决定"}>
          {replacement && (
            <>
              <p>
                当前计划 v{goal.current_plan_revision}，待确认 v{plan.revision}
                。
              </p>
              {replacement.objective && <p>新目标 · {replacement.objective}</p>}
              {replacement.reason && <p>{replacement.reason}</p>}
              <p>
                确认后保留 {replacement.retain} 个流程、替换{" "}
                {replacement.supersede} 个流程、取消 {replacement.cancel}{" "}
                个流程。已完成的成果和回执保留。
              </p>
              {goal.status === "paused" && (
                <p>可选择确认后继续制作，或先保持暂停。</p>
              )}
              {!replacement.applicable && (
                <p role="alert">这个替换计划的依据已变化，请重新制定。</p>
              )}
            </>
          )}
          <Button
            disabled={
              busy ||
              replacement?.applicable === false ||
              Boolean(plan.complete_film?.input_stale_reasons?.length)
            }
            onClick={() => decide.mutate({ action: "accepted" })}
          >
            {replacement
              ? "确认更换计划"
              : plan.complete_film
                ? "确认方案并持续制作"
                : "确认创作计划"}
          </Button>
          {replacement && goal.status === "paused" && (
            <Button
              disabled={
                busy ||
                replacement.applicable === false ||
                Boolean(plan.complete_film?.input_stale_reasons?.length)
              }
              onClick={() =>
                decide.mutate({ action: "accepted", continueAfterApply: true })
              }
            >
              确认更换并继续制作
            </Button>
          )}
          <Button
            disabled={busy}
            onClick={() => decide.mutate({ action: "rejected" })}
          >
            拒绝计划
          </Button>
        </div>
      )}
      {plan?.decision_status === "rejected" && <p>此计划已拒绝</p>}
      {decide.isError && (
        <Alert type="error" role="alert" description={String(decide.error)} />
      )}
      {verification && (
        <div
          aria-label={
            verification.source === "historical" ? "历史交付记录" : "交付结果"
          }
        >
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
              {culture.status === "pending" && (
                <p>请核对成片的宣传重点和文化表达。</p>
              )}
              {culture.status === "rejected" && (
                <p>此版本的文化表达需要修改。</p>
              )}
              {culture.status === "accepted" && (
                <p>此版本的宣传重点和文化表达已确认。</p>
              )}
            </section>
          )}
          {verification.checks.map((entry, index) => (
            <div key={index}>
              {entry.reason_code && (
                <p>{reasons[entry.reason_code] ?? entry.reason_code}</p>
              )}
              {entry.affected_episode_numbers?.length ? (
                <p>
                  需核对的分集{" "}
                  {entry.affected_episode_numbers
                    .map((number) => `第 ${number} 集`)
                    .join("、")}
                </p>
              ) : null}
              {entry.missing_episode_ranges?.map(([first, last]) => (
                <p key={first}>
                  {first === last ? `第 ${first} 集` : `第 ${first}–${last} 集`}{" "}
                  ·{" "}
                  {entry.reason_code?.startsWith("STORY_")
                    ? "缺少有效采纳回执"
                    : "尚未建立分集"}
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
        <BusinessFlowPanel
          key={goal.control_epoch}
          projectId={projectId}
          runId={goal.id}
        />
      </Disclosure>
    </article>
  );
}

export function ConversationGoalCard({
  projectId,
  threadId,
  goalId,
  onDiscuss,
  onReviseDelivery,
}: {
  projectId: string;
  threadId: string;
  goalId: string;
  onDiscuss: (goal: GoalDiscussion) => void;
  onReviseDelivery?: (target: GoalDeliveryRevision) => void;
}) {
  const goal = useQuery({
    queryKey: [...queryKeys.director.goals(projectId), "discussion", goalId],
    queryFn: ({ signal }) =>
      apiGet<Goal>(`${base(projectId)}/${goalId}`, undefined, signal),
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
  if (
    goal.data.source_thread_id !== threadId ||
    goal.data.project_id !== projectId
  )
    return null;
  return (
    <section aria-label="本次制作方案与进度">
      <GoalDetail
        projectId={projectId}
        goal={goal.data}
        unread={false}
        onDiscuss={onDiscuss}
        onReviseDelivery={onReviseDelivery}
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
  onDiscuss: (goal: GoalDiscussion) => void;
  onReviseDelivery?: (target: GoalDeliveryRevision) => void;
}) {
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState<string | null>(null);
  const goals = useQuery({
    queryKey: [...queryKeys.director.goals(projectId), "page", offset],
    queryFn: ({ signal }) =>
      apiGet<Page>(
        `${base(projectId)}?limit=10&offset=${offset}`,
        undefined,
        signal,
      ),
    retry: false,
  });
  const current =
    goals.data?.items.find((item) => item.id === selected) ??
    goals.data?.items[0];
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
          onReviseDelivery={onReviseDelivery}
        />
      )}
      {offset > 0 && (
        <Button onClick={() => setOffset(Math.max(0, offset - 10))}>
          上一页目标
        </Button>
      )}
      {goals.data?.next_offset != null && (
        <Button onClick={() => setOffset(goals.data!.next_offset!)}>
          下一页目标
        </Button>
      )}
    </section>
  );
}
