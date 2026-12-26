import type {
  DirectorTurnRead,
  DirectorTurnSummary,
} from "../../src/features/director/suggestion-types";

function field(record: unknown, key: string): unknown {
  return record && typeof record === "object" ? Reflect.get(record, key) : undefined;
}

function stringOrNull(value: unknown): string | null {
  return typeof value === "string" ? value : null;
}

export function directorTurnSummary(turn: DirectorTurnRead): DirectorTurnSummary {
  const proposalIds = turn.output_snapshot.proposal_ids;
  const nodeRunIds = turn.node_run_ids.filter((id): id is string => typeof id === "string");
  return {
    id: turn.id,
    project_id: turn.project_id,
    thread_id: turn.thread_id,
    turn_kind: turn.turn_kind,
    origin_agent_turn_id: turn.origin_agent_turn_id,
    scope_type: turn.scope_type,
    scope_entity_id: turn.scope_entity_id,
    request_key: turn.request_key,
    status: turn.status,
    wait_reason: turn.wait_reason,
    transport_status: turn.transport_status,
    runtime_execution_id: turn.runtime_execution_id,
    runtime_revision: turn.runtime_revision,
    revision: turn.revision,
    step_count: turn.step_count,
    last_error: turn.last_error,
    created_at: turn.created_at,
    updated_at: turn.updated_at,
    proposal_id: turn.proposal_id,
    proposal_ids: Array.isArray(proposalIds) ? proposalIds : [],
    node_run_ids: nodeRunIds,
    task: stringOrNull(turn.request_summary.task),
    user_instruction: stringOrNull(turn.intent_snapshot.user_instruction),
    intent_kind: stringOrNull(turn.intent_snapshot.kind),
    suggestion_summary: stringOrNull(turn.output_snapshot.change_summary),
    suggestion_decision: stringOrNull(field(turn.response_summary.user_decision, "decision")),
    next_action: stringOrNull(
      field(field(turn.response_summary.coordination, "current_action"), "action"),
    ),
    model_pass_count: null,
    source_evidence_redacted: Boolean(turn.source_evidence_redacted),
  };
}
