import { useQuery } from "@tanstack/react-query";
import { apiGet } from "../../lib/api";
import { queryKeys } from "../../lib/queryKeys";
import type { components } from "../../shared/api/generated";

export type DeliveryGoal = components["schemas"]["RunRead"];

export const deliveryGoalPath = (projectId: string) =>
  `/api/v1/projects/${projectId}/director/master-runs`;

export function goalNeedsRefresh(goal?: DeliveryGoal) {
  return Boolean(goal && ["planning", "waiting", "running", "stopping"].includes(goal.status));
}

export const deliveryGoalKey = (projectId: string, goalId?: string | null) =>
  [...queryKeys.director.goals(projectId), "discussion", goalId] as const;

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
