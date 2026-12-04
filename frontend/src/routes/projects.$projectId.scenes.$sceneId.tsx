import { createRoute, useBlocker } from "@tanstack/react-router";
import { useCallback, useRef, useState } from "react";

import { UnsavedChangesDialog } from "../features/scenes/UnsavedChangesDialog";
import { discardStoredShotDraft } from "../features/shots/shotDraftStorage";
import { LazySceneWorkspace } from "./pages";
import { projectRoute } from "./projects.$projectId";

export const projectSceneWorkspaceRoute = createRoute({
  getParentRoute: () => projectRoute,
  path: "/scenes/$sceneId",
  validateSearch: (search: Record<string, unknown>) => ({
    shotId: typeof search.shotId === "string" ? search.shotId : undefined,
    ...(typeof search.editSessionId === "string" ? { editSessionId: search.editSessionId } : {}),
    ...(typeof search.editClipId === "string" ? { editClipId: search.editClipId } : {}),
    tool:
      search.tool === "director" || search.tool === "prompts" || search.tool === "generate"
        ? search.tool
        : undefined,
    ...(search.review === true ? { review: true as const } : {}),
  }),
  component: SceneWorkspacePage,
});

function SceneWorkspacePage() {
  const { projectId, sceneId } = projectSceneWorkspaceRoute.useParams();
  const { shotId, tool, review, editSessionId, editClipId } =
    projectSceneWorkspaceRoute.useSearch();
  const navigate = projectSceneWorkspaceRoute.useNavigate();
  const [hasUnsavedDesign, setHasUnsavedDesign] = useState(false);
  const dirtyShotRef = useRef<string | null>(null);
  const [discardRevision, setDiscardRevision] = useState(0);
  const blocker = useBlocker({
    shouldBlockFn: ({ current, next }) => {
      const before = "shotId" in current.search ? current.search.shotId : undefined;
      const after = "shotId" in next.search ? next.search.shotId : undefined;
      return (
        dirtyShotRef.current !== null && (current.pathname !== next.pathname || before !== after)
      );
    },
    enableBeforeUnload: hasUnsavedDesign,
    disabled: !hasUnsavedDesign,
    withResolver: true,
  });
  const handleDirtyShot = useCallback((dirtyShotId: string | null) => {
    dirtyShotRef.current = dirtyShotId;
    setHasUnsavedDesign(dirtyShotId !== null);
  }, []);
  const handleSelectedShot = useCallback(
    (selected: string) => {
      handleDirtyShot(null);
      void navigate({
        to: "/projects/$projectId/scenes/$sceneId",
        params: { projectId, sceneId },
        search: (previous) => ({ ...previous, shotId: selected }),
        replace: true,
      });
    },
    [handleDirtyShot, navigate, projectId, sceneId],
  );
  return (
    <>
      <LazySceneWorkspace
        key={`${projectId}:${sceneId}:${discardRevision}`}
        projectId={projectId}
        sceneId={sceneId}
        routeShotId={shotId ?? null}
        openDirector={tool === "director"}
        openPrompts={tool === "prompts"}
        openGenerate={tool === "generate"}
        openCandidates={review}
        onDirtyShotChange={handleDirtyShot}
        onSelectedShotChange={handleSelectedShot}
        onOpenOverview={() =>
          void navigate({
            to: "/projects/$projectId/scenes",
            params: { projectId },
          })
        }
        onOpenEditing={() =>
          void navigate({
            to: "/projects/$projectId/edit",
            params: { projectId },
            search: { sessionId: editSessionId, clipId: editClipId },
          })
        }
        editingReturnHref={
          editSessionId
            ? `/projects/${projectId}/edit?${new URLSearchParams({ sessionId: editSessionId, ...(editClipId ? { clipId: editClipId } : {}) })}`
            : undefined
        }
      />
      {blocker.status === "blocked" && (
        <UnsavedChangesDialog
          title="离开场景前先处理当前草稿"
          detail="当前镜头有未保存的设计。返回保存可保留修改；确认放弃后才会离开当前场景。"
          discardLabel="放弃并离开"
          onReturnToSave={blocker.reset}
          onDiscard={async () => {
            const dirtyShotId = dirtyShotRef.current;
            if (dirtyShotId !== null) await discardStoredShotDraft(projectId, dirtyShotId);
            handleDirtyShot(null);
            setDiscardRevision((value) => value + 1);
            blocker.proceed();
          }}
        />
      )}
    </>
  );
}
