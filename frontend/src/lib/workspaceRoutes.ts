const settingsSections = ["account", "workspace", "models", "operations"] as const;
const projectTools = ["script", "materials", "assets", "review", "editing", "production"] as const;
const projectFocus = [
  "director",
  "prompts",
  "generate",
  "candidates",
  "structure",
  "storyboard",
] as const;
const reviewOrigins = ["overview", "production", "scenes", "scene", "review"] as const;

export type SettingsSection = (typeof settingsSections)[number];
export type ProjectTool = (typeof projectTools)[number];
export type SettingsSearch = {
  settings?: SettingsSection;
  settingsProject?: true;
  settingsFocus?: "voice";
};
export type ProjectSearch = SettingsSearch & {
  tool?: ProjectTool;
  focus?: (typeof projectFocus)[number];
  sceneId?: string;
  shotId?: string;
  episodeId?: string;
  sessionId?: string;
  clipId?: string;
  artifactId?: string;
  kind?: string;
  from?: (typeof reviewOrigins)[number];
  stage?: string;
  reviewKind?: string;
  repairRequestId?: string;
  repairStepId?: string;
  frameTimeMs?: string;
};

function oneOf<const Values extends readonly string[]>(
  values: Values,
  value: unknown,
): Values[number] | undefined {
  return typeof value === "string" && values.includes(value) ? value : undefined;
}

export function readSettingsSearch(raw: Record<string, unknown>): SettingsSearch {
  const settings = oneOf(settingsSections, raw.settings);
  if (!settings) return {};
  if (settings === "models" && raw.settingsProject === true) {
    return {
      settings,
      settingsProject: true,
      ...(raw.settingsFocus === "voice" ? { settingsFocus: "voice" } : {}),
    };
  }
  return { settings };
}

export function readProjectSearch(raw: Record<string, unknown>): ProjectSearch {
  const search: ProjectSearch = {};
  const tool = oneOf(projectTools, raw.tool);
  const focus = oneOf(projectFocus, raw.focus);
  const from = oneOf(reviewOrigins, raw.from);
  if (tool) search.tool = tool;
  if (focus) search.focus = focus;
  if (from) search.from = from;
  for (const key of [
    "sceneId",
    "shotId",
    "episodeId",
    "sessionId",
    "clipId",
    "artifactId",
    "kind",
    "stage",
    "reviewKind",
    "repairRequestId",
    "repairStepId",
    "frameTimeMs",
  ] as const) {
    // An invalid explicit review target must not silently select a Formal artifact.
    if (raw[key] !== undefined) search[key] = typeof raw[key] === "string" ? raw[key] : "";
  }
  return search;
}

export function projectWorkspaceHref(projectId: string, search: ProjectSearch = {}): string {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(search)) {
    if (value !== undefined) query.set(key, String(value));
  }
  const path = `/projects/${encodeURIComponent(projectId)}`;
  return query.size ? `${path}?${query}` : path;
}

export type NavigateProject = (
  next: Partial<ProjectSearch>,
  options?: { replace?: boolean },
) => void;

export function selectEditSession(sessionId: string): Partial<ProjectSearch> {
  return {
    sessionId,
    clipId: undefined,
    episodeId: undefined,
    sceneId: undefined,
    shotId: undefined,
    artifactId: undefined,
  };
}
