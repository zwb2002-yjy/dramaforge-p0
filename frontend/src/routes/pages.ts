import { lazyRouteComponent } from "@tanstack/react-router";

/**
 * Lazily imported route page components (V2 perf foundation).
 *
 * Load tools only when the project or workspace opens them.
 */

export const LazyScriptWorkspace = lazyRouteComponent(
  () => import("../features/script/ScriptWorkspace"),
  "ScriptWorkspace",
);

export const LazyAssetCardsPanel = lazyRouteComponent(
  () => import("../features/assets/AssetCardsPanel"),
  "AssetCardsPanel",
);

export const LazySceneStoryboardWall = lazyRouteComponent(
  () => import("../features/scenes/SceneStoryboardWall"),
  "SceneStoryboardWall",
);

export const LazySceneWorkspace = lazyRouteComponent(
  () => import("../features/scenes/SceneWorkspace"),
  "SceneWorkspace",
);

export const LazyReviewWorkspace = lazyRouteComponent(
  () => import("../features/review/ReviewWorkspace"),
  "ReviewWorkspace",
);

export const LazyEditingWorkspace = lazyRouteComponent(
  () => import("../features/editing/EditingWorkspace"),
  "EditingWorkspace",
);

export const LazyProductionPage = lazyRouteComponent(
  () => import("../features/production/ProductionWorkspace"),
  "ProductionWorkspace",
);

export const LazyWorkspaceSettingsPage = lazyRouteComponent(
  () => import("../features/settings/SettingsPanels"),
  "WorkspaceSettingsPage",
);
