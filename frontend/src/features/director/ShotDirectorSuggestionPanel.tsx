import { Button } from "../../components/ui";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { ProjectDirectorAction } from "../../components/workstation/ProjectDirectorAction";
import { useProjectDirectorDraft } from "../../components/workstation/StudioSelection";
import { focusProjectDirector } from "../../components/workstation/projectNavigation";

import {
  decideDirectorRuntimeTurn,
  getDirectorTurn,
  listDirectorTurns,
  stopDirectorRuntimeTurn,
  suggestShotDesign,
} from "./api";
import { DirectorTurnStatus } from "./DirectorTurnStatus";
import type {
  DirectorInvocationEvidence,
  DirectorTurnRead,
  DirectorTurnSummary,
  ModelSlot,
  ShotDirectorSuggestion,
} from "./suggestion-types";
import { queryKeys } from "../../lib/queryKeys";
import type { ShotDesignDraft } from "../shots/ShotDesignPanel";
import type { ShotLite } from "../shots/api";

type ShotDirectorSuggestionPanelProps = {
  projectId: string;
  shot: ShotLite;
  dirty: boolean;
  onApplyDraft: (shot: ShotLite, draft: ShotDesignDraft) => void;
};

const EMPTY_TURNS: DirectorTurnSummary[] = [];
const MODEL_SLOTS = new Set<ModelSlot>([
  "planning.brief",
  "planning.script",
  "planning.storyboard",
  "visual.character",
  "visual.storyboard",
  "visual.keyframe",
  "visual.image_edit",
  "video.shot",
]);

function isModelSlot(value: string): value is ModelSlot {
  return (MODEL_SLOTS as ReadonlySet<string>).has(value);
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function formatState(state: Record<string, unknown>): string {
  return JSON.stringify(state, null, 2);
}

function newSuggestionRequestKey(shotId: string): string {
  return `suggestion:${shotId}:${globalThis.crypto.randomUUID()}`;
}

function objectValue(value: unknown): Record<string, unknown> | null {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function evidenceFromTurn(turn: DirectorTurnRead): DirectorInvocationEvidence | null {
  const resolution = turn.model_resolution;
  const slot = resolution.slot;
  const modelId = resolution.model_id;
  const bindingRef = resolution.model_binding_ref;
  if (
    !turn.output_hash ||
    typeof slot !== "string" ||
    !isModelSlot(slot) ||
    typeof modelId !== "string" ||
    typeof bindingRef !== "string"
  ) {
    return null;
  }
  const actualModel = turn.response_summary.actual_model;
  return {
    turn_id: turn.id,
    request_key: turn.request_key,
    context_hash: turn.context_hash,
    output_hash: turn.output_hash,
    slot,
    model_id: modelId,
    model_binding_ref: bindingRef,
    actual_model: typeof actualModel === "string" ? actualModel : null,
    transport_status: "succeeded",
    token_usage: turn.token_usage,
    reported_cost: turn.reported_cost,
    cost_status: turn.cost_status === "reported" ? "reported" : "unknown",
    currency: turn.currency,
    schema_repair_count: turn.schema_repair_count,
  };
}

function suggestionFromTurn(turn: DirectorTurnRead): ShotDirectorSuggestion | null {
  const output = turn.output_snapshot;
  if (
    typeof output.base_shot_version !== "number" ||
    typeof output.suggested_image_prompt !== "string" ||
    typeof output.suggested_video_prompt !== "string" ||
    !objectValue(output.suggested_director_state) ||
    typeof output.change_summary !== "string"
  ) {
    return null;
  }
  return {
    base_shot_version: output.base_shot_version,
    suggested_image_prompt: output.suggested_image_prompt,
    suggested_video_prompt: output.suggested_video_prompt,
    suggested_director_state: objectValue(output.suggested_director_state)!,
    change_summary: output.change_summary,
    director_evidence: evidenceFromTurn(turn),
  };
}

/**
 * One-shot Director suggestion surface.
 *
 * Applying a suggestion records the decision and attaches its exact identity
 * to the local draft. The design editor owns the separate Save action.
 */
export function ShotDirectorSuggestionPanel({
  projectId,
  shot,
  dirty,
  onApplyDraft,
}: ShotDirectorSuggestionPanelProps) {
  const queryClient = useQueryClient();
  const readDirectorDraft = useProjectDirectorDraft(projectId);
  const [newProposal, setProposal] = useState<ShotDirectorSuggestion | null>(null);
  const [applied, setApplied] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [dismissedTurnIds, setDismissedTurnIds] = useState<Set<string>>(() => new Set());

  const turnsKey = queryKeys.director.turns(projectId, "shot", shot.id);
  const turnsQuery = useQuery({
    queryKey: turnsKey,
    queryFn: ({ signal }) => listDirectorTurns(projectId, "shot", shot.id, 10, signal),
    retry: false,
  });
  const turns = turnsQuery.data ?? EMPTY_TURNS;
  const restorable = newProposal
    ? undefined
    : turns.find(
        (turn) =>
          turn.status === "awaiting_user" &&
          turn.task === "shot_director_suggestion" &&
          !dismissedTurnIds.has(turn.id) &&
          turn.suggestion_decision !== "reject",
      );
  const restoredTurn = useQuery({
    queryKey: [...turnsKey, "suggestion", restorable?.id, restorable?.revision],
    queryFn: async ({ signal }) => {
      const detail = await getDirectorTurn(projectId, restorable!.id, signal);
      if (
        detail.id !== restorable!.id ||
        detail.project_id !== projectId ||
        detail.scope_type !== "shot" ||
        detail.scope_entity_id !== shot.id
      ) {
        throw new Error("该导演建议不属于当前镜头。");
      }
      if (
        detail.revision !== restorable!.revision ||
        detail.status !== "awaiting_user" ||
        objectValue(detail.response_summary.user_decision)?.decision === "reject"
      )
        return null;
      return suggestionFromTurn(detail);
    },
    enabled: Boolean(restorable) && !turnsQuery.isError,
    retry: false,
  });
  const proposal = newProposal ?? restoredTurn.data ?? null;
  const proposalTurnId = proposal?.director_evidence?.turn_id;
  const stale = proposal !== null && proposal.base_shot_version !== shot.version;

  async function refreshTurns() {
    await queryClient.invalidateQueries({ queryKey: turnsKey, exact: true });
  }

  useEffect(() => {
    setProposal(null);
    setApplied(false);
    setMessage(null);
    setDismissedTurnIds(new Set());
  }, [shot.id]);

  const request = useMutation({
    mutationKey: ["director-intent", projectId, shot.id],
    mutationFn: (instruction: string) => {
      if (dirty) {
        throw new Error("请先保存或撤销未保存的镜头设计，再请求导演建议。");
      }
      return suggestShotDesign(projectId, shot.id, {
        scene_id: shot.scene_id,
        shot_id: shot.id,
        expected_shot_version: shot.version,
        user_instruction: instruction.trim(),
        request_key: newSuggestionRequestKey(shot.id),
      });
    },
    onSuccess: (result) => {
      setProposal(result);
      setApplied(false);
      setMessage(null);
      void refreshTurns();
    },
    onError: (error: unknown) => {
      setProposal(null);
      setMessage(`建议生成失败：${errorMessage(error)}`);
    },
  });

  const proposalTurn = turns.find((turn) => turn.id === proposalTurnId);
  const proposalTurnInactive = Boolean(proposalTurn && proposalTurn.status !== "awaiting_user");
  const canDecide =
    proposalTurn?.status === "awaiting_user" &&
    Boolean(proposalTurn.runtime_execution_id) &&
    proposalTurn.runtime_revision != null &&
    !turnsQuery.isError &&
    !stale &&
    !applied &&
    !request.isPending;
  const canApply = canDecide && !dirty;
  async function persistDetachedDecision(
    evidence: DirectorInvocationEvidence,
    target: ShotLite,
    decision: "accept" | "reject",
    acceptedOperationIndices: number[],
  ) {
    const current = await getDirectorTurn(projectId, evidence.turn_id);
    if (["stale", "cancelled", "failed"].includes(current.status)) {
      throw new Error(`该导演轮次已${current.status}，不能再应用。`);
    }
    if (!current.runtime_execution_id) {
      throw new Error("该导演轮次缺少执行身份，无法保存决定。");
    }
    if (
      current.project_id !== target.project_id ||
      current.scope_type !== "shot" ||
      current.scope_entity_id !== target.id ||
      current.output_hash !== evidence.output_hash
    ) {
      throw new Error("该导演建议已变化，请重新读取后再决定。");
    }
    return decideDirectorRuntimeTurn(projectId, current, {
      decision,
      accepted_operation_indices: acceptedOperationIndices,
    });
  }

  const proposalDecision = useMutation({
    mutationFn: ({
      decision,
      suggestion,
      shot: target,
    }: {
      decision: "accept" | "reject";
      suggestion: ShotDirectorSuggestion;
      shot: ShotLite;
      applyDraft: ShotDirectorSuggestionPanelProps["onApplyDraft"];
    }) => {
      const evidence = suggestion.director_evidence;
      if (!evidence) throw new Error("该建议没有可恢复的导演轮次，不能记录决定。");
      return persistDetachedDecision(evidence, target, decision, decision === "accept" ? [0] : []);
    },
    onSuccess: (turn, variables) => {
      setDismissedTurnIds((current) => new Set(current).add(turn.id));
      if (variables.decision === "accept") {
        if (
          !turn.output_hash ||
          turn.output_hash !== variables.suggestion.director_evidence?.output_hash ||
          turn.project_id !== variables.shot.project_id ||
          turn.scope_type !== "shot" ||
          turn.scope_entity_id !== variables.shot.id
        ) {
          setMessage("无法确认该建议属于当前镜头，草稿已保留。");
          return;
        }
        variables.applyDraft(variables.shot, {
          image_prompt: variables.suggestion.suggested_image_prompt,
          video_prompt: variables.suggestion.suggested_video_prompt,
          director_state: variables.suggestion.suggested_director_state,
          suggestion: { turn_id: turn.id, output_hash: turn.output_hash },
        });
        setApplied(true);
        setMessage("采纳决定已保存，建议已应用到镜头草稿；请点击“保存设计”写入服务器事实。");
      } else {
        setProposal(null);
        setApplied(false);
        setMessage("拒绝决定已保存；相同创作上下文不会重新生成这条建议。");
      }
      void refreshTurns();
    },
    onError: (error: unknown) => setMessage(`保存建议决定失败：${errorMessage(error)}`),
  });

  const turnControl = useMutation({
    mutationFn: async ({
      turn,
      action,
    }: {
      turn: DirectorTurnSummary;
      action: "stop" | "refresh";
    }): Promise<void> => {
      if (action === "stop") {
        if (!turn.runtime_execution_id) {
          throw new Error("该导演轮次缺少执行身份，无法停止。");
        }
        await stopDirectorRuntimeTurn(projectId, turn);
      } else {
        if (restoredTurn.isError && restorable?.id === turn.id) {
          await restoredTurn.refetch({ throwOnError: true });
        } else {
          await getDirectorTurn(projectId, turn.id);
        }
      }
    },
    onSuccess: () => void refreshTurns(),
    onError: (error: unknown) => setMessage(`导演状态更新失败：${errorMessage(error)}`),
  });

  function applyProposal() {
    if (!canApply || !proposal || proposalDecision.isPending) return;
    proposalDecision.mutate({
      decision: "accept",
      suggestion: proposal,
      shot,
      applyDraft: onApplyDraft,
    });
  }

  function discardProposal() {
    if (!canDecide || !proposal || proposalDecision.isPending) return;
    proposalDecision.mutate({
      decision: "reject",
      suggestion: proposal,
      shot,
      applyDraft: onApplyDraft,
    });
  }

  return (
    <section
      className="qc-shot-director-suggestion"
      data-testid="shot-director-suggestion-panel"
      data-shot-id={shot.id}
    >
      <header>
        <div>
          <span className="director-stage-kicker">导演建议</span>
          <strong>导演分析与建议</strong>
        </div>
        <span className="qc-shot-production-version">v{shot.version}</span>
      </header>

      <DirectorTurnStatus
        turns={turns}
        loading={turnsQuery.isLoading}
        syncError={turnsQuery.isError ? errorMessage(turnsQuery.error) : null}
        busyTurnId={turnControl.isPending ? (turnControl.variables?.turn.id ?? null) : null}
        requestPending={request.isPending}
        requestFailed={request.isError}
        onStop={(turn) => turnControl.mutate({ turn, action: "stop" })}
        onRefresh={(turn) => turnControl.mutate({ turn, action: "refresh" })}
      />

      <ProjectDirectorAction>
        <Button
          type="button"
          data-testid="request-shot-director-suggestion"
          onClick={() => {
            const instruction = readDirectorDraft();
            if (!instruction) {
              focusProjectDirector();
              setMessage("请先在项目导演写下镜头要求。");
              return;
            }
            if ([...instruction].length > 4000) {
              focusProjectDirector();
              setMessage("请将镜头要求缩短到 4000 字以内。");
              return;
            }
            request.mutate(instruction);
          }}
          disabled={request.isPending || dirty}
        >
          {request.isPending ? "正在生成建议…" : "生成镜头建议"}
        </Button>
      </ProjectDirectorAction>

      {dirty && (
        <p
          className="qc-shot-director-suggestion-hint"
          data-testid="suggestion-dirty-guard"
          role="status"
        >
          请先保存或撤销未保存的镜头设计，再请求导演建议。
        </p>
      )}

      {restorable && restoredTurn.isLoading && <p role="status">正在读取待确认的镜头建议…</p>}
      {restorable && restoredTurn.isError && (
        <p role="alert">镜头建议读取失败，请刷新服务器状态。</p>
      )}

      {proposal && (
        <article
          className="qc-shot-director-suggestion-proposal"
          data-testid="shot-director-suggestion-proposal"
          data-base-shot-version={proposal.base_shot_version}
        >
          <header>
            <strong>提案预览 · 基于 Shot v{proposal.base_shot_version}</strong>
            {stale && <span className="qc-shot-director-suggestion-stale">已过期</span>}
          </header>
          <p data-testid="suggestion-change-summary">{proposal.change_summary}</p>
          {proposal.director_evidence && (
            <p className="muted" data-testid="suggestion-model-evidence">
              模型 {proposal.director_evidence.actual_model ?? proposal.director_evidence.model_id}{" "}
              · 调用 {proposal.director_evidence.turn_id.slice(0, 8)} · 自动格式修复{" "}
              {proposal.director_evidence.schema_repair_count}/1 ·
              {proposal.director_evidence.cost_status === "reported"
                ? ` ${proposal.director_evidence.reported_cost} ${proposal.director_evidence.currency}`
                : " 费用未返回"}
            </p>
          )}

          <div className="qc-shot-director-suggestion-diff" data-testid="suggestion-diff">
            <section>
              <h4>图片提示词</h4>
              <div>
                <span>旧</span>
                <pre data-testid="suggestion-old-image-prompt">{shot.image_prompt || "（空）"}</pre>
              </div>
              <div>
                <span>新</span>
                <pre data-testid="suggestion-new-image-prompt">
                  {proposal.suggested_image_prompt || "（空）"}
                </pre>
              </div>
            </section>
            <section>
              <h4>视频提示词</h4>
              <div>
                <span>旧</span>
                <pre data-testid="suggestion-old-video-prompt">{shot.video_prompt || "（空）"}</pre>
              </div>
              <div>
                <span>新</span>
                <pre data-testid="suggestion-new-video-prompt">
                  {proposal.suggested_video_prompt || "（空）"}
                </pre>
              </div>
            </section>
            <section>
              <h4>导演状态</h4>
              <div>
                <span>旧</span>
                <pre data-testid="suggestion-old-director-state">
                  {formatState(shot.director_state)}
                </pre>
              </div>
              <div>
                <span>新</span>
                <pre data-testid="suggestion-new-director-state">
                  {formatState(proposal.suggested_director_state)}
                </pre>
              </div>
            </section>
          </div>

          {stale && (
            <p
              className="qc-shot-director-suggestion-hint"
              data-testid="suggestion-stale-guard"
              role="alert"
            >
              当前镜头版本已变化，不能应用这条旧建议；请重新生成。
            </p>
          )}
          {proposalTurnInactive && !stale ? (
            <p className="qc-shot-director-suggestion-hint" role="alert">
              该导演轮次已变为 {proposalTurn?.status}，当前预览不能再应用。
            </p>
          ) : null}
          {dirty && !stale && (
            <p
              className="qc-shot-director-suggestion-hint"
              data-testid="suggestion-apply-dirty-guard"
              role="status"
            >
              当前镜头有未保存修改；请先保存或撤销后再应用建议。
            </p>
          )}
          {!stale && !applied && !proposalTurnInactive && !request.isPending && !canDecide && (
            <div className="qc-shot-director-suggestion-hint">
              <span role="status">
                {!proposalTurnId
                  ? "这条建议缺少可继续的导演记录。"
                  : turnsQuery.isError
                    ? "暂时无法读取建议状态，请重新读取。"
                    : "正在准备这条建议，完成后可采纳或丢弃。"}
              </span>
              {proposalTurnId && (turnsQuery.isError || !proposalTurn) && (
                <Button
                  tone="ghost"
                  disabled={turnsQuery.isFetching}
                  onClick={() => void turnsQuery.refetch()}
                >
                  重新读取建议状态
                </Button>
              )}
            </div>
          )}
          <div className="qc-shot-director-suggestion-actions">
            <Button
              type="button"
              data-testid="apply-shot-director-suggestion"
              onClick={applyProposal}
              disabled={!canApply || proposalDecision.isPending}
            >
              {applied ? "已应用到草稿" : "应用到镜头草稿"}
            </Button>
            <Button
              type="button"
              data-testid="discard-shot-director-suggestion"
              onClick={discardProposal}
              disabled={!canDecide || proposalDecision.isPending}
            >
              丢弃建议
            </Button>
          </div>
        </article>
      )}

      {message && (
        <p
          className={
            message.startsWith("建议生成失败")
              ? "qc-shot-director-suggestion-error"
              : "qc-shot-director-suggestion-message"
          }
          role={message.startsWith("建议生成失败") ? "alert" : "status"}
        >
          {message}
        </p>
      )}
      <p className="qc-shot-director-suggestion-footer">
        建议只生成预览，不会自动保存、采纳或生产。
      </p>
    </section>
  );
}
