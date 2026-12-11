import { projectWorkspaceHref, readProjectSearch } from "./workspaceRoutes";

const SELECTED_WORKSPACE_STORAGE_KEY = "dramaforge.selected-workspace-id";
const LAST_PROJECT_STORAGE_KEY = "dramaforge.last-project-id";
export const SELECTED_WORKSPACE_CHANGED_EVENT = "dramaforge:selected-workspace-changed";

function readStorage(storage: Storage, key: string): string | null {
  try {
    return storage.getItem(key);
  } catch {
    return null;
  }
}

function writeStorage(storage: Storage, key: string, value: string | null): void {
  try {
    if (value) storage.setItem(key, value);
    else storage.removeItem(key);
  } catch {
    // Browsers can deny persistent storage. The other storage tier may still work.
  }
}

function readNavigationPreference(key: string): string | null {
  if (typeof window === "undefined") return null;

  const sessionValue = readStorage(window.sessionStorage, key);
  if (sessionValue) return sessionValue;

  const durableValue = readStorage(window.localStorage, key);
  if (durableValue) writeStorage(window.sessionStorage, key, durableValue);
  return durableValue;
}

function writeNavigationPreference(key: string, value: string | null): void {
  if (typeof window === "undefined") return;
  writeStorage(window.sessionStorage, key, value);
  writeStorage(window.localStorage, key, value);
}

export function subscribeSelectedWorkspaceId(listener: () => void): () => void {
  if (typeof window === "undefined") return () => undefined;
  const onStorage = (event: StorageEvent) => {
    if (event.key === SELECTED_WORKSPACE_STORAGE_KEY || event.key === null) listener();
  };
  const onChanged = () => listener();
  window.addEventListener("storage", onStorage);
  window.addEventListener(SELECTED_WORKSPACE_CHANGED_EVENT, onChanged);
  return () => {
    window.removeEventListener("storage", onStorage);
    window.removeEventListener(SELECTED_WORKSPACE_CHANGED_EVENT, onChanged);
  };
}

export function getSelectedWorkspaceId(): string | null {
  return readNavigationPreference(SELECTED_WORKSPACE_STORAGE_KEY);
}

export function setSelectedWorkspaceId(workspaceId: string | null): void {
  writeNavigationPreference(SELECTED_WORKSPACE_STORAGE_KEY, workspaceId);
  if (typeof window !== "undefined") {
    window.dispatchEvent(new Event(SELECTED_WORKSPACE_CHANGED_EVENT));
  }
}

export function getRememberedProjectId(): string | null {
  return readNavigationPreference(LAST_PROJECT_STORAGE_KEY);
}

export function setRememberedProjectId(projectId: string | null): void {
  writeNavigationPreference(LAST_PROJECT_STORAGE_KEY, projectId);
}

function canonicalProjectLocation(projectId: string, value: string | null): string | null {
  const projectPath = projectWorkspaceHref(projectId);
  if (!value?.startsWith(projectPath + "?")) return null;
  const query = value.slice(projectPath.length + 1);
  if (query.includes("#")) return null;
  const search = readProjectSearch(Object.fromEntries(new URLSearchParams(query)));
  const normalized = projectWorkspaceHref(projectId, search);
  return normalized === projectPath ? null : normalized;
}

export function getRememberedProjectPath(projectId: string): string | null {
  return canonicalProjectLocation(
    projectId,
    readNavigationPreference(`dramaforge.project-path:${projectId}`),
  );
}

export function rememberProjectPath(projectId: string, path: string): void {
  const normalized = canonicalProjectLocation(projectId, path);
  if (normalized) writeNavigationPreference(`dramaforge.project-path:${projectId}`, normalized);
}

export function forgetProject(projectId: string): void {
  if (getRememberedProjectId() === projectId) setRememberedProjectId(null);
  writeNavigationPreference(`dramaforge.project-path:${projectId}`, null);
}
