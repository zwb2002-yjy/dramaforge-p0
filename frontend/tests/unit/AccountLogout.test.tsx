import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  RouterProvider,
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
} from "@tanstack/react-router";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { queryKeys } from "../../src/lib/queryKeys";
import { AccountSettingsPage } from "../../src/routes/settings-page";
import { ApiError, fetchHealth } from "../../src/lib/api";
import { setSelectedWorkspaceId } from "../../src/lib/navigationPreferences";
import { fetchCurrentUser, logoutUser } from "../../src/features/access/api";

vi.mock("../../src/lib/api", async (original) => ({
  ...(await original<typeof import("../../src/lib/api")>()),
  fetchCurrentUser: vi.fn(),
  fetchHealth: vi.fn(),
  logoutUser: vi.fn(),
  // The account page also mounts the recovery panel; it hides itself when the
  // owner-only query is not available.
  apiGet: vi.fn(() => Promise.reject(new Error("no recovery access"))),
  apiSend: vi.fn(),
  fetchCsrf: vi.fn(),
}));

vi.mock("../../src/lib/navigationPreferences", async (original) => ({
  ...(await original<typeof import("../../src/lib/navigationPreferences")>()),
  getSelectedWorkspaceId: vi.fn(() => "workspace-1"),
  setSelectedWorkspaceId: vi.fn(),
}));

afterEach(() => vi.clearAllMocks());

function renderAccountSettings(
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
) {
  const rootRoute = createRootRoute();
  const accountRoute = createRoute({
    getParentRoute: () => rootRoute,
    path: "/settings/account",
    component: AccountSettingsPage,
  });
  const router = createRouter({
    routeTree: rootRoute.addChildren([accountRoute]),
    history: createMemoryHistory({ initialEntries: ["/settings/account"] }),
  });
  render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

describe("Account settings logout", () => {
  it("clears the session and the remembered workspace on explicit logout", async () => {
    vi.mocked(fetchCurrentUser).mockResolvedValue({
      id: "user-1",
      email: "owner@example.com",
      display_name: "Owner",
      created_at: "2026-01-01T00:00:00Z",
    } as never);
    vi.mocked(fetchHealth).mockResolvedValue({ status: "ok", env: "test", version: "1" } as never);
    vi.mocked(logoutUser).mockResolvedValue(undefined);

    renderAccountSettings();

    expect(await screen.findByText("owner@example.com")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("logout-button"));

    await waitFor(() => expect(logoutUser).toHaveBeenCalledTimes(1));
    expect(setSelectedWorkspaceId).toHaveBeenCalledWith(null);
  });
});

it("distinguishes a failed account read from a logged-out session", async () => {
  vi.mocked(fetchCurrentUser).mockRejectedValue(new ApiError("服务暂时不可用", 503, "unavailable"));
  renderAccountSettings();
  expect(await screen.findByRole("alert")).toHaveTextContent("无法读取账号");
  expect(screen.queryByText("未登录。", { exact: false })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "重试" })).toBeEnabled();
});

it("does not display stale identity after the session expires", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(queryKeys.auth.currentUser(), {
    id: "stale-user",
    email: "stale@example.com",
    display_name: "Stale",
  });
  vi.mocked(fetchCurrentUser).mockRejectedValue(new ApiError("登录已过期", 401, "unauthorized"));
  const router = renderAccountSettings(client);
  expect(await screen.findByText("未登录。", { exact: false })).toBeInTheDocument();
  expect(screen.queryByText("stale@example.com")).not.toBeInTheDocument();
  expect(screen.queryByTestId("logout-button")).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("link", { name: "前往登录" }));
  await waitFor(() => expect(router.state.location.pathname).toBe("/"));
});

vi.mock("../../src/features/access/api", () => ({
  fetchCurrentUser: vi.fn(),
  logoutUser: vi.fn(),
}));
