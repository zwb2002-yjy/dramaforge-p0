import { expect, test } from "@playwright/test";

test("the project lobby loads without page errors", async ({ page }) => {
  // The smoke test validates the frontend shell only.  Answer the shell's
  // bootstrap probes locally so the E2E run never depends on a host API or
  // emits misleading Vite ECONNREFUSED noise.
  await page.route("**/health", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ status: "ok", db: "up" }),
    });
  });
  await page.route("**/api/v1/auth/bootstrap-status", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ owner_initialized: true, registration_available: false }),
    });
  });
  await page.route("**/api/v1/auth/me", async (route) => {
    await route.fulfill({
      json: { id: "smoke", email: "smoke@example.test", display_name: "馆员" },
    });
  });
  await page.route("**/api/v1/workspaces", (route) =>
    route.fulfill({
      json: [{ id: "smoke-library", name: "合成资料空间" }],
    }),
  );
  await page.route("**/api/v1/workspaces/smoke-library/projects**", (route) =>
    route.fulfill({ json: [] }),
  );
  const errors: string[] = [];
  page.on("pageerror", (err) => errors.push(String(err)));
  await page.goto("/");
  await expect(page.getByTestId("workstation-shell")).toBeVisible();
  await expect(page.getByTestId("workstation-shell")).toHaveAttribute(
    "data-primary-section",
    "projects",
  );
  await expect(page.getByRole("navigation", { name: "全局导航" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "项目大厅", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "新建项目", exact: true })).toBeVisible();
  expect(errors).toEqual([]);
});
