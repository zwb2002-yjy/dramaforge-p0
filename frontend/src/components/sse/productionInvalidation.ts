import type { Query } from "@tanstack/react-query";

type RecordValue = Record<string, unknown>;
export type ProductionChange = {
  projectId: string;
  kind: string;
  shotId?: string;
  workspaceId?: string;
};

const PROJECT_FACTS = new Set([
  "production-summary",
  "production-run-history",
  "production-todos",
  "production-artifact-history",
  "production-workflow-overview",
  "scenes",
  "scene-summaries",
  "shots",
  "review-shots",
  "project-workspace-context",
  "edit-final-films",
]);
const SHOT_FACTS = new Set([
  "shot-workbench",
  "shot-production-trace",
  "execution-trace",
  "review-shot-workbench",
  "review-summary",
  "repairs",
  "repair-plan",
  "director-turns",
]);
const FORMAL_FACTS = new Set(["opencut-manifest", "shot-references", "shot-reference-resolution"]);
const GOAL_FACTS = new Set([
  "master_run_changed",
  "master_run_plan_applied",
  "master_run_plan_proposed",
  "business_flow_changed",
  "business_step_changed",
  "execution_accepted",
  "execution_started",
  "execution_changed",
  "delivery_facts_changed",
  "unknown",
]);
const record = (value: unknown): RecordValue | null =>
  value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as RecordValue)
    : null;

export function parseProductionChange(data: unknown, workspaceId: string): ProductionChange | null {
  const envelope = record(data);
  if (envelope?.topic !== "production.facts.v1") return null;
  if (typeof envelope.workspace_id === "string" && envelope.workspace_id !== workspaceId)
    return null;
  const payload = record(envelope.payload);
  const projectId = envelope.project_id ?? payload?.project_id;
  if (typeof projectId !== "string" || !projectId) return null;
  if (payload?.project_id && payload.project_id !== projectId) return null;
  const notice = record(payload?.notice);
  if (
    notice?.kind === "project_changed" &&
    (notice.project_id !== projectId || envelope.workspace_id !== workspaceId)
  )
    return null;
  return {
    projectId,
    workspaceId,
    kind: typeof notice?.kind === "string" ? notice.kind : "unknown",
    shotId: typeof notice?.shot_id === "string" ? notice.shot_id : undefined,
  };
}

/** Invalidate projections, never settings, script documents or editable timelines. */
export function productionQueryAffected(query: Query, changes: ProductionChange[]): boolean {
  const [root, projectId, entityId] = query.queryKey;
  if (typeof root !== "string") return false;
  return changes.some((change) => {
    if (change.kind === "project_changed") {
      if (root === "workspace-projects") return projectId === change.workspaceId;
      return (
        change.projectId === projectId &&
        (root === "project" ||
          root === "project-workspace-context" ||
          root === "production-workflow-overview")
      );
    }
    if (change.projectId !== projectId) return false;
    if (change.kind === "director_turn_changed") {
      return (
        root === "director-turns" &&
        (!change.shotId || entityId === "project" || query.queryKey[3] === change.shotId)
      );
    }
    if (root === "director-goals" && GOAL_FACTS.has(change.kind)) return true;
    if (PROJECT_FACTS.has(root)) return true;
    if (root === "scene-workspace") {
      const shots = record(query.state.data)?.shots;
      // Without cached membership, conservatively mark the scene stale.
      return (
        !change.shotId ||
        !Array.isArray(shots) ||
        shots.some((shot) => record(shot)?.id === change.shotId)
      );
    }
    if (SHOT_FACTS.has(root)) {
      // Turn keys include scopeType before scopeEntityId.
      const target = root === "director-turns" ? query.queryKey[3] : entityId;
      return (
        !change.shotId ||
        target === change.shotId ||
        (root === "director-turns" && entityId === "project")
      );
    }
    if (change.kind === "formal_selected" || change.kind === "unknown") {
      return (
        FORMAL_FACTS.has(root) &&
        (root === "opencut-manifest" || !change.shotId || entityId === change.shotId)
      );
    }
    return false;
  });
}

const RECOVERY_STATUSES = {
  "director-goals": new Set(["planning", "waiting", "running", "stopping"]),
  "director-turns": new Set(["queued", "thinking", "awaiting_execution"]),
  "edit-final-films": new Set(["queued", "running", "cancel_requested"]),
} as const;

export function needsWorkspaceRecovery(query: Query, projectId: string): boolean {
  const [root, project] = query.queryKey;
  if (project !== projectId) return false;
  const data: unknown = query.state.data;
  const value = record(data);
  if (root === "production-summary") {
    return typeof value?.running_runs === "number" && value.running_runs > 0;
  }
  const items = Array.isArray(data) ? data : value?.items;
  const rows: unknown[] = Array.isArray(items) ? items : [data];
  if (root === "production-todos") {
    return rows.some((row) => record(row)?.category === "generating");
  }
  if (root === "production-run-history") {
    return rows.some((row) => record(row)?.status === "cancel_requested");
  }
  if (root !== "director-goals" && root !== "director-turns" && root !== "edit-final-films") {
    return false;
  }
  return rows.some((row) => {
    const status = record(row)?.status;
    return typeof status === "string" && RECOVERY_STATUSES[root].has(status);
  });
}
