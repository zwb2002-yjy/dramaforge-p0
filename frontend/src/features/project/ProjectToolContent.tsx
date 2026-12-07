import { useBlocker } from "@tanstack/react-router";
import { lazy, useRef, useState } from "react";
import { Button, Dialog } from "../../components/ui";
import type { NavigateProject, ProjectSearch } from "../../lib/workspaceRoutes";
import { timelineCopy } from "../editing/timelineCopy";
import { reviewOriginSearch, reviewTargetSearch } from "../review/reviewTarget";
import { UnsavedChangesDialog } from "../scenes/UnsavedChangesDialog";
import { discardStoredShotDraft } from "../shots/shotDraftStorage";
import { projectWorkspaceHref } from "../../lib/workspaceRoutes";
import type { ProjectRead } from "./api";
import {
  LazyAssetCardsPanel,
  LazyEditingWorkspace,
  LazyProductionPage,
  LazyReviewWorkspace,
  LazySceneStoryboardWall,
  LazySceneWorkspace,
  LazyScriptWorkspace,
} from "../../routes/pages";

const ProjectMaterials = lazy(async () => {
  const { LibraryWorkspace } = await import("../knowledge/LibraryWorkspace");
  return { default: LibraryWorkspace };
});

type Props = { project: ProjectRead; search: ProjectSearch; onNavigate: NavigateProject };

export function ProjectToolContent({ project, search, onNavigate }: Props) {
  const projectId = project.id;
  switch (search.tool) {
    case "script":
      return (
        <LazyScriptWorkspace
          projectId={projectId}
          project={project}
          onOpenScene={(sceneId) =>
            onNavigate({ sceneId, tool: undefined, shotId: undefined, focus: undefined })
          }
        />
      );
    case "materials":
      return <ProjectMaterials scope="project" projectId={projectId} />;
    case "assets":
      return (
        <LazyAssetCardsPanel
          key={search.kind ?? ""}
          initialKind={search.kind}
          projectId={projectId}
        />
      );
    case "review":
      return (
        <LazyReviewWorkspace
          projectId={projectId}
          targetSearch={reviewTargetSearch(search)}
          origin={reviewOriginSearch(search)}
        />
      );
    case "editing":
      return <EditingTool project={project} search={search} onNavigate={onNavigate} />;
    case "production":
      if (
        search.sceneId &&
        (search.focus === "prompts" || search.focus === "generate" || search.focus === "structure")
      ) {
        return (
          <SceneTool
            key={search.sceneId}
            project={project}
            search={search}
            onNavigate={onNavigate}
          />
        );
      }
      if (search.focus === "structure") {
        return <LazySceneStoryboardWall projectId={projectId} />;
      }
      return (
        <LazyProductionPage
          key={search.shotId ?? ""}
          projectId={projectId}
          initialShotId={search.shotId}
        />
      );
    default:
      return null;
  }
}

function SceneTool({ project, search, onNavigate }: Props) {
  const { sceneId, shotId, sessionId, clipId, focus } = search;
  const dirtyShot = useRef<string | null>(null);
  const [dirty, setDirty] = useState(false);
  const [discardRevision, setDiscardRevision] = useState(0);
  function changeDirty(value: string | null) {
    dirtyShot.current = value;
    setDirty(value !== null);
  }
  const blocker = useBlocker({
    shouldBlockFn: ({ current, next }) => {
      const route: ProjectSearch = next.search;
      return (
        dirtyShot.current !== null &&
        (current.pathname !== next.pathname ||
          route.tool !== "production" ||
          route.sceneId !== sceneId ||
          route.shotId !== shotId ||
          route.focus !== focus)
      );
    },
    enableBeforeUnload: dirty,
    disabled: !dirty,
    withResolver: true,
  });
  return (
    <>
      <LazySceneWorkspace
        key={`${project.id}:${sceneId}:${discardRevision}`}
        projectId={project.id}
        sceneId={sceneId!}
        routeShotId={shotId ?? null}
        openPrompts={focus === "prompts"}
        openGenerate={focus === "generate"}
        onDirtyShotChange={changeDirty}
        onSelectedShotChange={(shotId) => {
          changeDirty(null);
          onNavigate({ shotId }, { replace: true });
        }}
        onOpenOverview={() =>
          onNavigate({ sceneId: undefined, shotId: undefined, focus: "structure" })
        }
        onOpenEditing={() => onNavigate({ tool: "editing", focus: undefined, sessionId, clipId })}
        editingReturnHref={
          sessionId
            ? projectWorkspaceHref(project.id, { tool: "editing", sessionId, clipId })
            : undefined
        }
      />
      {blocker.status === "blocked" && (
        <UnsavedChangesDialog
          title="离开场景前先处理当前草稿"
          detail="当前镜头有未保存的设计。返回保存可保留修改。"
          discardLabel="放弃并离开"
          onReturnToSave={blocker.reset}
          onDiscard={async () => {
            if (dirtyShot.current) await discardStoredShotDraft(project.id, dirtyShot.current);
            changeDirty(null);
            setDiscardRevision((value) => value + 1);
            blocker.proceed();
          }}
        />
      )}
    </>
  );
}

function EditingTool({ project, search, onNavigate }: Props) {
  const { sessionId, clipId } = search;
  const [dirty, setDirty] = useState(false);
  const dirtyRef = useRef(false);
  const saveAction = useRef<HTMLButtonElement>(null);
  const focusSaveAfterClose = useRef(false);
  const [discardRevision, setDiscardRevision] = useState(0);
  const changeDirty = (value: boolean) => {
    dirtyRef.current = value;
    setDirty(value);
  };
  const blocker = useBlocker({
    shouldBlockFn: ({ current, next }) => {
      const nextSearch: ProjectSearch = next.search;
      return (
        dirtyRef.current &&
        (current.pathname !== next.pathname ||
          nextSearch.tool !== "editing" ||
          nextSearch.sessionId !== sessionId)
      );
    },
    enableBeforeUnload: dirty,
    disabled: !dirty,
    withResolver: true,
  });
  return (
    <>
      <LazyEditingWorkspace
        workType={project.work_type}
        key={`${project.id}:${sessionId}:${discardRevision}`}
        projectId={project.id}
        sessionId={sessionId}
        clipId={clipId}
        onDirtyStateChange={changeDirty}
        saveActionRef={saveAction}
        onOpenShot={(sceneId, shotId, clipId) =>
          onNavigate({ sceneId, shotId, tool: undefined, focus: undefined, clipId })
        }
        onSelectedClipChange={(selected) => {
          if (selected !== clipId) onNavigate({ clipId: selected }, { replace: true });
        }}
        onSessionSelected={(sessionId) => onNavigate({ sessionId, clipId: undefined })}
        onSessionCreated={(sessionId) => onNavigate({ sessionId, clipId: undefined })}
      />
      <Dialog
        open={blocker.status === "blocked"}
        title={timelineCopy.leaveTitle}
        onClose={() => blocker.reset?.()}
        afterClose={() => {
          if (focusSaveAfterClose.current) {
            focusSaveAfterClose.current = false;
            saveAction.current?.focus();
          }
        }}
        actions={
          <>
            <Button
              tone="primary"
              onClick={() => {
                focusSaveAfterClose.current = true;
                blocker.reset?.();
              }}
            >
              {timelineCopy.returnToSave}
            </Button>
            <Button
              tone="danger"
              onClick={() => {
                changeDirty(false);
                setDiscardRevision((value) => value + 1);
                blocker.proceed?.();
              }}
            >
              {timelineCopy.discardAndLeave}
            </Button>
          </>
        }
      >
        <p>{timelineCopy.leaveDetail}</p>
      </Dialog>
    </>
  );
}
