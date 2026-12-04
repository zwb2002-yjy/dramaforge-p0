import { createRoute } from "@tanstack/react-router";
import { useQuery } from "@tanstack/react-query";

import { fetchProject } from "../features/project/api";
import { queryKeys } from "../lib/queryKeys";
import { LazyScriptWorkspace } from "./pages";
import { projectRoute } from "./projects.$projectId";

export const projectScriptRoute = createRoute({
  getParentRoute: () => projectRoute,
  path: "/script",
  component: ScriptPage,
});

function ScriptPage() {
  const { projectId } = projectScriptRoute.useParams();
  const navigate = projectScriptRoute.useNavigate();
  const project = useQuery({
    queryKey: queryKeys.project.detail(projectId),
    queryFn: () => fetchProject(projectId),
    staleTime: 30_000,
    retry: false,
  });
  return (
    <LazyScriptWorkspace
      key={projectId}
      projectId={projectId}
      project={project.data}
      onOpenScene={(sceneId) =>
        void navigate({
          to: "/projects/$projectId/scenes/$sceneId",
          params: { projectId, sceneId },
          search: { shotId: undefined, tool: undefined },
        })
      }
    />
  );
}
