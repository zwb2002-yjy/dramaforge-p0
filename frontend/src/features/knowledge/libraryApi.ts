import { apiGet, apiSend, apiUpload, fetchCsrf, workspaceScopedUrl } from "../../lib/api";
import type { components } from "../../shared/api/generated";
import { getSelectedWorkspaceId } from "../../lib/navigationPreferences";
import { locatorText } from "../project-files/locatorText";
import { uploadSource } from "../project-files/api";

export type LibraryItem = components["schemas"]["LibraryItem"];
export type SearchHit = components["schemas"]["SearchHit"];
export type LibraryScope = LibraryItem["scope"];
export type LibraryPermission = LibraryItem["permission"];

function query(projectId?: string, options: Record<string, string | number | undefined> = {}) {
  const result = new URLSearchParams();
  if (projectId) result.set("project_id", projectId);
  for (const [name, value] of Object.entries(options)) {
    if (value !== undefined && value !== "") result.set(name, String(value));
  }
  return result.toString();
}

export function listLibraryItems(
  scope: LibraryScope,
  projectId: string | undefined,
  category: string,
  offset: number,
  signal?: AbortSignal,
) {
  return apiGet<components["schemas"]["LibraryItemPage"]>(
    `/api/v1/library/items?${query(projectId, { scope, category, offset, limit: 30 })}`,
    undefined,
    signal,
  );
}

export function searchLibrary(
  text: string,
  scope: LibraryScope,
  projectId: string | undefined,
  category: string,
  signal?: AbortSignal,
) {
  return apiGet<SearchHit[]>(
    `/api/v1/library/search?${query(projectId, { q: text, scope, category, limit: 30 })}`,
    undefined,
    signal,
  );
}

export function libraryChunks(
  item: Pick<LibraryItem, "source_id" | "revision_id">,
  projectId: string | undefined,
  offset: number,
  signal?: AbortSignal,
  limit = 30,
) {
  return apiGet<components["schemas"]["LibraryChunkPage"]>(
    `/api/v1/library/items/${item.source_id}/revisions/${item.revision_id}/chunks?${query(projectId, { limit, offset })}`,
    undefined,
    signal,
  );
}

export function readLibraryChunk(
  chunkId: string,
  projectId: string | undefined,
  hash: string,
  signal?: AbortSignal,
) {
  return apiGet<SearchHit>(
    `/api/v1/library/chunks/${chunkId}?${query(projectId, { expected_hash: hash })}`,
    undefined,
    signal,
  );
}

export function originalUrl(item: LibraryItem, projectId?: string, preview = false) {
  if (item.kind === "project_file" && projectId)
    return workspaceScopedUrl(
      `/api/v1/projects/${projectId}/file-revisions/${item.revision_id}/original${preview ? "?preview=true" : ""}`,
    );
  if (item.kind === "public_asset" && item.preview_item_id)
    return workspaceScopedUrl(
      `/api/v1/public-assets/${item.source_id}/items/${item.preview_item_id}/content`,
    );
  if (item.has_original) return workspaceScopedUrl(`/api/v1/library/originals/${item.revision_id}`);
  return null;
}

export function requestKey() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) =>
    b.toString(16).padStart(2, "0"),
  ).join("");
}

export async function uploadLibraryFile(
  file: File,
  key: string,
  scope: LibraryScope,
  projectId: string | undefined,
  permission: LibraryPermission,
  workspaceId: string,
) {
  if (scope === "project") {
    if (!projectId) throw new Error("请先选择项目。");
    const uploaded = await uploadSource(projectId, {
      filename: file.name,
      data: file,
      requestKey: key,
      allowAi: permission === "ai_reference",
      workspaceId,
    });
    return uploaded.id;
  }
  const csrf = await fetchCsrf();
  const result = await apiUpload<LibraryItem>(
    `/api/v1/library/originals?${query(undefined, { filename: file.name, request_key: key, permission })}`,
    file,
    csrf,
    file.type || "application/octet-stream",
    workspaceId,
  );
  return result.source_id;
}

export async function setLibraryPermission(
  item: LibraryItem,
  permission: LibraryPermission,
  projectId?: string,
) {
  const workspace = getSelectedWorkspaceId();
  return apiSend<components["schemas"]["LibraryPermissionRead"]>(
    "PUT",
    `/api/v1/library/items/${item.kind}/${item.source_id}/permission?${query(projectId)}`,
    { permission, expected_permission_revision: item.permission_revision },
    await fetchCsrf(),
    undefined,
    workspace,
  );
}

export function readCloudAccess(projectId: string, signal?: AbortSignal) {
  return apiGet<components["schemas"]["ProjectCloudAccess"]>(
    `/api/v1/projects/${projectId}/library/cloud-access`,
    undefined,
    signal,
  );
}

export async function changeCloudAccess(
  projectId: string,
  current: components["schemas"]["ProjectCloudAccess"],
) {
  const workspace = getSelectedWorkspaceId();
  return apiSend<components["schemas"]["ProjectCloudAccess"]>(
    "PUT",
    `/api/v1/projects/${projectId}/library/cloud-access`,
    {
      allow_external_cloud: !current.allow_external_cloud,
      expected_permission_revision: current.permission_revision,
    },
    await fetchCsrf(),
    undefined,
    workspace,
  );
}

export function locatorLabel(hit: Pick<SearchHit, "locator">) {
  const locator = hit.locator ?? {};
  if (typeof locator.label === "string") return locator.label;
  if (typeof locator.page === "number") return `第 ${locator.page} 页`;
  if (typeof locator.page_number === "number") return `第 ${locator.page_number} 页`;
  if (typeof locator.section === "string") return locator.section;
  if (typeof locator.sheet === "string")
    return [locator.sheet, locator.range].filter(Boolean).join(" ");
  if (typeof locator.ordinal === "number") return `第 ${locator.ordinal + 1} 段`;
  return typeof locator.kind === "string" ? locatorText(locator, 2) : "原文片段";
}
