import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider, createMemoryHistory, createRouter } from "@tanstack/react-router";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useContext } from "react";

import { routeTree } from "../../src/routeTree.gen";
import { queryKeys } from "../../src/lib/queryKeys";
import {
  AttachToProjectDirector,
  StudioSelection,
} from "../../src/components/workstation/StudioSelection";
import {
  getSelectedWorkspaceId,
  setSelectedWorkspaceId,
} from "../../src/lib/navigationPreferences";

vi.mock("../../src/features/director/ProjectWorkbench", () => ({
  ProjectWorkbench: () => {
    const attachment = useContext(StudioSelection)?.attachment;
    return <section data-testid="project-workspace">{attachment?.label}</section>;
  },
}));

vi.mock("../../src/features/knowledge/LibraryWorkspace", () => ({
  LibraryWorkspace: () => {
    const send = useContext(AttachToProjectDirector);
    return (
      <section aria-label="文化知识库">
        <button
          type="button"
          disabled={!send}
          onClick={() =>
            send?.({
              label: "只属于当前项目的引用",
              part: {
                kind: "public_asset",
                public_asset_link_id: "project-link",
                publication_item_id: "library-image",
                expected_content_hash: "a".repeat(64),
                transform: { max_edge: 1024, frame_time_ms: null },
              },
            })
          }
        >
          将图片附给导演
        </button>
      </section>
    );
  },
}));

function renderApp(initialPath = "/") {
  const history = createMemoryHistory({ initialEntries: [initialPath] });
  const router = createRouter({ routeTree, history });
  const queryClient = new QueryClient();
  const result = render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return { ...result, router, queryClient };
}

function json(body: unknown): Promise<Response> {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    }),
  );
}

function mockHomeAuth(ownerInitialized: boolean) {
  vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
    const url = String(input);
    if (url.endsWith("/health")) return json({ status: "ok", db: "up" });
    if (url.endsWith("/api/v1/auth/bootstrap-status")) {
      return json({
        owner_initialized: ownerInitialized,
        registration_available: !ownerInitialized,
        public_registration_enabled: false,
      });
    }
    if (url.endsWith("/api/v1/auth/me")) {
      return Promise.resolve(
        new Response(JSON.stringify({ code: "UNAUTHORIZED", detail: "authentication required" }), {
          status: 401,
          headers: { "Content-Type": "application/json" },
        }),
      );
    }
    return json({});
  });
}

function mockAuthenticatedHome(projectCount = 1, sessionValid = () => true, hasContent = false) {
  vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
    const url = String(input);
    if (!sessionValid() && url.includes("/api/v1/projects/")) {
      return Promise.resolve(Response.json({ code: "UNAUTHORIZED" }, { status: 401 }));
    }
    if (url.includes("/execution-models/preflight?")) return json({ stages: [] });
    if (url.endsWith("/health")) return json({ status: "ok", db: "up" });
    if (url.endsWith("/api/v1/auth/bootstrap-status")) {
      return json({ owner_initialized: true, registration_available: false });
    }
    if (url.endsWith("/api/v1/auth/me")) {
      return json({ id: "owner-1", display_name: "创作者", email: "owner@example.com" });
    }
    if (url.endsWith("/api/v1/workspaces")) {
      return json([{ id: "workspace-1", name: "个人创作空间" }]);
    }
    if (
      url.endsWith("/model-profiles") ||
      url.endsWith("/api/v1/models") ||
      url.endsWith("/provider-connections") ||
      url.endsWith("/provider-plugins") ||
      url.endsWith("/provider-bindings") ||
      url.endsWith("/model-bindings/effective") ||
      url.endsWith("/model-slots")
    )
      return json([]);
    if (url.includes("/api/v1/workspaces/workspace-1/projects")) {
      return json(
        Array.from({ length: projectCount }, (_, index) => ({
          id: `project-${index + 1}`,
          workspace_id: "workspace-1",
          name: index === 0 ? "乌镇宣传片" : `项目 ${index + 1}`,
          stage: "planning",
          aspect_ratio: "16:9",
        })),
      );
    }
    if (url.endsWith("/api/v1/projects/project-1/workspace-state")) {
      return json({ state: {} });
    }
    if (
      url.endsWith("/api/v1/projects/project-1/scenes") ||
      url.endsWith("/api/v1/projects/project-1/shots")
    )
      return json([]);
    if (url.endsWith("/opencut-manifest")) return json({ tracks: [], shots: [] });
    if (url.endsWith("/script"))
      return json({ document: null, episodes: hasContent ? [{ episode_number: 1 }] : [] });
    if (url.endsWith("/assets"))
      return json(hasContent ? [{ id: "image-1", status: "draft" }] : []);
    if (url.includes("/production-history/runs?")) return json({ items: [], next_cursor: null });
    if (url.endsWith("/scenes/scene-1/workspace"))
      return json({
        scene: { id: "scene-1", location_name: "街口", design_state: {} },
        shots: [],
        references: {},
        candidates: {},
        trace: {},
      });
    if (url.endsWith("/api/v1/projects/project-1")) {
      return json({
        id: "project-1",
        workspace_id: "workspace-1",
        name: "乌镇宣传片",
        stage: "planning",
        aspect_ratio: "16:9",
        target_platform: "web",
        provider_dispatch_frozen: false,
        version: 1,
        creative_profile: {
          id: "profile-1",
          project_id: "project-1",
          selected_genre: null,
          selected_style_ids: [],
          selected_skill_ids: [],
          selected_shot_language: null,
          asset_slot_requirements: {},
          strategy_snapshot: {},
          version: 1,
        },
      });
    }
    return json({});
  });
}

afterEach(() => vi.restoreAllMocks());
beforeEach(() => {
  Object.defineProperty(window, "innerWidth", { configurable: true, value: 1440 });
  window.sessionStorage.clear();
  window.localStorage.clear();
});

describe("Workstation shell", () => {
  it("keeps the project lobby, institution library and settings reachable", async () => {
    mockAuthenticatedHome();
    renderApp();
    expect(await screen.findByTestId("workstation-shell")).toHaveAttribute(
      "data-primary-section",
      "projects",
    );
    const navigation = screen.getByRole("navigation", { name: "全局导航" });
    expect(within(navigation).getAllByRole("link")).toHaveLength(2);
    expect(within(navigation).getByRole("link", { name: "项目大厅" })).toHaveAttribute("href", "/");
    expect(within(navigation).getByRole("link", { name: "文化知识库" })).toHaveAttribute(
      "href",
      "/knowledge",
    );
    expect(screen.getByRole("button", { name: "设置" })).toBeEnabled();
  });

  it("opens account settings on the project route and retains its current scope when closed", async () => {
    mockAuthenticatedHome();
    const { router } = renderApp("/projects/project-1?sceneId=scene-1&shotId=shot-1");
    await screen.findByTestId("project-workspace");
    const trigger = screen.getByRole("button", { name: "设置" });
    fireEvent.click(trigger);
    const drawer = await screen.findByTestId("global-settings-drawer");
    await within(drawer).findByTestId("account-settings-page");
    expect(router.state.location.pathname).toBe("/projects/project-1");
    expect(router.state.location.search).toMatchObject({
      settings: "account",
      sceneId: "scene-1",
      shotId: "shot-1",
    });
    fireEvent.click(within(drawer).getByRole("button", { name: "关闭" }));
    await waitFor(() => expect(router.state.location.search).not.toHaveProperty("settings"));
    expect(router.state.location.search).toMatchObject({ sceneId: "scene-1", shotId: "shot-1" });
    expect(screen.getByRole("button", { name: "设置" })).toBe(trigger);
  });

  it("resolves the owned workspace before mounting project children", async () => {
    mockAuthenticatedHome();
    const fetchMock = vi.mocked(globalThis.fetch);
    const original = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation((input, options) => {
      if (
        String(input).endsWith("/api/v1/projects/project-1") &&
        new Headers(options?.headers).get("X-Workspace-Id") === "previous-space"
      ) {
        return Promise.resolve(Response.json({ detail: "项目不在此空间" }, { status: 404 }));
      }
      return original(input, options);
    });
    setSelectedWorkspaceId("previous-space");
    renderApp("/projects/project-1");
    await screen.findByTestId("project-workspace");
    expect(getSelectedWorkspaceId()).toBe("workspace-1");
  });

  it("keeps the mounted project intact when authentication renews", async () => {
    let sessionValid = true;
    mockAuthenticatedHome(1, () => sessionValid);
    const { queryClient } = renderApp("/projects/project-1");
    const workbench = await screen.findByTestId("project-workspace");
    sessionValid = false;
    await act(() =>
      queryClient.invalidateQueries({ queryKey: queryKeys.project.workspaceContext("project-1") }),
    );
    expect(screen.getByTestId("project-workspace")).toBe(workbench);
  });

  it("shows a blank login form after the single Owner is initialized", async () => {
    mockHomeAuth(true);
    renderApp("/");
    expect(await screen.findByRole("button", { name: "登录" })).toBeVisible();
    expect(screen.getByLabelText("邮箱")).toHaveValue("");
    expect(screen.getByLabelText("密码")).toHaveValue("");
  });

  it("shows first Owner registration on a clean instance", async () => {
    mockHomeAuth(false);
    renderApp("/");
    expect(await screen.findByRole("button", { name: "初始化 Owner" })).toBeVisible();
  });

  it("keeps global models separate from project model preferences", async () => {
    mockAuthenticatedHome();
    const { router } = renderApp("/?settings=models");
    expect(await screen.findByTestId("model-settings-page")).toBeVisible();
    expect(screen.queryByRole("button", { name: "当前项目模型" })).not.toBeInTheDocument();
    await act(async () => {
      void router.navigate({
        to: "/projects/$projectId",
        params: { projectId: "project-1" },
        search: { settings: "models", settingsProject: true },
      });
    });
    expect(await screen.findByTestId("project-settings-page")).toBeVisible();
    expect(screen.queryByTestId("model-settings-page")).not.toBeInTheDocument();
  });

  it("carries an explicit library attachment only to the verified project", async () => {
    mockAuthenticatedHome();
    const fetchMock = vi.mocked(globalThis.fetch);
    const original = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation((input, options) => {
      if (String(input).endsWith("/api/v1/projects/project-2")) {
        return json({ id: "project-2", name: "其他项目", workspace_id: "workspace-1" });
      }
      return original(input, options);
    });
    setSelectedWorkspaceId("workspace-1");
    const { router } = renderApp("/knowledge?project=project-1");
    const attach = await screen.findByRole("button", { name: "将图片附给导演" });
    await waitFor(() => expect(attach).toBeEnabled());
    fireEvent.click(attach);
    expect(await screen.findByTestId("project-workspace")).toHaveTextContent(
      "只属于当前项目的引用",
    );
    expect(router.state.location.search).toMatchObject({ focus: "director" });

    await act(async () => {
      void router.navigate({ to: "/projects/$projectId", params: { projectId: "project-2" } });
    });
    await waitFor(() => expect(router.state.location.pathname).toBe("/projects/project-2"));
    expect(await screen.findByTestId("project-workspace")).not.toHaveTextContent(
      "只属于当前项目的引用",
    );
  });
});
