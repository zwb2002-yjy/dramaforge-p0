/** Shared cookie/CSRF transport and artifact delivery URLs. Business clients live in features. */

import type { components } from "../shared/api/generated";

import { getSelectedWorkspaceId } from "./navigationPreferences";

const API_BASE = import.meta.env.VITE_API_BASE_URL ?? "";

function apiUrl(path: string): string {
  // Keep configured backend origins, but never let a caller select another origin.
  const unsafeCharacter = [...path].some(
    (character) =>
      character === "\\" || character.charCodeAt(0) < 32 || character.charCodeAt(0) === 127,
  );
  if (!path.startsWith("/") || path.startsWith("//") || unsafeCharacter) {
    throw new ApiError("API client requires a relative backend path", 400, "INVALID_API_PATH");
  }
  return `${API_BASE}${path}`;
}

function workspaceHeaders(workspaceIdOverride?: string | null): Record<string, string> {
  const workspaceId =
    workspaceIdOverride === undefined ? getSelectedWorkspaceId() : workspaceIdOverride;
  return workspaceId ? { "X-Workspace-Id": workspaceId } : {};
}

export function workspaceScopedUrl(path: string, workspaceId = getSelectedWorkspaceId()): string {
  if (!workspaceId) return apiUrl(path);
  const separator = path.includes("?") ? "&" : "?";
  return apiUrl(`${path}${separator}workspace_id=${encodeURIComponent(workspaceId)}`);
}

export function eventStreamUrl(workspaceId: string, path = "/api/v1/events/stream"): string {
  return workspaceScopedUrl(path, workspaceId);
}

/** Caller owns listeners and closes the subscription when its scope ends. */
export function openEventStream(workspaceId: string, path?: string): EventSource | null {
  if (typeof EventSource === "undefined") return null;
  return new EventSource(eventStreamUrl(workspaceId, path), { withCredentials: true });
}

export class ApiError extends Error {
  status: number;
  code: string;
  /** Problem-details extras (for example expected/actual version on a conflict). */
  details: Record<string, unknown>;

  constructor(
    message: string,
    status: number,
    code: string,
    details: Record<string, unknown> = {},
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

export const SESSION_EXPIRED_EVENT = "dramaforge:session-expired";

async function parseError(response: Response, path?: string): Promise<ApiError> {
  let code = "HTTP_ERROR";
  let detail = response.statusText;
  let details: Record<string, unknown> = {};
  try {
    const body = (await response.json()) as {
      code?: string;
      detail?: string;
      title?: string;
      details?: Record<string, unknown>;
    };
    code = body.code ?? code;
    detail = body.detail ?? body.title ?? detail;
    if (body.details && typeof body.details === "object") details = body.details;
  } catch {
    // ignore
  }
  if (
    response.status === 401 &&
    code === "UNAUTHORIZED" &&
    path &&
    !["/api/v1/auth/login", "/api/v1/auth/register", "/api/v1/auth/logout"].includes(path)
  ) {
    window.dispatchEvent(new CustomEvent(SESSION_EXPIRED_EVENT, { detail: { path } }));
  }
  return new ApiError(detail, response.status, code, details);
}

export async function apiGet<T>(
  path: string,
  workspaceIdOverride?: string | null,
  signal?: AbortSignal,
): Promise<T> {
  const response = await fetch(apiUrl(path), {
    signal,
    credentials: "include",
    headers: { Accept: "application/json", ...workspaceHeaders(workspaceIdOverride) },
  });
  if (!response.ok) throw await parseError(response, path);
  return (await response.json()) as T;
}

export async function apiGetList<T>(
  path: string,
  workspaceIdOverride?: string | null,
  signal?: AbortSignal,
): Promise<T[]> {
  const body = await apiGet<unknown>(path, workspaceIdOverride, signal);
  if (Array.isArray(body)) return body as T[];

  const actual = body === null ? "null" : Array.isArray(body) ? "array" : typeof body;
  throw new ApiError(
    `接口 ${path} 返回了非数组响应（实际类型：${actual}）。`,
    502,
    "INVALID_RESPONSE_SHAPE",
    { expected: "array", actual, path },
  );
}

export async function apiSend<T>(
  method: string,
  path: string,
  body?: unknown,
  csrf?: string | null,
  extraHeaders?: Record<string, string>,
  workspaceIdOverride?: string | null,
): Promise<T> {
  const headers: Record<string, string> = {
    Accept: "application/json",
    "Content-Type": "application/json",
  };
  if (csrf) headers["X-CSRF-Token"] = csrf;
  if (extraHeaders) Object.assign(headers, extraHeaders);
  Object.assign(headers, workspaceHeaders(workspaceIdOverride));
  const response = await fetch(apiUrl(path), {
    method,
    credentials: "include",
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) throw await parseError(response, path);
  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

/** Raw binary body upload; the server owns size limits and never trusts a filename. */
export async function apiUpload<T>(
  path: string,
  body: Blob,
  csrf: string | null,
  contentType = "application/octet-stream",
  workspaceIdOverride?: string | null,
): Promise<T> {
  const headers: Record<string, string> = {
    Accept: "application/json",
    "Content-Type": contentType,
  };
  if (csrf) headers["X-CSRF-Token"] = csrf;
  Object.assign(headers, workspaceHeaders(workspaceIdOverride));
  const response = await fetch(apiUrl(path), {
    method: "POST",
    credentials: "include",
    headers,
    body,
  });
  if (!response.ok) throw await parseError(response, path);
  return (await response.json()) as T;
}

export type HealthResponse = {
  status: string;
  service: string;
  version: string;
  env: string;
  db?: string;
};

export function fetchHealth(): Promise<HealthResponse> {
  return apiGet<HealthResponse>("/health");
}

export type CsrfResponse = components["schemas"]["CsrfRead"];

export async function fetchCsrf(): Promise<string> {
  const r = await apiGet<CsrfResponse>("/api/v1/auth/csrf");
  return r.csrf_token;
}

function artifactContentPath(projectId: string, artifactId: string): string {
  return `/api/v1/projects/${projectId}/artifacts/${artifactId}/content`;
}

export function artifactContentUrl(projectId: string, artifactId: string): string {
  return workspaceScopedUrl(artifactContentPath(projectId, artifactId));
}

export async function fetchArtifactBytes(
  projectId: string,
  artifactId: string,
  workspaceId: string | null,
  signal: AbortSignal,
): Promise<ArrayBuffer> {
  const path = artifactContentPath(projectId, artifactId);
  const response = await fetch(workspaceScopedUrl(path, workspaceId), {
    credentials: "include",
    cache: "no-store",
    signal,
  });
  if (!response.ok) throw await parseError(response, path);
  return response.arrayBuffer();
}

export function publicItemContentUrl(publicationId: string, itemId: string): string {
  return workspaceScopedUrl(`/api/v1/public-assets/${publicationId}/items/${itemId}/content`);
}

function projectPublicItemPath(projectId: string, linkId: string, itemId: string) {
  return `/api/v1/projects/${projectId}/public-asset-links/${linkId}/items/${itemId}`;
}

export function projectPublicContentUrl(projectId: string, linkId: string, itemId: string): string {
  return workspaceScopedUrl(projectPublicItemPath(projectId, linkId, itemId) + "/content");
}

export async function publicItemHash(
  projectId: string,
  linkId: string,
  itemId: string,
  signal: AbortSignal,
) {
  const response = await fetch(
    workspaceScopedUrl(projectPublicItemPath(projectId, linkId, itemId) + "/content"),
    { method: "HEAD", credentials: "include", signal, cache: "no-store" },
  );
  const hash = /^"([a-f0-9]{64})"$/.exec(response.headers.get("ETag") ?? "")?.[1];
  if (!response.ok || !hash) throw new Error("当前项目无法读取此版本的画面");
  return hash;
}

export function publicVisionPreviewUrl(
  projectId: string,
  part: components["schemas"]["PublicVisionInput"],
) {
  const params = new URLSearchParams({ expected_content_hash: part.expected_content_hash });
  if (part.transform?.frame_time_ms != null)
    params.set("frame_time_ms", String(part.transform.frame_time_ms));
  if (part.transform?.max_edge) params.set("max_edge", String(part.transform.max_edge));
  part.transform?.crop?.forEach((value) => params.append("crop", String(value)));
  return workspaceScopedUrl(
    `${projectPublicItemPath(projectId, part.public_asset_link_id, part.publication_item_id)}/vision-preview?${params}`,
  );
}

export function fileVisionPreviewUrl(
  projectId: string,
  revisionId: string,
  fragmentId: string,
  hash: string,
  transform?: { max_edge?: number; frame_time_ms?: number | null; crop?: number[] | null },
): string {
  const query = new URLSearchParams({ expected_content_hash: hash });
  if (transform?.max_edge) query.set("max_edge", String(transform.max_edge));
  if (transform?.frame_time_ms != null) query.set("frame_time_ms", String(transform.frame_time_ms));
  transform?.crop?.forEach((n) => query.append("crop", String(n)));
  return workspaceScopedUrl(
    `/api/v1/projects/${projectId}/file-revisions/${revisionId}/fragments/${fragmentId}/vision-preview?${query}`,
  );
}

export function artifactVisionPreviewUrl(
  projectId: string,
  artifactId: string,
  hash: string,
  time: number | null,
  maxEdge?: number,
  crop?: number[] | null,
): string {
  const query = new URLSearchParams({ expected_content_hash: hash });
  if (maxEdge !== undefined) query.set("max_edge", String(maxEdge));
  crop?.forEach((coord) => query.append("crop", String(coord)));
  if (time !== null) query.set("frame_time_ms", String(time));
  return workspaceScopedUrl(
    `/api/v1/projects/${projectId}/artifacts/${artifactId}/vision-preview?${query}`,
  );
}

export function artifactVideoFrameUrl(
  projectId: string,
  artifactId: string,
  role: "start" | "end",
): string {
  return workspaceScopedUrl(
    `/api/v1/projects/${projectId}/artifacts/${artifactId}/video-frames/${role}`,
  );
}
