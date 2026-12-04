import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  createWorkspaceModelProfile,
  getWorkspaceModelProfile,
  listModels,
  listWorkspaceModelProfiles,
  updateWorkspaceModelProfile,
  type ProfileBindingInput,
} from "../../features/model-controls/api";
import { queryKeys } from "../../lib/queryKeys";

const PLANNING_SLOTS = ["planning.brief", "planning.script", "planning.storyboard"];

export function useWorkspaceTextModel(workspaceId: string, enabled = true) {
  const queryClient = useQueryClient();
  const profiles = useQuery({
    queryKey: queryKeys.model.workspaceProfiles(workspaceId),
    queryFn: () => listWorkspaceModelProfiles(workspaceId),
    enabled,
    retry: false,
  });
  const defaultId = profiles.data?.find((item) => item.is_default)?.id ?? null;
  const profile = useQuery({
    queryKey: queryKeys.model.workspaceProfile(workspaceId, defaultId),
    queryFn: () => getWorkspaceModelProfile(workspaceId, defaultId!),
    enabled: enabled && Boolean(defaultId),
    retry: false,
  });
  const models = useQuery({
    queryKey: queryKeys.model.catalog(workspaceId),
    queryFn: ({ signal }) => listModels(undefined, workspaceId, signal),
    enabled,
    retry: false,
  });
  const refresh = async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: queryKeys.model.workspaceProfiles(workspaceId) }),
      queryClient.invalidateQueries({ queryKey: ["workspace-model-profile", workspaceId] }),
      queryClient.invalidateQueries({ queryKey: ["model-bindings-effective"] }),
    ]);
  };
  const ready = profiles.isSuccess && models.isSuccess && (!defaultId || profile.isSuccess);
  const isActive = (modelId: string) =>
    PLANNING_SLOTS.every((slot) => {
      const binding = profile.data?.bindings?.[slot];
      return binding?.model_id === modelId && binding.enabled !== false;
    });
  const canActivate = (modelId: string) =>
    ready &&
    models.data?.some(
      (model) =>
        model.id === modelId &&
        model.source === "workspace" &&
        model.available &&
        model.capabilities.includes("text.generate"),
    );
  const activate = useMutation({
    retry: false,
    mutationFn: async (modelId: string) => {
      if (!canActivate(modelId)) throw new Error("请先连接并验证该模型。");
      const bindings: Record<string, ProfileBindingInput> = {};
      for (const slot of PLANNING_SLOTS) {
        const current = profile.data?.bindings?.[slot];
        bindings[slot] = {
          model_id: modelId,
          native_options: current?.model_id === modelId ? current.native_options : {},
          enabled: true,
        };
      }
      if (!defaultId) {
        return createWorkspaceModelProfile(workspaceId, {
          name: "默认语言模型",
          bindings,
          is_default: true,
        });
      }
      if (!profile.data) throw new Error("无法读取当前模型配置。");
      return updateWorkspaceModelProfile(workspaceId, defaultId, {
        expected_version: profile.data.version,
        bindings,
      });
    },
    onSuccess: async (saved) => {
      queryClient.setQueryData(queryKeys.model.workspaceProfile(workspaceId, saved.id), saved);
      await refresh();
    },
    onError: refresh,
  });
  return {
    activate,
    isActive,
    canActivate,
    ready,
    loadError: enabled && (profiles.isError || models.isError || profile.isError),
  };
}
