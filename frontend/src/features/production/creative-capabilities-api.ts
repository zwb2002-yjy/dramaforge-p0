import { apiGet, apiSend, fetchCsrf } from "../../lib/api";
import type { components } from "../../shared/api/generated";

export type CreativeProvenanceRead =
  components["schemas"]["CreativeStateResponse"]["creative_capabilities"];
export type CreativeCapabilityCatalogItem = components["schemas"]["CapabilityCatalogItem"];
export type CreativeCapabilityCatalogRead = components["schemas"]["CapabilityCatalogBody"];

export function fetchCreativeCapabilityCatalog(
  projectId: string,
): Promise<CreativeCapabilityCatalogRead> {
  return apiGet(`/api/v1/projects/${projectId}/creative-capabilities/catalog`);
}

export function fetchCreativeProvenance(
  projectId: string,
  params: { scene_id?: string; shot_id?: string } = {},
): Promise<components["schemas"]["CreativeStateResponse"]> {
  const qs = new URLSearchParams();
  if (params.scene_id) qs.set("scene_id", params.scene_id);
  if (params.shot_id) qs.set("shot_id", params.shot_id);
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return apiGet(`/api/v1/projects/${projectId}/creative-capabilities/provenance${suffix}`);
}

export async function freezeCreativeCapabilities(
  projectId: string,
  input: components["schemas"]["FreezeCreativeBody"],
): Promise<components["schemas"]["CreativeStateResponse"]> {
  const csrf = await fetchCsrf();
  return apiSend("POST", `/api/v1/projects/${projectId}/creative-capabilities/freeze`, input, csrf);
}
