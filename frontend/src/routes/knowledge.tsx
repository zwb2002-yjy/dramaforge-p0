import { createRoute } from "@tanstack/react-router";

import { LibraryWorkspace } from "../features/knowledge/LibraryWorkspace";
import { rootRoute } from "./__root";

export const knowledgeRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/knowledge",
  validateSearch: (search: Record<string, unknown>): { project?: string } => ({
    project: typeof search.project === "string" ? search.project : undefined,
  }),
  component: InstitutionLibrary,
});

function InstitutionLibrary() {
  const { project } = knowledgeRoute.useSearch();
  return <LibraryWorkspace scope="institution" projectId={project} />;
}
