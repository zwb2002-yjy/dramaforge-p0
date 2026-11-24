import { apiGet, apiGetList, apiSend, fetchCsrf } from "../../lib/api";

import type { components } from "../../shared/api/generated";

export function fetchEpisodeDeliveries(projectId: string, signal?: AbortSignal) {
  return apiGet<components["schemas"]["EpisodeDeliveryRead"]>(
    `/api/v1/projects/${projectId}/deliveries/episodes`,
    undefined,
    signal,
  );
}

export type EditSessionSummaryRead = components["schemas"]["EditSessionSummaryRead"];
export type EditSessionRead = components["schemas"]["EditSessionRead"];
export type EditTimelinePayload = components["schemas"]["EditTimelinePayload"];
export type TimelineWrite = Pick<EditTimelinePayload, "clips" | "metadata"> &
  Partial<Pick<EditTimelinePayload, "schema_version">>;
export type EditExportRead = components["schemas"]["EditExportRead"];
export type EditingDirectorSuggestionRequest =
  components["schemas"]["EditingDirectorSuggestionRequest"];
export type EditingDirectorSuggestionCandidate =
  components["schemas"]["EditingDirectorSuggestionCandidate"];
export type EditingDirectorSuggestionRead = components["schemas"]["EditingDirectorSuggestionRead"];
export type EditingRepairRoutingRead = components["schemas"]["EditingRepairRoutingRead"];
export type EditingRepairRoutingRequest = components["schemas"]["EditingRepairRoutingRequest"];
export type FinalFilmPrepareRead = components["schemas"]["FinalFilmPrepareRead"];
export type FinalFilmRead = components["schemas"]["FinalFilmRead"];
export type FinalFilmJobRead = components["schemas"]["FinalFilmJobRead"];
export type TimelinePreviewRead = components["schemas"]["TimelinePreviewRead"];
export type EditAssetSourceRead = components["schemas"]["EditAssetSourceRead"];
export type EditAssetSourcePage = components["schemas"]["EditAssetSourcePage"];

export function fetchEditAssetSources(
  projectId: string,
  cursor: string | null,
  signal?: AbortSignal,
) {
  const params = new URLSearchParams({ limit: "30" });
  if (cursor) params.set("cursor", cursor);
  return apiGet<EditAssetSourcePage>(
    `/api/v1/projects/${projectId}/editing/asset-sources?${params}`,
    undefined,
    signal,
  );
}

/** Read-only draft compilation; no Save, tail preparation, Provider or Final Film. */
export async function previewEditTimeline(
  projectId: string,
  sessionId: string,
  timeline: TimelineWrite,
  expectedSessionVersion: number,
): Promise<TimelinePreviewRead> {
  const csrf = await fetchCsrf();
  return apiSend<TimelinePreviewRead>(
    "POST",
    editSessionPath(projectId, `/${encodeURIComponent(sessionId)}/preview-plan`),
    {
      timeline: {
        schema_version: timeline.schema_version,
        clips: timeline.clips ?? [],
        metadata: timeline.metadata ?? {},
      },
      expected_session_version: expectedSessionVersion,
    },
    csrf,
  );
}

const editSessionPath = (projectId: string, suffix = "") =>
  `/api/v1/projects/${projectId}/edit-sessions${suffix}`;

export async function fetchEditSessions(projectId: string): Promise<EditSessionSummaryRead[]> {
  const rows = await apiGetList<EditSessionSummaryRead>(editSessionPath(projectId));
  if (!Array.isArray(rows)) throw new Error("剪辑会话列表响应无效");
  return rows;
}

export async function fetchEditFinalFilms(
  projectId: string,
  sessionId: string,
  signal?: AbortSignal,
): Promise<FinalFilmJobRead[]> {
  const rows = await apiGetList<FinalFilmJobRead>(
    editSessionPath(projectId, `/${encodeURIComponent(sessionId)}/final-films`),
    undefined,
    signal,
  );
  if (!Array.isArray(rows)) throw new Error("成片历史响应无效");
  return rows;
}

export async function createEditSession(
  projectId: string,
  name?: string,
  episodeId?: string,
): Promise<EditSessionRead> {
  const csrf = await fetchCsrf();
  return apiSend<EditSessionRead>(
    "POST",
    editSessionPath(projectId),
    { name, episode_id: episodeId },
    csrf,
  );
}

export function fetchEditSession(projectId: string, sessionId: string): Promise<EditSessionRead> {
  return apiGet<EditSessionRead>(editSessionPath(projectId, `/${encodeURIComponent(sessionId)}`));
}

export async function saveEditTimeline(
  projectId: string,
  sessionId: string,
  timeline: TimelineWrite,
  expectedSessionVersion: number,
): Promise<EditSessionRead> {
  const csrf = await fetchCsrf();
  const { clips = [], metadata = {} } = timeline;
  return apiSend<EditSessionRead>(
    "PATCH",
    editSessionPath(projectId, `/${encodeURIComponent(sessionId)}/timeline`),
    {
      timeline: { schema_version: timeline.schema_version, clips, metadata },
      expected_session_version: expectedSessionVersion,
    },
    csrf,
  );
}

export function exportEditSession(projectId: string, sessionId: string): Promise<EditExportRead> {
  return apiGet<EditExportRead>(
    editSessionPath(projectId, `/${encodeURIComponent(sessionId)}/export`),
  );
}

/**
 * Ask the P9-04C bridge for one proposal-only suggestion against the exact
 * persisted EditSession. The route owns project/session identity; the body is
 * deliberately rebuilt from the two allow-listed request fields.
 */
export async function requestEditingDirectorSuggestion(
  projectId: string,
  sessionId: string,
  input: Pick<
    EditingDirectorSuggestionRequest,
    "expected_session_version" | "user_instruction" | "request_key"
  >,
): Promise<EditingDirectorSuggestionRead> {
  const userInstruction = input.user_instruction.trim();
  if (!userInstruction) {
    throw new Error("user_instruction must not be blank");
  }
  const csrf = await fetchCsrf();
  return apiSend<EditingDirectorSuggestionRead>(
    "POST",
    editSessionPath(projectId, `/${encodeURIComponent(sessionId)}/director-suggestion`),
    {
      expected_session_version: input.expected_session_version,
      user_instruction: userInstruction,
      request_key: input.request_key,
    },
    csrf,
  );
}

/**
 * Ask the server-side Director whether the current editing issue must go to
 * production Repair.  A can_fix_in_timeline=True response means the caller
 * should keep using the normal editing suggestion path; False returns the
 * exact persisted Repair Proposal identity without executing any repair.
 */
export async function routeEditingDirectorRepair(
  projectId: string,
  sessionId: string,
  input: Pick<EditingRepairRoutingRequest, "expected_session_version" | "user_instruction">,
): Promise<EditingRepairRoutingRead> {
  const csrf = await fetchCsrf();
  return apiSend<EditingRepairRoutingRead>(
    "POST",
    editSessionPath(projectId, `/${encodeURIComponent(sessionId)}/director-repair-routing`),
    {
      expected_session_version: input.expected_session_version,
      user_instruction: input.user_instruction,
    },
    csrf,
  );
}

export type PreparationPreview = components["schemas"]["FinalFilmPreparePreviewRead"];
export type VoiceCommandSelection = components["schemas"]["VoiceCommandSelection"];

export async function previewFinalFilm(
  projectId: string,
  sessionId: string,
  version: number,
  voice?: VoiceCommandSelection,
) {
  return apiSend<PreparationPreview>(
    "POST",
    `/api/v1/projects/${encodeURIComponent(projectId)}/final-film/prepare-preview`,
    {
      edit_session_id: sessionId,
      expected_timeline_version: version,
      ...(voice ? { voice_selection: voice } : {}),
    },
    await fetchCsrf(),
  );
}

export async function approveFinalFilm(
  projectId: string,
  preview: PreparationPreview,
  keys: string[],
  voice?: VoiceCommandSelection,
) {
  return apiSend<string[]>(
    "POST",
    `/api/v1/projects/${encodeURIComponent(projectId)}/final-film/prepare-authorizations`,
    {
      edit_session_id: preview.edit_session_id,
      expected_timeline_version: preview.timeline_version,
      preparation_fingerprint: preview.preparation_fingerprint,
      operation_keys: keys,
      ...(voice ? { voice_selection: voice } : {}),
    },
    await fetchCsrf(),
  );
}

/** Prepare the Formal shot tail required by an EditSession Timeline version. */
export async function prepareFinalFilm(
  projectId: string,
  sessionId: string,
  expectedTimelineVersion: number,
  preparationFingerprint: string,
  authorizationIds: string[],
  voice?: VoiceCommandSelection,
): Promise<FinalFilmPrepareRead> {
  const csrf = await fetchCsrf();
  return apiSend<FinalFilmPrepareRead>(
    "POST",
    `/api/v1/projects/${encodeURIComponent(projectId)}/final-film/prepare`,
    {
      edit_session_id: sessionId,
      expected_timeline_version: expectedTimelineVersion,
      preparation_fingerprint: preparationFingerprint,
      command_authorization_ids: authorizationIds,
      ...(voice ? { voice_selection: voice } : {}),
    },
    csrf,
  );
}

export type DeliveryPlanRef = components["schemas"]["DeliveryPlanRef"];

export async function renderFinalFilm(
  projectId: string,
  sessionId: string,
  expectedTimelineVersion: number,
  idempotencyKey: string,
  deliveryPlan?: DeliveryPlanRef,
): Promise<FinalFilmJobRead> {
  const csrf = await fetchCsrf();
  return apiSend<FinalFilmJobRead>(
    "POST",
    `/api/v1/projects/${encodeURIComponent(projectId)}/final-film/render`,
    {
      edit_session_id: sessionId,
      expected_timeline_version: expectedTimelineVersion,
      name: "V1 Final Film",
      ...(deliveryPlan && { delivery_plan: deliveryPlan }),
    },
    csrf,
    { "Idempotency-Key": idempotencyKey },
  );
}

export function fetchFinalFilmStatus(
  projectId: string,
  nodeRunId: string,
  signal?: AbortSignal,
): Promise<FinalFilmJobRead> {
  return apiGet<FinalFilmJobRead>(
    `/api/v1/projects/${encodeURIComponent(projectId)}/final-film/runs/${encodeURIComponent(nodeRunId)}`,
    undefined,
    signal,
  );
}

/** Persist an explicit rejection without changing the timeline or production. */
export async function rejectEditingDirectorSuggestion(
  projectId: string,
  sessionId: string,
  proposalId: string,
  expectedSessionVersion: number,
): Promise<void> {
  const csrf = await fetchCsrf();
  const result = await apiSend<{ proposal_id: string; status: string }>(
    "POST",
    editSessionPath(
      projectId,
      `/${encodeURIComponent(sessionId)}/director-suggestions/${encodeURIComponent(proposalId)}/reject`,
    ),
    { expected_session_version: expectedSessionVersion },
    csrf,
  );
  if (result.proposal_id !== proposalId || result.status !== "rejected") {
    throw new Error("剪辑建议拒绝回执无效，预览已保留。");
  }
}

/** Read only ready audio Artifacts; Asset cards are not renderer input identities. */
export async function fetchEditingAudioArtifacts(
  projectId: string,
  cursor: string | null = null,
  signal?: AbortSignal,
): Promise<components["schemas"]["ProductionArtifactPage"]> {
  const query = new URLSearchParams({ limit: "25", usable_audio: "true" });
  if (cursor) query.set("cursor", cursor);
  const page = await apiGet<components["schemas"]["ProductionArtifactPage"]>(
    `/api/v1/projects/${encodeURIComponent(projectId)}/production-history/artifacts?${query}`,
    undefined,
    signal,
  );
  if (
    !page ||
    !Array.isArray(page.items) ||
    (page.next_cursor !== null &&
      (typeof page.next_cursor !== "string" || !page.next_cursor || page.next_cursor === cursor)) ||
    page.items.some(
      (item) =>
        !item ||
        typeof item.id !== "string" ||
        !item.id ||
        typeof item.mime_type !== "string" ||
        !item.mime_type.startsWith("audio/") ||
        item.storage_state !== "available" ||
        !item.object_key ||
        item.byte_size <= 0,
    )
  )
    throw new Error("音频列表回执不完整，请刷新并确认前后端版本一致；不要重复生成。");
  return page;
}

export type OpenCutManifestRead = components["schemas"]["OpenCutManifest"];

export function fetchOpenCutManifest(projectId: string): Promise<OpenCutManifestRead> {
  return apiGet(`/api/v1/projects/${projectId}/opencut-manifest`);
}
