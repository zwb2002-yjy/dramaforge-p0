import { expect, test } from "@playwright/test";
import { installProfessionalMock, PROJECT_ID } from "./professional-mocks";

test("project history recovers an expired cancellation without replay and reads the final outcome", async ({
  page,
}) => {
  test.setTimeout(60_000);
  const state = await installProfessionalMock(page);
  const owner = {
    id: "owner",
    email: "owner@example.test",
    display_name: "创作者",
    is_active: true,
  };
  let authenticated = true;
  let attempts = 0;
  let status = "running";
  let restoreStream = false;
  const path = "/api/v1/projects/" + PROJECT_ID;
  await page.route("**/api/v1/events/stream?*", (route) =>
    restoreStream
      ? route.fulfill({ contentType: "text/event-stream", body: "retry: 60000\n\n: connected\n\n" })
      : route.fulfill({ status: 503 }),
  );
  await page.route("**/api/v1/auth/me", (route) => route.fulfill({ json: owner }));
  await page.route("**/api/v1/auth/login", async (route) => {
    expect(route.request().method()).toBe("POST");
    authenticated = true;
    await route.fulfill({ json: owner });
  });
  await page.route("**" + path + "/production-history/runs?*", async (route) => {
    expect(route.request().method()).toBe("GET");
    await route.fulfill({
      json: {
        items: [
          { id: "run-one", node_key: "video", status, attempt_no: 1 },
          ...(restoreStream
            ? [{ id: "other-run", node_key: "video", status: "cached", attempt_no: 1 }]
            : []),
        ],
        next_cursor: null,
      },
    });
  });
  await page.route("**" + path + "/node-runs/run-one/cancel", async (route) => {
    attempts++;
    expect(route.request().method()).toBe("POST");
    expect(route.request().headers()["x-csrf-token"]).toBe("csrf-e2e");
    if (!authenticated) return route.fulfill({ status: 401, json: { code: "UNAUTHORIZED" } });
    status = "cancel_requested";
    await route.fulfill({
      json: { id: "run-one", status, cancellation_requested_at: new Date().toISOString() },
    });
  });
  // Visit account first, then use the normal SPA link to establish this
  // session's confirmed identity before retaining an existing project's view.
  await page.goto(
    "/settings/account?returnTo=" + encodeURIComponent("/projects/" + PROJECT_ID + "/production"),
  );
  await expect(page.getByText(owner.email, { exact: true })).toBeVisible();
  await page.getByRole("link", { name: "返回工作台" }).click();
  await page.getByRole("button", { name: "查看任务历史与媒体结果" }).click();
  await page.getByRole("button", { name: "取消任务" }).click();
  await page.getByRole("button", { name: "返回", exact: true }).click();
  expect(attempts).toBe(0);
  // A project portal opened before expiry must stay mounted but hidden during login.
  await page.evaluate(() => {
    const portal = document.createElement("aside");
    portal.dataset.testid = "existing-project-portal";
    portal.textContent = "既有项目预览";
    document.body.append(portal);
  });
  const existingPortal = page.getByTestId("existing-project-portal");
  await expect(existingPortal).toBeVisible();
  authenticated = false;
  await page.getByRole("button", { name: "取消任务" }).click();
  await page.getByRole("button", { name: "确认取消" }).click();
  const recovery = page.getByRole("main", { name: "恢复登录" });
  await expect(recovery).toBeVisible();
  await expect(recovery.getByLabel("邮箱")).toHaveValue(owner.email);
  await expect(page.getByTestId("production-history")).toBeHidden();
  await expect(existingPortal).toHaveCount(1);
  await expect(existingPortal).toBeHidden();
  await recovery.getByLabel("密码").fill("test-password");
  await recovery.getByRole("button", { name: "重新登录" }).click();
  await expect(page.getByRole("button", { name: "取消任务" })).toBeVisible();
  await expect(existingPortal).toBeVisible();
  expect(attempts).toBe(1);
  await page.getByRole("button", { name: "取消任务" }).click();
  await page.getByRole("button", { name: "确认取消" }).click();
  await expect(page.getByText("已请求取消，正在等候执行端确认。")).toBeVisible();
  status = "completed_after_cancel";
  await expect(page.getByText("取消后完成", { exact: true })).toBeVisible({ timeout: 8000 });
  await expect(page.getByText("任务在请求取消后完成，结果已保留。")).toBeVisible();
  await expect(page.getByRole("button", { name: "取消任务" })).toHaveCount(0);
  await expect(page.getByText(/制作状态连接中断/)).toBeVisible();
  restoreStream = true;
  await page.getByRole("button", { name: "重新连接" }).click();
  await expect(
    page.getByTestId("production-history").getByText("已复用", { exact: true }),
  ).toBeVisible();
  expect(attempts).toBe(2);
  expect(state.editing.requests.filter((r) => r.method === "POST")).toEqual([]);
});
