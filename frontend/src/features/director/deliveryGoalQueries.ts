import { useQuery } from "@tanstack/react-query";
import { apiGet } from "../../lib/api";
import { queryKeys } from "../../lib/queryKeys";
import type { components } from "../../shared/api/generated";
import { findProjectDirectorThread } from "./api";

export type DeliveryGoal = components["schemas"]["RunRead"];
type GoalPage = components["schemas"]["RunPage"];
type Plan = components["schemas"]["PlanRead"];

export const deliveryGoalPath = (projectId: string) =>
  `/api/v1/projects/${projectId}/director/master-runs`;

export function goalNeedsRefresh(goal?: DeliveryGoal) {
  return Boolean(goal && ["planning", "waiting", "running", "stopping"].includes(goal.status));
}

export const deliveryGoalKey = (projectId: string, goalId?: string | null) =>
  [...queryKeys.director.goals(projectId), "discussion", goalId] as const;

export function useProjectDirectorThread(projectId: string, enabled: boolean) {
  return useQuery({
    queryKey: ["project-director-thread", projectId],
    queryFn: ({ signal }) => findProjectDirectorThread(projectId, signal),
    enabled,
    retry: false,
  });
}

export function useDeliveryGoalPage(projectId: string, offset: number, enabled = true) {
  return useQuery({
    queryKey: [...queryKeys.director.goals(projectId), "page", offset],
    queryFn: ({ signal }) =>
      apiGet<GoalPage>(
        `${deliveryGoalPath(projectId)}?limit=10&offset=${offset}`,
        undefined,
        signal,
      ),
    enabled,
    retry: false,
    refetchInterval: (query) => (query.state.data?.items.some(goalNeedsRefresh) ? 5000 : false),
  });
}

export function useDeliveryGoalPlan(projectId: string, goalId?: string, enabled = true) {
  return useQuery({
    queryKey: [...queryKeys.director.goals(projectId), goalId, "plans"],
    queryFn: ({ signal }) =>
      apiGet<Plan[]>(`${deliveryGoalPath(projectId)}/${goalId}/plans?limit=1`, undefined, signal),
    enabled: Boolean(goalId && enabled),
    retry: false,
  });
}

export function useDeliveryGoal(projectId: string, goalId?: string | null, enabled = true) {
  return useQuery({
    queryKey: deliveryGoalKey(projectId, goalId),
    queryFn: ({ signal }) =>
      apiGet<DeliveryGoal>(`${deliveryGoalPath(projectId)}/${goalId}`, undefined, signal),
    enabled: Boolean(goalId && enabled),
    retry: false,
    refetchInterval: (query) => (goalNeedsRefresh(query.state.data) ? 5000 : false),
  });
}
