import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider, createMemoryHistory, createRouter } from "@tanstack/react-router";
import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { routeTree } from "../../src/routeTree.gen";
import { queryKeys } from "../../src/lib/queryKeys";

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
    if (url.includes("/projects/project-1")) return json({ id: "project-1", name: "作品" });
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

it("waits for an expired recovery cache read and keeps the overview available, then recovers only on request", async () => {
  const fetchMock = mockFetch();
  const baseFetch = fetchMock.getMockImplementation()!;
  let failRead!: () => void;
  const failedRead = new Promise<Response>((resolve) => {
    failRead = () =>
      resolve(new Response(JSON.stringify({ detail: "restore failed" }), { status: 500 }));
  });
  fetchMock.mockImplementation((input, init) => {
    if (String(input).endsWith("/workspace-state") && init?.method !== "PATCH") {
      return failedRead;
    }
    return baseFetch(input, init);
  });
  const router = renderAt("/projects/project-1", (client) =>
    client.setQueryData(
      queryKeys.workspace.state("project-1"),
      { state: { last_view: "production" } },
      { updatedAt: Date.now() - 31_000 },
    ),
  );
  await screen.findByRole("region", { name: "项目概览" });
  expect(screen.queryByRole("link", { name: "继续上次工作" })).not.toBeInTheDocument();
  failRead();
  expect(await screen.findByText("无法读取上次位置", { exact: true })).toBeInTheDocument();
  fetchMock.mockImplementation(baseFetch);
  fireEvent.click(screen.getByRole("button", { name: "重试读取上次位置" }));
  expect(await screen.findByRole("link", { name: "继续上次工作" })).toHaveAttribute(
    "href",
    "/projects/project-1/production",
  );
  expect(router.state.location.pathname).toBe("/projects/project-1");
});

/**
 * Regression guard for the permanent L1 entries: leaving a Project route for
 * Settings must not be replaced by the Project's last-view restoration, which
 * used to fire while the outgoing route was still mounted.
 */
it("keeps the Settings entry reachable from a Project route", async () => {
  mockFetch();
  const router = renderAt("/projects/project-1/production");
  await screen.findByTestId("production-mode");

  fireEvent.click(screen.getByRole("link", { name: "平台设置" }));

  await vi.waitFor(() => expect(router.state.location.pathname).toBe("/settings/models"));
  expect(await screen.findByTestId("model-settings-page")).toBeInTheDocument();
});

it("keeps the Project Lobby entry reachable from a Project route", async () => {
  mockFetch();
  const router = renderAt("/projects/project-1/production");
  await screen.findByTestId("production-mode");

  fireEvent.click(screen.getByRole("link", { name: /DramaForge 机构版/ }));

  await vi.waitFor(() => expect(router.state.location.pathname).toBe("/"));
});

it("opens the overview and resumes the saved view only when selected", async () => {
  mockFetch();
  const router = renderAt("/projects/project-1");
  const resume = await screen.findByRole("link", { name: "继续上次工作" });
  expect(router.state.location.pathname).toBe("/projects/project-1");
  expect(resume).toHaveAttribute("href", "/projects/project-1/production");
  fireEvent.click(resume);
  await screen.findByTestId("production-mode");
  expect(router.state.location.pathname).toBe("/projects/project-1/production");
});

it("returns to the overview without remounting and offers the most recently visited view", async () => {
  mockFetch();
  const router = renderAt("/projects/project-1/script");
  await screen.findByTestId("project-script-page");
  await router.navigate({ to: "/projects/$projectId", params: { projectId: "project-1" } });
  const resume = await screen.findByRole("link", { name: "继续上次工作" });
  expect(router.state.location.pathname).toBe("/projects/project-1");
  expect(resume).toHaveAttribute("href", "/projects/project-1/script");
});
