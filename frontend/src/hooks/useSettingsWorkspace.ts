import { useQuery } from "@tanstack/react-query";
import { useCallback, useEffect, useState } from "react";
import {
  getSelectedWorkspaceId,
  setSelectedWorkspaceId as persistSelectedWorkspaceId,
} from "../lib/navigationPreferences";
import { listWorkspaceProjects, listWorkspaces } from "../features/access/api";
import { queryKeys } from "../lib/queryKeys";

export function useSettingsWorkspace(
  onSelect?: (workspaceId: string | null) => void,
  persistSelection = true,
) {
  const workspaces = useQuery({
    queryKey: queryKeys.workspace.list(),
    queryFn: listWorkspaces,
  });
  const [selectedWorkspaceId, setSelectedWorkspaceId] = useState<string | null>(
    getSelectedWorkspaceId,
  );
  const selectWorkspace = useCallback(
    (workspaceId: string | null) => {
      if (persistSelection) persistSelectedWorkspaceId(workspaceId);
      setSelectedWorkspaceId(workspaceId);
      onSelect?.(workspaceId);
    },
    [onSelect, persistSelection],
  );

  useEffect(() => {
    if (!selectedWorkspaceId && workspaces.data?.[0]) selectWorkspace(workspaces.data[0].id);
    if (
      selectedWorkspaceId &&
      workspaces.data &&
      !workspaces.data.some((workspace) => workspace.id === selectedWorkspaceId)
    ) {
      selectWorkspace(workspaces.data[0]?.id ?? null);
    }
  }, [selectWorkspace, selectedWorkspaceId, workspaces.data]);

  const projects = useQuery({
    queryKey: queryKeys.workspace.projects(selectedWorkspaceId),
    queryFn: () => listWorkspaceProjects(selectedWorkspaceId!),
    enabled: Boolean(selectedWorkspaceId),
  });

  return { workspaces, projects, selectedWorkspaceId, selectWorkspace };
}
