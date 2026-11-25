import { apiGet, apiGetList, apiSend, fetchCsrf } from "../../lib/api";

import type { components, paths } from "../../shared/api/generated";
import type { ProductionGoal, ProductionPlanRef } from "../director/api";

export type AssetRead = components["schemas"]["AssetRead"];
export type AssetAdoptionReceiptRead = components["schemas"]["AssetAdoptionReceiptRead"];
export type AssetAdoptionEligibility = components["schemas"]["AssetAdoptionEligibilityRead"];
export type AssetPublicDisplay = Required<components["schemas"]["PublicDisplayBody"]>;
type DefinedFields<Schema, Key extends keyof Schema> = {
  [Field in Key]-?: NonNullable<Schema[Field]>;
};
type AssetPublicRegistration = DefinedFields<
  components["schemas"]["AssetFromArtifactBody"],
  "eligibility_fingerprint"
> & {
  public_display: AssetPublicDisplay;
};
type AssetAdoptionQuery = NonNullable<
  paths["/api/v1/projects/{project_id}/assets/adoption-eligibility"]["get"]["parameters"]["query"]
>;
export type AssetAdoptionTarget =
  | DefinedFields<AssetAdoptionQuery, "artifact_id">
  | DefinedFields<AssetAdoptionQuery, "asset_version_id">;
export type AssetTagRead = components["schemas"]["AssetTagRead"];
export type AssetVersionRead = components["schemas"]["AssetVersionRead"];
export type AssetCardRead = components["schemas"]["AssetCardRead"];

export function fetchAssetTags(projectId: string): Promise<AssetTagRead[]> {
  return apiGetList<AssetTagRead>(`/api/v1/projects/${projectId}/asset-tags`);
}

export async function setAssetTags(
  projectId: string,
  assetId: string,
  tags: string[],
): Promise<AssetTagRead[]> {
  const csrf = await fetchCsrf();
  return apiSend<AssetTagRead[]>(
    "PUT",
    `/api/v1/projects/${projectId}/assets/${assetId}/tags`,
    { tags },
    csrf,
  );
}

export async function recycleAsset(projectId: string, assetId: string): Promise<AssetRead> {
  const csrf = await fetchCsrf();
  return apiSend<AssetRead>(
    "POST",
    `/api/v1/projects/${projectId}/assets/${assetId}/recycle`,
    {},
    csrf,
  );
}

export async function restoreAsset(projectId: string, assetId: string): Promise<AssetRead> {
  const csrf = await fetchCsrf();
  return apiSend<AssetRead>(
    "POST",
    `/api/v1/projects/${projectId}/assets/${assetId}/restore`,
    {},
    csrf,
  );
}

export function assetDecisionKey() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) =>
    b.toString(16).padStart(2, "0"),
  ).join("");
}

export function fetchAssetAdoptionEligibility(
  projectId: string,
  target: AssetAdoptionTarget,
  signal?: AbortSignal,
): Promise<AssetAdoptionEligibility> {
  const params = new URLSearchParams(target);
  return apiGet(
    `/api/v1/projects/${projectId}/assets/adoption-eligibility?${params}`,
    undefined,
    signal,
  );
}

export type AssetPlanInput =
  | components["schemas"]["AssetImagePlanInput"]
  | components["schemas"]["AssetVideoPlanInput"]
  | components["schemas"]["AssetVoicePlanInput"];
export type AssetPlan =
  | components["schemas"]["AssetExecutionPlanRead"]
  | components["schemas"]["AssetVideoPlanRead"]
  | components["schemas"]["AssetVoicePlanRead"];
export function previewAssetProduction(
  projectId: string,
  assetId: string,
  input: AssetPlanInput,
): Promise<AssetPlan> {
  return apiSend("POST", `/api/v1/projects/${projectId}/assets/${assetId}/execution-plan`, input);
}
export function listAssetProductionGoals(projectId: string, assetId: string, signal?: AbortSignal) {
  return apiGetList<ProductionGoal>(
    `/api/v1/projects/${projectId}/director/asset-production-goals/${assetId}`,
    undefined,
    signal,
  );
}
export async function submitAssetProduction(
  projectId: string,
  assetId: string,
  input: AssetPlanInput,
  plan: AssetPlan,
  deliveryPlan?: ProductionPlanRef,
): Promise<components["schemas"]["ExecutionReceipt"]> {
  return apiSend(
    "POST",
    `/api/v1/projects/${projectId}/assets/${assetId}/executions`,
    {
      stage: input.stage,
      ...(deliveryPlan && { delivery_plan: deliveryPlan }),
      request: {
        ...input.request,
        plan_fingerprint: plan.plan_fingerprint,
        ...(input.stage === "asset_voice"
          ? { max_provider_operations: plan.max_provider_operations }
          : {}),
      },
    },
    await fetchCsrf(),
  );
}
export function listAssetProduction(
  projectId: string,
  assetId: string,
  signal?: AbortSignal,
): Promise<components["schemas"]["AssetExecutionRead"][]> {
  return apiGetList(
    `/api/v1/projects/${projectId}/assets/${assetId}/executions`,
    undefined,
    signal,
  );
}
export async function createAssetDraft(
  projectId: string,
  key: string,
  name: string,
  kind: string,
): Promise<AssetRead> {
  return apiSend(
    "POST",
    `/api/v1/projects/${projectId}/assets`,
    { name, kind, request_key: key, status: "draft" },
    await fetchCsrf(),
  );
}

export async function createProjectVariant(
  projectId: string,
  input: {
    request_key: string;
    base_public_asset_link_id: string;
    kind: string;
    name: string;
    description: string;
  },
): Promise<AssetRead> {
  return apiSend(
    "POST",
    `/api/v1/projects/${projectId}/assets`,
    { ...input, status: "draft" },
    await fetchCsrf(),
  );
}

export async function createAssetCandidate(
  projectId: string,
  assetId: string,
  input: {
    request_key: string;
    expected_asset_version: number;
    name: string;
  },
): Promise<components["schemas"]["CandidateReceiptRead"]> {
  return apiSend(
    "POST",
    `/api/v1/projects/${projectId}/assets/${assetId}/versions`,
    input,
    await fetchCsrf(),
  );
}

export async function promoteAssetVersion(
  projectId: string,
  assetId: string,
  versionId: string,
  input: {
    request_key: string;
    expected_asset_version: number;
  } & Partial<AssetPublicRegistration>,
): Promise<AssetAdoptionReceiptRead> {
  return apiSend(
    "POST",
    `/api/v1/projects/${projectId}/assets/${assetId}/versions/${versionId}/promote`,
    input,
    await fetchCsrf(),
  );
}

export async function rejectAssetVersion(
  projectId: string,
  assetId: string,
  versionId: string,
): Promise<AssetVersionRead> {
  const csrf = await fetchCsrf();
  return apiSend<AssetVersionRead>(
    "POST",
    `/api/v1/projects/${projectId}/assets/${assetId}/versions/${versionId}/reject`,
    {},
    csrf,
  );
}

export function fetchAssetCard(projectId: string, assetId: string): Promise<AssetCardRead> {
  return apiGet<AssetCardRead>(`/api/v1/projects/${projectId}/assets/${assetId}/card`);
}

/** Reference roles the backend accepts for each asset kind (canonical vocabulary). */
export const ASSET_KIND_ROLES: Record<string, string[]> = {
  character: [
    "front_face",
    "three_quarter",
    "profile",
    "half_body",
    "full_body",
    "expression",
    "outfit",
  ],
  scene: ["layout_reference", "lighting_reference", "style_reference", "scene_reference"],
};

const ROLE_LABELS: Record<string, string> = {
  front_face: "正面",
  three_quarter: "四分之三侧面",
  profile: "侧面",
  half_body: "半身",
  full_body: "全身",
  expression: "表情",
  outfit: "服装",
  layout_reference: "空间布局",
  lighting_reference: "光线",
  style_reference: "风格",
  scene_reference: "场景参考",
  primary: "主参考",
};

/** Chinese label for one canonical reference role. */
export function roleLabel(role: string): string {
  return ROLE_LABELS[role] ?? role;
}

export function rolesForAssetKind(kind: string): string[] {
  return ASSET_KIND_ROLES[kind] ?? ["primary"];
}

/**
 * Asset kinds one Artifact type may become.
 *
 * Mirrors the server's ARTIFACT_KIND_MATCH guard: a video Artifact may only
 * become a video asset, and 角色 / 场景 cards are image-only. Offering a kind the
 * server will refuse turns an explicit user action into a late error.
 */
const ASSET_KINDS_BY_ARTIFACT_TYPE: Record<string, string[]> = {
  image: ["character", "scene", "prop", "image"],
  video: ["video"],
  audio: ["audio"],
  subtitle: ["subtitle"],
};

export function assetKindsForArtifactType(artifactType: string | null | undefined): string[] {
  if (!artifactType) return Object.keys(ASSET_KIND_ROLES);
  return ASSET_KINDS_BY_ARTIFACT_TYPE[artifactType] ?? Object.keys(ASSET_KIND_ROLES);
}

type ExistingAssetAdoption = {
  target_asset_id: string;
  expected_asset_version: number;
};

/**
 * Explicitly adopt a generated Artifact into a new card or a new version.
 *
 * The request key makes a retried submission (lost response, double click)
 * return the original card instead of creating a second one; a genuinely new
 * operation must use a new key.
 */
export async function createAssetFromArtifact(
  projectId: string,
  input: {
    kind: string;
    name: string;
    artifact_id: string;
    description?: string;
    metadata?: Record<string, unknown>;
    reference_role: string;
  } & (ExistingAssetAdoption | { target_asset_id?: never; expected_asset_version?: never }),
  requestKey: string,
  registration?: AssetPublicRegistration,
): Promise<AssetAdoptionReceiptRead> {
  const csrf = await fetchCsrf();
  return apiSend<AssetAdoptionReceiptRead>(
    "POST",
    `/api/v1/projects/${projectId}/assets/from-artifact`,
    {
      kind: input.kind,
      name: input.name,
      artifact_id: input.artifact_id,
      description: input.description ?? "",
      metadata: input.metadata ?? {},
      reference_role: input.reference_role,
      ...(input.target_asset_id && {
        target_asset_id: input.target_asset_id,
        expected_asset_version: input.expected_asset_version,
      }),
      ...registration,
    },
    csrf,
    { "Idempotency-Key": requestKey },
  );
}

export function fetchAssetVersions(
  projectId: string,
  assetId: string,
): Promise<AssetVersionRead[]> {
  return apiGetList<AssetVersionRead>(`/api/v1/projects/${projectId}/assets/${assetId}/versions`);
}

export type ShotBindingRead = components["schemas"]["app__api__v1__references__BindingRead"];
export type ShotExecutionReference = components["schemas"]["ShotReferenceIntent"];
export type ResolvedShotReference = components["schemas"]["ResolvedReferenceRead"];

export function fetchShotReferences(projectId: string, shotId: string): Promise<ShotBindingRead[]> {
  return apiGetList<ShotBindingRead>(`/api/v1/projects/${projectId}/shots/${shotId}/references`);
}

export async function createShotReference(
  projectId: string,
  shotId: string,
  input: {
    purpose: string;
    asset_id?: string | null;
    asset_version_id?: string | null;
    artifact_id?: string | null;
    resolution_mode?: string;
    label?: string;
    stage?: "image" | "video" | "both";
    sort_order?: number;
  },
): Promise<ShotBindingRead> {
  const csrf = await fetchCsrf();
  return apiSend<ShotBindingRead>(
    "POST",
    `/api/v1/projects/${projectId}/shots/${shotId}/references`,
    {
      purpose: input.purpose,
      asset_id: input.asset_id ?? null,
      asset_version_id: input.asset_version_id ?? null,
      artifact_id: input.artifact_id ?? null,
      resolution_mode: input.resolution_mode ?? "current_formal",
      label: input.label ?? "",
      stage: input.stage ?? "both",
      ...(input.sort_order === undefined ? {} : { sort_order: input.sort_order }),
    },
    csrf,
  );
}

/**
 * Change one binding in product language: swap the asset, follow the current
 * formal version, pin to a concrete version, or change its purpose. The
 * expected_version keeps a stale page from overwriting a newer binding.
 */
export async function updateShotReference(
  projectId: string,
  bindingId: string,
  input: {
    expected_version: number;
    stage?: "image" | "video" | "both";
    sort_order?: number;
    asset_id?: string | null;
    asset_version_id?: string | null;
    resolution_mode?: "current_formal" | "pinned_version" | "direct_artifact";
    purpose?: string;
    label?: string;
  },
): Promise<ShotBindingRead> {
  const csrf = await fetchCsrf();
  return apiSend<ShotBindingRead>(
    "PATCH",
    `/api/v1/projects/${projectId}/references/${bindingId}`,
    input,
    csrf,
  );
}

export async function deleteShotReference(projectId: string, bindingId: string): Promise<void> {
  const csrf = await fetchCsrf();
  await apiSend<void>(
    "DELETE",
    `/api/v1/projects/${projectId}/references/${bindingId}`,
    undefined,
    csrf,
  );
}

export type ResolvedReferenceRead = ResolvedShotReference;

export async function resolveShotReferences(
  projectId: string,
  shotId: string,
): Promise<ResolvedReferenceRead[]> {
  const csrf = await fetchCsrf();
  return apiSend<ResolvedReferenceRead[]>(
    "POST",
    `/api/v1/projects/${projectId}/shots/${shotId}/references/resolve`,
    {},
    csrf,
  );
}

export function fetchProjectAssets(projectId: string): Promise<AssetRead[]> {
  return apiGetList<AssetRead>(`/api/v1/projects/${projectId}/assets`);
}
