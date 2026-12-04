import { createRoute } from "@tanstack/react-router";

import { LibraryWorkspace } from "../features/knowledge/LibraryWorkspace";
import { projectRoute } from "./projects.$projectId";

export const projectFilesRoute = createRoute({
  getParentRoute: () => projectRoute,
  path: "/files",
  component: ProjectFilesRoute,
});

function ProjectFilesRoute() {
  const { projectId } = projectFilesRoute.useParams();
  return <LibraryWorkspace scope="project" projectId={projectId} />;
}
