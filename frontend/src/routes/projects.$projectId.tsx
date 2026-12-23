import { createRoute } from "@tanstack/react-router";
import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { ProjectWorkbench } from "../features/director/ProjectWorkbench";
import { fetchProject } from "../features/project/api";
import { fetchEditSession } from "../features/editing/api";
import { fetchScenes } from "../features/scenes/api";
import { fetchProjectShots } from "../features/shots/api";
import { queryKeys } from "../lib/queryKeys";
import { ApiError } from "../lib/api";
import {
  projectWorkspaceHref,
  readProjectSearch,
  type NavigateProject,
} from "../lib/workspaceRoutes";
import { getRememberedProjectPath, rememberProjectPath } from "../lib/navigationPreferences";
import { Alert, Button } from "../components/ui";
import { rootRoute } from "./__root";

export const projectRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/projects/$projectId",
  validateSearch: readProjectSearch,
  component: ProjectPage,
});

function ProjectPage() {
  const { projectId } = projectRoute.useParams();
  const search = projectRoute.useSearch();
  const navigate = projectRoute.useNavigate();
  const [resumeError, setResumeError] = useState<string | null>(null);
  const [resuming, setResuming] = useState(false);
  const project = useQuery({
    queryKey: queryKeys.project.detail(projectId),
    queryFn: () => fetchProject(projectId),
    staleTime: 30_000,
    retry: false,
  });
  useEffect(() => {
    if (project.isSuccess) {
      rememberProjectPath(projectId, projectWorkspaceHref(projectId, readProjectSearch(search)));
    }
  }, [projectId, project.isSuccess, search]);
  const onNavigate: NavigateProject = (next, options) => {
    void navigate({ search: (before) => ({ ...before, ...next }), replace: options?.replace });
  };

  const remembered = Object.keys(search).length === 0 ? getRememberedProjectPath(projectId) : null;
  async function resume(path: string) {
    setResumeError(null);
    setResuming(true);
    const target = readProjectSearch(
      Object.fromEntries(new URLSearchParams(path.split("?", 2)[1])),
    );
    try {
      const [session, scenes, shots] = await Promise.all([
        target.sessionId ? fetchEditSession(projectId, target.sessionId) : undefined,
        target.sceneId ? fetchScenes(projectId) : undefined,
        target.shotId ? fetchProjectShots(projectId) : undefined,
      ]);
      if (
        (target.sceneId && !scenes?.some((scene) => scene.id === target.sceneId)) ||
        (target.shotId &&
          !shots?.some(
            (shot) =>
              shot.id === target.shotId && (!target.sceneId || shot.scene_id === target.sceneId),
          )) ||
        (target.clipId && !hasEditClip(session?.timeline?.clips, target.clipId))
      ) {
        throw new Error("上次工作位置已不可用。");
      }
      await navigate({ search: target });
    } catch {
      setResumeError("无法恢复上次工作位置，可从当前工作台重新选择。");
    } finally {
      setResuming(false);
    }
  }

  const renewing =
    project.error instanceof ApiError &&
    project.error.code === "UNAUTHORIZED" &&
    project.data?.id === projectId;
  if (project.isError && !renewing) {
    return (
      <Alert
        type="error"
        title="无法读取项目"
        description={project.error.message}
        action={<Button onClick={() => void project.refetch()}>重试</Button>}
      />
    );
  }
  if (!project.data)
    return (
      <p className="df-page" role="status">
        正在读取项目…
      </p>
    );
  return (
    <>
      {resumeError && <p role="alert">{resumeError}</p>}
      <ProjectWorkbench
        key={projectId}
        project={project.data}
        search={search}
        onNavigate={onNavigate}
        onResume={remembered && !resuming ? () => void resume(remembered) : undefined}
      />
    </>
  );
}

function hasEditClip(clips: unknown, id: string): boolean {
  return (
    Array.isArray(clips) &&
    clips.some(
      (clip: unknown) =>
        typeof clip === "object" && clip !== null && "id" in clip && clip.id === id,
    )
  );
}
