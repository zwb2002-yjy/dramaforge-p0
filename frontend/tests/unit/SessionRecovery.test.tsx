import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { SessionRecovery } from "../../src/components/SessionRecovery";
import { apiGet, apiSend } from "../../src/lib/api";
import { queryKeys } from "../../src/lib/queryKeys";

const owner = { id: "owner-1", email: "owner@example.test" };

function mount(signedIn: boolean) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  if (signedIn) client.setQueryData(queryKeys.auth.currentUser(), owner);
  const view = render(
    <QueryClientProvider client={client}>
      <SessionRecovery live={<span>状态订阅</span>}>
        <textarea aria-label="工作区草稿" />
      </SessionRecovery>
    </QueryClientProvider>,
  );
  return { client, unmount: view.unmount };
}

afterEach(() => {
  window.history.replaceState({}, "", "/");
  vi.restoreAllMocks();
});

it("renews the same Owner session, retains the mounted draft and never replays the failed command", async () => {
  window.history.replaceState({}, "", "/projects/p1/script");
  let logins = 0;
  let writes = 0;
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const path = String(input);
    if (path.endsWith("/csrf")) return Response.json({ csrf_token: "test" });
    if (path.endsWith("/login")) {
      expect(init?.headers).toMatchObject({ "X-CSRF-Token": "test" });
      return ++logins === 1
        ? Response.json({ code: "UNAUTHORIZED" }, { status: 401 })
        : Response.json(owner);
    }
    expect(init?.method).toBe("PATCH");
    writes++;
    return Response.json({ code: "UNAUTHORIZED" }, { status: 401 });
  });
  const { client } = mount(true);
  expect(screen.queryByRole("main", { name: "恢复登录" })).not.toBeInTheDocument();
  const reads = vi.spyOn(client, "invalidateQueries");
  const draft = screen.getByRole("textbox", { name: "工作区草稿" });
  fireEvent.change(draft, { target: { value: "尚未保存的场景" } });
  await act(async () => {
    await expect(apiSend("PATCH", "/api/v1/projects/p1", {})).rejects.toMatchObject({
      status: 401,
    });
  });
  expect(screen.getByRole("main", { name: "恢复登录" })).toBeVisible();
  expect(screen.getByRole("heading", { name: "登录已过期" })).toBeVisible();
  expect(draft).not.toBeVisible();
  expect(screen.queryByText("状态订阅")).not.toBeInTheDocument();
  // styles/index.css hides body-level portals only through this class, and jsdom
  // applies no stylesheets: the class is the smallest checkable part of that contract.
  expect(document.body).toHaveClass("df-session-recovery-active");
  expect(screen.getByLabelText("邮箱")).toHaveValue(owner.email);
  const submit = screen.getByRole("button", { name: "重新登录" });
  expect(submit).toBeDisabled();
  fireEvent.change(screen.getByLabelText("密码"), { target: { value: "test-password" } });
  expect(submit).toBeEnabled();
  fireEvent.click(submit);
  expect(await screen.findByRole("alert")).toHaveTextContent("登录失败");
  expect(screen.getByRole("heading", { name: "登录已过期" })).toBeVisible();
  expect(draft).not.toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "重新登录" }));
  await waitFor(() => expect(draft).toBeVisible());
  expect(screen.queryByRole("main", { name: "恢复登录" })).not.toBeInTheDocument();
  expect(screen.getByText("状态订阅")).toBeVisible();
  expect(draft).toHaveValue("尚未保存的场景");
  expect(reads).toHaveBeenCalledWith({ type: "active" });
  expect(writes).toBe(1);
  expect(window.location.pathname).toBe("/projects/p1/script");
});

it("keeps the first-use lobby available and treats a forbidden project separately", async () => {
  const fetcher = vi.spyOn(globalThis, "fetch");
  const { unmount } = mount(false);
  expect(screen.queryByRole("main", { name: "恢复登录" })).not.toBeInTheDocument();
  await act(async () => {
    fetcher.mockResolvedValueOnce(Response.json({ code: "UNAUTHORIZED" }, { status: 401 }));
    await expect(apiGet("/api/v1/auth/me")).rejects.toMatchObject({ status: 401 });
    window.history.replaceState({}, "", "/projects/p1/script");
    fetcher.mockResolvedValueOnce(Response.json({ code: "FORBIDDEN" }, { status: 403 }));
    await expect(apiGet("/api/v1/projects/p1")).rejects.toMatchObject({ status: 403 });
  });
  expect(screen.queryByRole("main", { name: "恢复登录" })).not.toBeInTheDocument();
  expect(screen.queryByText("登录已过期")).not.toBeInTheDocument();
  await act(async () => {
    fetcher.mockResolvedValueOnce(Response.json({ code: "UNAUTHORIZED" }, { status: 401 }));
    await expect(apiGet("/api/v1/projects/p1")).rejects.toMatchObject({ status: 401 });
  });
  expect(screen.getByRole("main", { name: "恢复登录" })).toBeVisible();
  expect(screen.getByRole("heading", { name: "请登录工作台" })).toBeVisible();
  expect(screen.getByRole("link", { name: "前往首页" })).toHaveAttribute("href", "/");
  unmount();
  // Leaving the gate while recovering must release the body-portal hiding class,
  // otherwise every body-level portal stays hidden for the rest of the session.
  expect(document.body).not.toHaveClass("df-session-recovery-active");
});
