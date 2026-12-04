import { createRoute } from "@tanstack/react-router";

import { reviewOriginSearch, reviewTargetSearch } from "../features/review/reviewTarget";
import { LazyReviewWorkspace } from "./pages";
import { projectRoute } from "./projects.$projectId";

export const projectReviewRoute = createRoute({
  getParentRoute: () => projectRoute,
  path: "/review",
  component: ReviewPage,
  validateSearch: (search: Record<string, unknown>) => ({
    ...reviewTargetSearch(search),
    ...reviewOriginSearch(search),
  }),
});

function ReviewPage() {
  const { projectId } = projectReviewRoute.useParams();
  const search = projectReviewRoute.useSearch();
  return (
    <LazyReviewWorkspace
      projectId={projectId}
      targetSearch={reviewTargetSearch(search)}
      origin={reviewOriginSearch(search)}
    />
  );
}
