import { createRoute } from "@tanstack/react-router";
import { useQuery } from "@tanstack/react-query";
import { useEffect } from "react";
import { ProjectWorkbench } from "../features/director/ProjectWorkbench";
import { fetchProject } from "../features/project/api";
import { queryKeys } from "../lib/queryKeys";
import { ApiError } from "../lib/api";
import {
  projectWorkspaceHref,
  readProjectSearch,
  type NavigateProject,
} from "../lib/workspaceRoutes";
import { rememberProjectPath } from "../lib/navigationPreferences";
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
    <ProjectWorkbench
      key={projectId}
      project={project.data}
      search={search}
      onNavigate={onNavigate}
    />
  );
}
