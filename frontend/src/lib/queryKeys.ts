/**
 * Central React Query key factory.
 *
 * Every consumer uses these helpers so query keys and invalidation prefixes
 * are defined once. Shapes are deliberately identical to the pre-factory
 * tuples — this is an organization change, not a cache-semantics change:
 * Formal confirmations still refetch, Candidate previews stay zero-write,
 * and stale operations remain fail-closed.
 */
import type { components } from "../shared/api/generated";

export const queryKeys = {
  health: () => ["health"] as const,

  auth: {
    bootstrap: () => ["bootstrap-status"] as const,
    currentUser: () => ["current-user"] as const,
  },

  workspace: {
    list: () => ["workspaces"] as const,
    projects: (workspaceId: string | null) => ["workspace-projects", workspaceId] as const,
    /** Bare prefix for cross-workspace invalidation. */
    projectsRoot: () => ["workspace-projects"] as const,
    state: (projectId: string) => ["workspace-state", projectId] as const,
  },

  project: {
    detail: (projectId: string) => ["project", projectId] as const,
    workspaceContext: (projectId: string) => ["project-workspace-context", projectId] as const,
    creativeOptions: (workspaceId: string | null) =>
      ["project-creative-options", workspaceId] as const,
  },

  source: {
    root: (projectId: string) => ["project-sources", projectId] as const,
    files: (projectId: string) => ["project-sources", projectId, "files"] as const,
    use: (projectId: string, revisionId: string) =>
      ["project-sources", projectId, "use", revisionId] as const,
    capabilities: (projectId: string) => ["project-sources", projectId, "capabilities"] as const,
    revision: (projectId: string, revisionId: string | null | undefined) =>
      ["project-sources", projectId, "revision", revisionId] as const,
    fragments: (
      projectId: string,
      extractionId: string | null | undefined,
      offset: number,
      locatorKind: string,
    ) => ["project-sources", projectId, "fragments", extractionId, offset, locatorKind] as const,
  },

  research: {
    root: (projectId: string) => ["research", projectId] as const,
    results: (projectId: string, kind: string, q: string) =>
      ["research", projectId, "results", kind, q] as const,
    revision: (projectId: string, revisionId: string | null | undefined) =>
      ["research", projectId, "revision", revisionId] as const,
    revisions: (projectId: string, resultId: string | null | undefined) =>
      ["research", projectId, "revisions", resultId] as const,
    analyses: (projectId: string, revisionId: string | null) =>
      ["research", projectId, "analyses", revisionId] as const,
    analysis: (projectId: string, analysisId: string | null | undefined) =>
      ["research", projectId, "analysis", analysisId] as const,
  },

  knowledge: {
    root: () => ["knowledge"] as const,
    entries: (status: string, kind: string, q: string) =>
      ["knowledge", "entries", status, kind, q] as const,
    entry: (entryId: string | null | undefined) => ["knowledge", "entry", entryId] as const,
    revisions: (entryId: string | null | undefined) => ["knowledge", "revisions", entryId] as const,
  },
  scene: {
    workspaceRoot: (projectId: string) => ["scene-workspace", projectId] as const,
    list: (projectId: string) => ["scenes", projectId] as const,
    summaries: (projectId: string) => ["scene-summaries", projectId] as const,
    workspace: (projectId: string, sceneId: string | null | undefined) =>
      ["scene-workspace", projectId, sceneId] as const,
  },

  shot: {
    voiceOptions: (projectId: string) => ["voice-options", projectId] as const,
    list: (projectId: string) => ["shots", projectId] as const,
    workbench: (projectId: string, shotId: string | null | undefined) =>
      ["shot-workbench", projectId, shotId] as const,
    productionTrace: (projectId: string, shotId: string | null | undefined) =>
      ["shot-production-trace", projectId, shotId] as const,
    executionTrace: (projectId: string | undefined, shotId: string, runId: string | null) =>
      ["execution-trace", projectId, shotId, runId] as const,
    review: (projectId: string) => ["review-shots", projectId] as const,
    reviewWorkbench: (projectId: string, shotId: string | null | undefined) =>
      ["review-shot-workbench", projectId, shotId] as const,
  },

  asset: {
    adoptionEligibility: (scope: string | null) => ["asset-adoption-eligibility", scope] as const,
    publicLibraryRoot: () => ["public-library"] as const,
    publicLibrary: (projectId: string, q: string, status: string, offset: number) =>
      ["public-library", projectId, q, status, offset] as const,
    publicItemHash: (projectId: string, linkId: string, itemId: string, version: number) =>
      ["public-item-hash", projectId, linkId, itemId, version] as const,
    publicLinks: (projectId: string) => ["public-links", projectId] as const,
    /** Bare prefix; matches every filtered variant for invalidation. */
    root: (projectId: string) => ["project-assets", projectId] as const,
    list: (
      projectId: string,
      kindFilter: string,
      statusFilter: string,
      nameFilter: string,
      tagFilter: string,
    ) => ["project-assets", projectId, kindFilter, statusFilter, nameFilter, tagFilter] as const,
    tags: (projectId: string) => ["asset-tags", projectId] as const,
    /** Bare prefix; matches every asset's version list for invalidation. */
    versionsRoot: (projectId: string) => ["asset-versions", projectId] as const,
    versions: (projectId: string, assetId: string) =>
      ["asset-versions", projectId, assetId] as const,
    /** Bare prefix; matches every asset's card projection for invalidation. */
    cardRoot: (projectId: string) => ["asset-card", projectId] as const,
    card: (projectId: string, assetId: string) => ["asset-card", projectId, assetId] as const,
    picker: (projectId: string) => ["picker-assets", projectId] as const,
    shotReferences: (projectId: string, shotId: string | null | undefined) =>
      ["shot-references", projectId, shotId] as const,
    referenceResolution: (projectId: string, shotId: string | null | undefined) =>
      ["shot-reference-resolution", projectId, shotId] as const,
  },

  production: {
    summary: (projectId: string) => ["production-summary", projectId] as const,
    batchPreview: (projectId: string, sceneId: string | null, stage: string) =>
      ["batch-production-preview", projectId, sceneId, stage] as const,
    batchPreviewRoot: (projectId: string) => ["batch-production-preview", projectId] as const,
    todos: (projectId: string) => ["production-todos", projectId] as const,
    runHistory: (projectId: string) => ["production-run-history", projectId] as const,
    candidateHistory: (projectId: string) => ["candidate-branch-history", projectId] as const,
    artifactHistory: (projectId: string) => ["production-artifact-history", projectId] as const,
    productionWorkflowOverview: (projectId: string) =>
      ["production-workflow-overview", projectId] as const,
    provenance: (
      projectId: string,
      targetId: string | null | undefined,
      scope: "scene" | "shot" = "shot",
    ) => ["creative-provenance", projectId, scope, targetId] as const,
    creativeCatalog: (projectId: string) => ["creative-capability-catalog", projectId] as const,
    opencutManifest: (projectId: string) => ["opencut-manifest", projectId] as const,
  },

  director: {
    goals: (projectId: string) => ["director-goals", projectId] as const,
    turns: (projectId: string, scopeType: string, scopeEntityId: string | null | undefined) =>
      ["director-turns", projectId, scopeType, scopeEntityId] as const,
    capabilities: (projectId: string) => ["director-capabilities", projectId] as const,
  },

  review: {
    annotations: (projectId: string, shotId: string | null | undefined) =>
      ["review-annotations", projectId, shotId] as const,
    summary: (
      projectId: string,
      shotId: string | null | undefined,
      artifactId: string | null | undefined,
      reviewKind: string,
      stage: string,
    ) => ["review-summary", projectId, shotId, artifactId, reviewKind, stage] as const,
    repairPlan: (
      projectId: string,
      shotId: string | null | undefined,
      target?: components["schemas"]["RepairArtifactTarget"],
    ) => ["repair-plan", projectId, shotId, ...(target ? [target] : [])] as const,
    repairs: (projectId: string, shotId: string | null | undefined) =>
      ["repairs", projectId, shotId] as const,
    targetRepair: (
      projectId: string,
      shotId: string | null | undefined,
      repairRequestId: string | null | undefined,
    ) => ["review-target-repair", projectId, shotId, repairRequestId] as const,
  },

  maintenance: {
    recovery: () => ["maintenance", "recovery"] as const,
  },

  editing: {
    assetSources: (projectId: string) => ["editing-asset-sources", projectId] as const,
    episodeDeliveries: (projectId: string) => ["episode-deliveries", projectId] as const,
    audioLibraryRoot: (projectId: string) => ["editing-audio-library", projectId] as const,
    audioLibrary: (projectId: string, cursor: string | null) =>
      ["editing-audio-library", projectId, cursor] as const,
    sessions: (projectId: string) => ["edit-sessions", projectId] as const,
    films: (projectId: string, sessionId: string | undefined, version: number | undefined) =>
      ["edit-final-films", projectId, sessionId, version] as const,
    session: (projectId: string, sessionId: string | null | undefined) =>
      ["edit-session", projectId, sessionId] as const,
  },

  script: {
    proposals: (projectId: string) => ["story-proposals", projectId] as const,
    workspace: (projectId: string) => ["script-workspace", projectId] as const,
  },

  model: {
    catalog: (workspaceId?: string | null) =>
      workspaceId === undefined ? (["models"] as const) : (["models", workspaceId] as const),
    slots: () => ["model-slots"] as const,
    workspaceProfiles: (workspaceId: string | null) =>
      ["workspace-model-profiles", workspaceId] as const,
    workspaceProfile: (workspaceId: string | null, profileId: string | null) =>
      ["workspace-model-profile", workspaceId, profileId] as const,
    effectiveBindings: (projectId: string) => ["model-bindings-effective", projectId] as const,
    executionPreflight: (projectId: string) => ["execution-model-preflight", projectId] as const,
    workspaceBindings: (workspaceId: string | null) =>
      ["workspace-model-bindings", workspaceId] as const,
    generationOptionsRoot: (projectId: string) => ["model-generation-options", projectId] as const,
    generationOptions: (
      projectId: string,
      workspaceId: string | null,
      stage: string,
      mode: string,
    ) => ["model-generation-options", projectId, workspaceId, stage, mode] as const,
    projectProfile: (projectId: string) => ["project-model-profile", projectId] as const,
    candidates: (projectId: string, operation: string) =>
      ["model-candidates", projectId, operation] as const,
  },

  provider: {
    gateway: (workspaceId: string, connectionId: string | null | undefined, revision?: string) =>
      ["provider-gateway", workspaceId, connectionId, revision] as const,
    connections: (workspaceId: string | null) => ["provider-connections", workspaceId] as const,
    plugins: () => ["provider-plugins"] as const,
    probes: (workspaceId: string | null, connectionId: string | null | undefined) =>
      ["provider-probes", workspaceId, connectionId] as const,
    /** Bare prefix: invalidate probes for every connection of a workspace. */
    probesRoot: (workspaceId: string | null) => ["provider-probes", workspaceId] as const,
    bindings: (workspaceId: string | null, connectionId: string | null | undefined) =>
      ["provider-bindings", workspaceId, connectionId] as const,
    /** Bare prefix: invalidate bindings for every connection of a workspace. */
    bindingsRoot: (workspaceId: string | null) => ["provider-bindings", workspaceId] as const,
    /** Read-only project → purpose → model binding view (#9). */
    projectBindings: (projectId: string | null) =>
      ["project-provider-bindings", projectId] as const,
  },
} as const;
