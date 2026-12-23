import { useQuery } from "@tanstack/react-query";

import { queryKeys } from "../../lib/queryKeys";
import { fetchDirectorCapabilities } from "../director/api";
import { getExecutionModelPreflight, listModels } from "../model-controls/api";
import type { ShotVideoMode } from "./shotNextAction";

export function useShotProductionQueries(
  projectId: string,
  workspaceId: string | null,
  videoMode: ShotVideoMode,
  enabled: boolean,
) {
  const capabilities = useQuery({
    queryKey: queryKeys.director.capabilities(projectId),
    queryFn: () => fetchDirectorCapabilities(projectId),
    enabled: Boolean(projectId) && enabled,
    subscribed: enabled,
    retry: false,
  });
  const models = useQuery({
    queryKey: queryKeys.model.catalog(workspaceId),
    queryFn: ({ signal }) => listModels(undefined, workspaceId, signal),
    enabled: Boolean(projectId) && enabled,
    subscribed: enabled,
    staleTime: 60_000,
    retry: false,
  });
  const modelPreflight = useQuery({
    queryKey:
      videoMode === "first_frame"
        ? queryKeys.model.executionPreflight(projectId)
        : [...queryKeys.model.executionPreflight(projectId), videoMode],
    queryFn: () => getExecutionModelPreflight(projectId, videoMode),
    enabled: Boolean(projectId) && enabled,
    subscribed: enabled,
    retry: false,
  });
  return { capabilities, models, modelPreflight, videoMode };
}

export type ShotProductionQueries = ReturnType<typeof useShotProductionQueries>;
