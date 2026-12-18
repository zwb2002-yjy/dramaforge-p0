import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider, createMemoryHistory, createRouter } from "@tanstack/react-router";
import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { routeTree } from "../../src/routeTree.gen";
import { getRememberedProjectPath } from "../../src/lib/navigationPreferences";

vi.mock("../../src/features/director/ProjectWorkbench", () => ({
  ProjectWorkbench: () => <section data-testid="project-workspace" />,
}));

function json(body: unknown): Promise<Response> {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    }),
  );
}

function mockFetch() {
  return vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
    const url = String(input);
    if (url.endsWith("/health")) return json({ status: "ok", db: "up" });
    if (url.endsWith("/api/v1/auth/me")) {
      return json({ id: "owner-1", display_name: "创作者", email: "owner@example.com" });
    }
    if (url.endsWith("/api/v1/workspaces")) return json([{ id: "workspace-1", name: "空间" }]);
    if (url.endsWith("/api/v1/workspaces/workspace-1/projects")) {
      return json([
        {
          id: "project-1",
          workspace_id: "workspace-1",
          name: "作品",
          stage: "planning",
          aspect_ratio: "16:9",
        },
      ]);
    }
    if (/\/(provider-plugins|provider-connections|model-profiles|projects)$/.test(url))
      return json([]);
    if (url.includes("/workspace-state")) return json({ state: { last_view: "production" } });
    if (url.endsWith("/shots")) return json([]);
    if (url.endsWith("/opencut-manifest")) return json({ tracks: [] });
    if (url.includes("/projects/project-1"))
      return json({
        id: "project-1",
        name: "作品",
        workspace_id: "workspace-1",
        aspect_ratio: "16:9",
      });
    return json({});
  });
}

function renderAt(path: string, prepareClient?: (client: QueryClient) => void) {
  const history = createMemoryHistory({ initialEntries: [path] });
  const router = createRouter({ routeTree, history });
  const queryClient = new QueryClient();
  prepareClient?.(queryClient);
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

beforeEach(() => {
  window.localStorage.clear();
  window.sessionStorage.clear();
});
afterEach(() => vi.restoreAllMocks());

it("remembers the canonical project location and excludes the settings drawer", async () => {
  mockFetch();
  renderAt("/projects/project-1?sceneId=scene-1&shotId=shot-1&settings=account");
  await screen.findByTestId("project-workspace");
  await vi.waitFor(() =>
    expect(getRememberedProjectPath("project-1")).toBe(
      "/projects/project-1?sceneId=scene-1&shotId=shot-1",
    ),
  );
});

it("keeps an explicit lobby navigation independent of a pending project transition", async () => {
  const fetchMock = mockFetch();
  const original = fetchMock.getMockImplementation()!;
  let finishRead!: () => void;
  let beginRead!: () => void;
  const requestStarted = new Promise<void>((resolve) => {
    beginRead = resolve;
  });
  const response = new Promise<Response>((resolve) => {
    finishRead = () =>
      resolve(Response.json({ id: "project-1", name: "作品", workspace_id: "workspace-1" }));
  });
  fetchMock.mockImplementation((input, init) => {
    if (String(input).endsWith("/api/v1/projects/project-1")) {
      beginRead();
      return response;
    }
    return original(input, init);
  });
  const router = renderAt("/projects/project-1");
  await requestStarted;
  fireEvent.click(screen.getByRole("link", { name: "项目大厅" }));
  await vi.waitFor(() => expect(router.state.location.pathname).toBe("/"));
  finishRead();
  await vi.waitFor(() => expect(router.state.location.pathname).toBe("/"));
});

it("keeps the old browser URLs out of production routes", () => {
  const router = createRouter({
    routeTree,
    history: createMemoryHistory({ initialEntries: ["/"] }),
  });
  expect(Object.keys(router.routesByPath).sort()).toEqual([
    "/",
    "/knowledge",
    "/projects/$projectId",
  ]);
});
