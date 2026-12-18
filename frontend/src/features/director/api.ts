import { ApiError, apiGet, apiGetList, apiSend, fetchCsrf } from "../../lib/api";
import { getSelectedWorkspaceId } from "../../lib/navigationPreferences";
import type { components, paths } from "../../shared/api/generated";
import type { DirectorTurnRead, ShotDirectorSuggestion } from "./suggestion-types";

/**
 * Director request routes, kept in the generated OpenAPI contract's own
 * spelling (`{project_id}` placeholders). `:projectId` is substituted at call
 * time; `tests/unit/directorApiContract.test.ts` proves each template exists in
 * the generated contract, so a route the backend does not serve cannot be
 * shipped silently.
 */
export const DIRECTOR_ROUTE_TEMPLATES = {
  suggestion: "/api/v1/projects/{project_id}/director/shots/{shot_id}/suggestion",
  turns: "/api/v1/projects/{project_id}/director/turns",
  turn: "/api/v1/projects/{project_id}/director/turns/{turn_id}",
  runtimeTurnDecision: "/api/v1/projects/{project_id}/director/runtime/turns/{turn_id}/decision",
  runtimeTurnStop: "/api/v1/projects/{project_id}/director/runtime/turns/{turn_id}/stop",
  agentTurnStop: "/api/v1/projects/{project_id}/director/agent/turns/{turn_id}/stop",
  interject: "/api/v1/projects/{project_id}/director/agent/turns/{turn_id}/interjections",
  turnLive: "/api/v1/projects/{project_id}/director/turns/{turn_id}/live",
  runtimeTurnResume: "/api/v1/projects/{project_id}/director/runtime/turns/{turn_id}/resume",
  capabilities: "/api/v1/projects/{project_id}/director/capabilities",
  agentThreads: "/api/v1/projects/{project_id}/director/threads",
  agentThread: "/api/v1/projects/{project_id}/director/threads/{thread_id}",
  agentMemoryPromote:
    "/api/v1/projects/{project_id}/director/threads/{thread_id}/memory/{item_id}/promote",
  personalCreativeSkill: "/api/v1/projects/{project_id}/director/personal-creative-skill",
  agentMessages: "/api/v1/projects/{project_id}/director/threads/{thread_id}/messages",
  agentRequest: "/api/v1/projects/{project_id}/director/threads/{thread_id}/requests",
  agentActivity: "/api/v1/projects/{project_id}/director/turns/{turn_id}/tools",
  agentProposal: "/api/v1/projects/{project_id}/director/proposals/{proposal_id}",
  agentApply: "/api/v1/projects/{project_id}/director/proposals/{proposal_id}/apply",
  masterRunPause: "/api/v1/projects/{project_id}/director/master-runs/{run_id}/pause",
  masterRunResume: "/api/v1/projects/{project_id}/director/master-runs/{run_id}/resume",
  masterRunCancel: "/api/v1/projects/{project_id}/director/master-runs/{run_id}/cancel",
  businessFlows: "/api/v1/projects/{project_id}/director/master-runs/{run_id}/business-flows",
  businessFlow: "/api/v1/projects/{project_id}/director/business-flows/{flow_id}",
  businessFlowAttempts:
    "/api/v1/projects/{project_id}/director/business-flows/{flow_id}/steps/{step_id}/attempts",
  businessFlowSteps: "/api/v1/projects/{project_id}/director/business-flows/{flow_id}/steps",
} as const;

export type DirectorRouteKey = keyof typeof DIRECTOR_ROUTE_TEMPLATES;

export function isDirectorTargetChanged(status?: string | null): boolean {
  return status === "stale";
}

const masterRunControls = {
  pause: "masterRunPause",
  resume: "masterRunResume",
  cancel: "masterRunCancel",
} as const;

export type MasterRunControl = keyof typeof masterRunControls;

export async function controlMasterRun(
  projectId: string,
  runId: string,
  operation: MasterRunControl,
  revision: number,
): Promise<components["schemas"]["ControlReceipt"]> {
  const csrf = await fetchCsrf();
  const input: components["schemas"]["ControlRequest"] = {
    expected_revision: revision,
    reason: "",
  };
  return apiSend(
    "POST",
    directorPath(projectId, masterRunControls[operation], { run_id: runId }),
    input,
    csrf,
  );
}

export async function retryMasterRunStep(
  projectId: string,
  runId: string,
  input: components["schemas"]["CompleteFilmRetryRequest"],
): Promise<components["schemas"]["RunRead"]> {
  const csrf = await fetchCsrf();
  return apiSend(
    "POST",
    `/api/v1/projects/${projectId}/director/master-runs/${runId}/retry-step`,
    input,
    csrf,
  );
}

/** Fill every `{placeholder}` with the identifier supplied for it. */
function withIdentifiers(template: string, identifiers: Record<string, string | number>): string {
  return template.replace(/\{([a-z_]+)\}/g, (_match, name: string) => {
    const value = identifiers[name];
    if (value === undefined) throw new Error(`导演路由缺少标识：${name}`);
    return String(value);
  });
}

/** Build one request path from a contract route template. */
export function directorPath(
  projectId: string,
  route: DirectorRouteKey,
  identifiers: Record<string, string | number> = {},
): string {
  return withIdentifiers(DIRECTOR_ROUTE_TEMPLATES[route], {
    project_id: projectId,
    ...identifiers,
  });
}

/** Report the effective Director engine and why a new runtime turn may be blocked. */
export type DirectorCapabilitiesRead = components["schemas"]["DirectorCapabilitiesRead"];
export function fetchDirectorCapabilities(projectId: string): Promise<DirectorCapabilitiesRead> {
  return apiGet<DirectorCapabilitiesRead>(directorPath(projectId, "capabilities"));
}

/** Request one read-only suggestion for a selected Shot. */
export async function suggestShotDesign(
  projectId: string,
  shotId: string,
  input: {
    scene_id: string;
    shot_id: string;
    expected_shot_version: number;
    user_instruction: string;
    request_key: string;
  },
): Promise<ShotDirectorSuggestion> {
  const csrf = await fetchCsrf();
  return apiSend("POST", directorPath(projectId, "suggestion", { shot_id: shotId }), input, csrf);
}

export async function listDirectorTurns(
  projectId: string,
  scopeType: string,
  scopeEntityId: string,
  limit = 10,
  signal?: AbortSignal,
): Promise<DirectorTurnRead[]> {
  const search = new URLSearchParams({
    scope_type: scopeType,
    scope_entity_id: scopeEntityId,
    limit: String(limit),
  });
  const rows = await apiGetList<DirectorTurnRead>(
    `${directorPath(projectId, "turns")}?${search.toString()}`,
    undefined,
    signal,
  );
  if (!Array.isArray(rows)) throw new Error("导演轮次列表响应无效");
  return rows;
}

export function getDirectorTurn(projectId: string, turnId: string): Promise<DirectorTurnRead> {
  return apiGet(directorPath(projectId, "turn", { turn_id: turnId }));
}

export type ShotSuggestionDraftRef = components["schemas"]["ShotSuggestionDraftRef"];

export async function discardAcceptedShotSuggestion(
  projectId: string,
  shotId: string,
  suggestion: ShotSuggestionDraftRef,
): Promise<void> {
  const turn = await getDirectorTurn(projectId, suggestion.turn_id);
  if (
    turn.project_id !== projectId ||
    turn.scope_type !== "shot" ||
    turn.scope_entity_id !== shotId ||
    turn.output_hash !== suggestion.output_hash
  ) {
    throw new Error("该导演建议已变化，草稿已保留。");
  }
  await decideDirectorRuntimeTurn(projectId, turn, {
    decision: "discard_draft",
    accepted_operation_indices: [],
  });
}

export async function decideDirectorRuntimeTurn(
  projectId: string,
  turn: DirectorTurnRead,
  input: {
    decision: "accept" | "reject" | "discard_draft";
    accepted_operation_indices: number[];
  },
): Promise<DirectorTurnRead> {
  if (turn.runtime_revision == null) throw new Error("导演运行时尚未到达决定检查点");
  const csrf = await fetchCsrf();
  return apiSend(
    "POST",
    directorPath(projectId, "runtimeTurnDecision", { turn_id: turn.id }),
    {
      ...input,
      signal_id: globalThis.crypto.randomUUID(),
      expected_revision: turn.revision,
      expected_runtime_revision: turn.runtime_revision,
    },
    csrf,
  );
}

export async function stopDirectorRuntimeTurn(
  projectId: string,
  turn: DirectorTurnRead,
): Promise<DirectorTurnRead> {
  const csrf = await fetchCsrf();
  if (turn.turn_kind === "agent") {
    await apiSend<components["schemas"]["AgentTurnResult"]>(
      "POST",
      directorPath(projectId, "agentTurnStop", { turn_id: turn.id }),
      {
        expected_revision: turn.revision,
        request_key: globalThis.crypto.randomUUID(),
      },
      csrf,
    );
    return getDirectorTurn(projectId, turn.id);
  }
  return apiSend(
    "POST",
    directorPath(projectId, "runtimeTurnStop", { turn_id: turn.id }),
    {
      request_id: globalThis.crypto.randomUUID(),
      expected_runtime_revision: turn.runtime_revision,
      expected_turn_revision: turn.revision,
    },
    csrf,
  );
}

export async function refreshDirectorTurn(
  projectId: string,
  turn: DirectorTurnRead,
): Promise<DirectorTurnRead> {
  return getDirectorTurn(projectId, turn.id);
}

export type AgentTurnResult = components["schemas"]["AgentTurnResult"];
export type AgentAcceptance = components["schemas"]["AgentAcceptance"];
export type AgentRequestState = components["schemas"]["AgentRequestState"];
export type AgentThreadRead = components["schemas"]["DirectorAgentThreadRead"];
export type AgentProposalRead = components["schemas"]["DirectorAgentProposalRead"];
export type AgentActivityRead =
  paths["/api/v1/projects/{project_id}/director/turns/{turn_id}/tools"]["get"]["responses"][200]["content"]["application/json"];

export function findProjectDirectorThread(projectId: string, signal?: AbortSignal) {
  const query = new URLSearchParams({ scope_type: "project", scope_entity_id: projectId });
  return apiGet<components["schemas"]["DirectorAgentThreadRef"] | null>(
    `${directorPath(projectId, "agentThreads")}?${query}`,
    undefined,
    signal,
  );
}

export async function openProjectDirectorThread(projectId: string) {
  const csrf = await fetchCsrf();
  return apiSend<components["schemas"]["DirectorAgentThreadRef"]>(
    "POST",
    directorPath(projectId, "agentThreads"),
    { scope_type: "project", scope_entity_id: projectId },
    csrf,
  );
}

export function readDirectorAgentThread(
  projectId: string,
  threadId: string,
  offset?: number,
  signal?: AbortSignal,
): Promise<AgentThreadRead> {
  const query = new URLSearchParams({ limit: "20" });
  if (offset !== undefined) query.set("offset", String(offset));
  return apiGet(
    `${directorPath(projectId, "agentThread", { thread_id: threadId })}?${query}`,
    undefined,
    signal,
  );
}

export async function promoteDirectorMemory(
  projectId: string,
  threadId: string,
  itemId: string,
) {
  return apiSend<components["schemas"]["DirectorMemoryRead"]>(
    "POST",
    directorPath(projectId, "agentMemoryPromote", { thread_id: threadId, item_id: itemId }),
    undefined,
    await fetchCsrf(),
  );
}

export async function withdrawDirectorMemoryPromotion(
  projectId: string,
  threadId: string,
  itemId: string,
) {
  return apiSend<components["schemas"]["DirectorMemoryRead"]>(
    "DELETE",
    directorPath(projectId, "agentMemoryPromote", { thread_id: threadId, item_id: itemId }),
    undefined,
    await fetchCsrf(),
  );
}

export async function saveDirectorPersonalCreativeSkill(
  projectId: string,
  source: components["schemas"]["DirectorPersonalSkillSave"],
) {
  return apiSend<components["schemas"]["DirectorPersonalSkillRead"]>(
    "PUT",
    directorPath(projectId, "personalCreativeSkill"),
    source,
    await fetchCsrf(),
  );
}

export async function removeDirectorPersonalCreativeSkill(
  projectId: string,
  expectedVersion: number,
) {
  const query = new URLSearchParams({ expected_version: String(expectedVersion) });
  return apiSend<components["schemas"]["DirectorPersonalSkillRead"]>(
    "DELETE",
    `${directorPath(projectId, "personalCreativeSkill")}?${query}`,
    undefined,
    await fetchCsrf(),
  );
}

export async function sendDirectorAgentMessage(
  projectId: string,
  threadId: string,
  input: components["schemas"]["AgentRequest"],
): Promise<AgentAcceptance> {
  let csrf: string;
  try {
    csrf = await fetchCsrf();
  } catch (error) {
    if (error instanceof ApiError)
      throw new ApiError(error.message, error.status, error.code, {
        ...error.details,
        request_accepted: false,
      });
    throw new ApiError(
      error instanceof Error ? error.message : "无法确认请求身份，尚未发送。",
      0,
      "DIRECTOR_AGENT_CSRF_UNAVAILABLE",
      { request_accepted: false },
    );
  }
  return apiSend(
    "POST",
    directorPath(projectId, "agentMessages", { thread_id: threadId }),
    input,
    csrf,
  );
}

export async function getDirectorAgentRequest(
  projectId: string,
  threadId: string,
  requestKey: string,
  signal?: AbortSignal,
): Promise<AgentRequestState | null> {
  try {
    const query = new URLSearchParams({ request_key: requestKey });
    return await apiGet<AgentRequestState>(
      `${directorPath(projectId, "agentRequest", { thread_id: threadId })}?${query}`,
      undefined,
      signal,
    );
  } catch (error) {
    if (
      error instanceof ApiError &&
      error.status === 404 &&
      (error.code === "AGENT_REQUEST_NOT_FOUND" || error.details.code === "AGENT_REQUEST_NOT_FOUND")
    )
      return null;
    throw error;
  }
}

export function listDirectorAgentActivity(
  projectId: string,
  turnId: string,
  offset = 0,
  signal?: AbortSignal,
): Promise<AgentActivityRead> {
  return apiGet(
    `${directorPath(projectId, "agentActivity", { turn_id: turnId })}?limit=20&offset=${offset}`,
    undefined,
    signal,
  );
}

export function getDirectorAgentProposal(
  projectId: string,
  proposalId: string,
  signal?: AbortSignal,
): Promise<AgentProposalRead> {
  return apiGet(
    directorPath(projectId, "agentProposal", { proposal_id: proposalId }),
    undefined,
    signal,
  );
}

export async function applyDirectorAgentProposal(
  projectId: string,
  proposalId: string,
  input: components["schemas"]["PartialApplyInput"],
): Promise<components["schemas"]["PartialApplyResult"]> {
  const csrf = await fetchCsrf();
  return apiSend(
    "POST",
    directorPath(projectId, "agentApply", { proposal_id: proposalId }),
    input,
    csrf,
  );
}

export async function stopDirectorAgentTurn(
  projectId: string,
  turnId: string,
  input: components["schemas"]["DirectorAgentStopBody"],
): Promise<AgentTurnResult> {
  const csrf = await fetchCsrf();
  return apiSend(
    "POST",
    directorPath(projectId, "agentTurnStop", { turn_id: turnId }),
    input,
    csrf,
  );
}

export async function sendDirectorInterjection(
  projectId: string,
  turnId: string,
  workspaceId: string,
  input: components["schemas"]["DirectorInterjectionBody"],
) {
  const csrf = await fetchCsrf();
  if (getSelectedWorkspaceId() !== workspaceId)
    throw new ApiError("工作空间已变更", 409, "DIRECTOR_INTERJECTION_SCOPE");
  return apiSend<components["schemas"]["DirectorInterjectionRead"]>(
    "POST",
    directorPath(projectId, "interject", { turn_id: turnId }),
    input,
    csrf,
    undefined,
    workspaceId,
  );
}

export function getDirectorTurnLive(
  projectId: string,
  turnId: string,
  workspaceId: string,
  signal: AbortSignal,
) {
  return apiGet<components["schemas"]["TurnStreamSnapshot"]>(
    directorPath(projectId, "turnLive", { turn_id: turnId }),
    workspaceId,
    signal,
  );
}

export async function retryDirectorAgentTurn(
  projectId: string,
  turnId: string,
  input: components["schemas"]["DirectorAgentRetryBody"],
): Promise<components["schemas"]["AgentAcceptance"]> {
  const csrf = await fetchCsrf();
  return apiSend(
    "POST",
    `/api/v1/projects/${projectId}/director/agent/turns/${turnId}/retry`,
    input,
    csrf,
  );
}
export type BusinessFlowRead = components["schemas"]["BusinessFlowRead"];
export type BusinessStepRead = components["schemas"]["BusinessStepRead"];
export function readBusinessFlow(projectId: string, flowId: string, signal?: AbortSignal) {
  return apiGet<BusinessFlowRead>(
    directorPath(projectId, "businessFlow", { flow_id: flowId }),
    undefined,
    signal,
  );
}

export function listBusinessFlows(
  projectId: string,
  runId: string,
  offset = 0,
  signal?: AbortSignal,
) {
  return apiGet<components["schemas"]["BusinessFlowPage"]>(
    directorPath(projectId, "businessFlows", { run_id: runId }) + `?limit=20&offset=${offset}`,
    undefined,
    signal,
  );
}

export function listBusinessFlowSteps(
  projectId: string,
  flowId: string,
  offset = 0,
  signal?: AbortSignal,
) {
  return apiGet<components["schemas"]["BusinessStepPage"]>(
    directorPath(projectId, "businessFlowSteps", { flow_id: flowId }) +
      `?limit=20&offset=${offset}`,
    undefined,
    signal,
  );
}

export function listBusinessFlowAttempts(
  projectId: string,
  flowId: string,
  stepId: string,
  offset = 0,
  signal?: AbortSignal,
) {
  return apiGet<components["schemas"]["StepAttemptPage"]>(
    directorPath(projectId, "businessFlowAttempts", { flow_id: flowId, step_id: stepId }) +
      `?limit=20&offset=${offset}`,
    undefined,
    signal,
  );
}

export type RuntimeResumeRead = components["schemas"]["RuntimeResumeRead"];

export function fetchPendingRuntimeResume(
  projectId: string,
  turnId: string,
): Promise<RuntimeResumeRead> {
  return apiGet<RuntimeResumeRead>(
    directorPath(projectId, "runtimeTurnResume", { turn_id: turnId }),
  );
}
