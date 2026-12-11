import { expect, test, type Page } from "@playwright/test";
import { installProfessionalMock, PROJECT_ID, WORKSPACE_ID } from "./professional-mocks";

async function setup(page: Page) {
  const state = await installProfessionalMock(page);
  const writes: Array<{ path: string; body: Record<string, unknown> }> = [];
  const errors: string[] = [];
  let loggedIn = true;
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (
      path.startsWith("/api/") &&
      !["GET", "HEAD", "OPTIONS"].includes(request.method()) &&
      !path.endsWith("/workspace-state") &&
      // Resolving a shot's saved references is a read-only POST.
      !path.endsWith("/references/resolve")
    )
      writes.push({ path, body: request.postDataJSON() });
  });
  await page.route("**/api/v1/auth/me", (route) =>
    route.fulfill(
      loggedIn
        ? { json: { id: "owner", display_name: "创作者", email: "owner@example.com" } }
        : { status: 401, json: { detail: "authentication required" } },
    ),
  );
  await page.route("**/api/v1/auth/bootstrap-status", (route) =>
    route.fulfill({ json: { owner_initialized: true, registration_available: false } }),
  );
  await page.route("**/api/v1/auth/logout", (route) => {
    loggedIn = false;
    return route.fulfill({ json: {} });
  });
  await page.route("**/api/v1/workspaces", (route) =>
    route.fulfill({ json: [{ id: WORKSPACE_ID, name: "创作空间" }] }),
  );
  await page.route(`**/api/v1/workspaces/${WORKSPACE_ID}/projects`, (route) =>
    route.fulfill({
      json: [
        {
          id: PROJECT_ID,
          workspace_id: WORKSPACE_ID,
          name: "测试作品",
          stage: "production",
          aspect_ratio: "9:16",
          version: 1,
        },
      ],
    }),
  );
  return { state, writes, errors };
}

test("project deletion needs confirmation, cancellation never deletes, and success refreshes the lobby", async ({
  page,
}) => {
  const { errors } = await setup(page);
  let removed = false;
  const deletes: string[] = [];
  await page.route(`**/api/v1/workspaces/${WORKSPACE_ID}/projects`, (route) =>
    route.fulfill({
      json: removed
        ? []
        : [
            {
              id: PROJECT_ID,
              workspace_id: WORKSPACE_ID,
              name: "测试作品",
              aspect_ratio: "9:16",
              stage: "draft",
              version: 1,
            },
          ],
    }),
  );
  await page.route(
    new RegExp(`/api/v1/projects/${PROJECT_ID}\\?expected_version=1$`),
    async (route) => {
      expect(route.request().method()).toBe("DELETE");
      deletes.push(route.request().url());
      removed = true;
      await route.fulfill({ status: 204 });
    },
  );
  await page.goto("/");
  const card = page.getByRole("article", { name: "测试作品" });
  await card.getByLabel("更多操作 测试作品").click();
  await page.getByRole("menuitem", { name: "删除项目" }).click();
  const dialog = page.getByTestId("project-delete-dialog");
  await expect(page.getByRole("dialog")).toHaveAccessibleName("删除项目「测试作品」？");
  expect(deletes).toHaveLength(0);
  await dialog.getByRole("button", { name: "取消", exact: true }).click();
  await expect(card).toBeVisible();
  await expect(card.getByLabel("更多操作 测试作品")).toBeFocused();
  expect(deletes).toHaveLength(0);
  await card.getByLabel("更多操作 测试作品").click();
  await page.getByRole("menuitem", { name: "删除项目" }).click();
  await dialog.getByRole("button", { name: "确认删除", exact: true }).click();
  await expect(card).toHaveCount(0);
  await expect(dialog).toHaveCount(0);
  expect(deletes).toHaveLength(1);
  expect(errors).toEqual([]);
});

test("create=false is normalized without logging out; only explicit logout changes the session", async ({
  page,
}) => {
  const { writes, errors } = await setup(page);
  await page.goto("/?create=false");
  await expect(page).toHaveURL("/");
  await expect(page.getByRole("list", { name: "项目列表" })).toBeVisible();
  await expect(page.getByRole("region", { name: "新建项目" })).not.toBeVisible();
  expect(writes).toEqual([]);
  await page.goto("/?settings=models");
  await expect(page).toHaveURL("/?settings=models");
  await expect(page.getByRole("heading", { name: "模型设置", exact: true })).toBeVisible();
  expect(writes).toEqual([]);
  await page.goto("/?settings=account");
  await expect(page.getByText("owner@example.com")).toBeVisible();
  await page.getByRole("button", { name: "退出登录", exact: true }).click();
  await expect(page.getByRole("button", { name: "登录", exact: true })).toBeVisible();
  await expect(page.getByTestId("global-settings-drawer")).toBeHidden();
  expect(writes.map((write) => write.path)).toEqual(["/api/v1/auth/logout"]);
  expect(errors).toEqual([]);
});

test("project model fields fit a narrow window without overlapping or overflowing", async ({
  page,
}) => {
  const { writes, errors } = await setup(page);
  const slots = ["planning.brief", "planning.script", "planning.storyboard"];
  await page.route("**/api/v1/model-slots", (route) =>
    route.fulfill({
      json: slots.map((id) => ({
        id,
        display_name: id,
        capabilities: ["text.generate"],
        p0_scope: true,
      })),
    }),
  );
  await page.setViewportSize({ width: 600, height: 730 });
  await page.goto(`/projects/${PROJECT_ID}?settings=models&settingsProject=true`);
  // Project media defaults are visible before optional language settings.
  const controls = page.getByTestId("model-profile-settings").getByRole("combobox");
  await expect(controls).toHaveCount(3);
  for (const name of ["图片默认", "视频默认", "语音默认"]) {
    await expect(page.getByRole("combobox", { name, exact: true })).toBeVisible();
  }
  await expect(page.getByRole("button", { name: "语言模型", exact: true })).toBeVisible();
  const bounds = await controls.evaluateAll((elements) =>
    elements.map((element) => {
      const parent = element.closest(".ant-form-item")!.getBoundingClientRect();
      const box = element.closest(".ant-select")!.getBoundingClientRect();
      return {
        left: box.left,
        right: box.right,
        top: box.top,
        bottom: box.bottom,
        parentLeft: parent.left,
        parentRight: parent.right,
      };
    }),
  );
  for (const box of bounds) {
    expect(box.left).toBeGreaterThanOrEqual(box.parentLeft);
    expect(box.right).toBeLessThanOrEqual(box.parentRight);
    expect(box.right).toBeLessThanOrEqual(600);
  }
  for (let i = 0; i < bounds.length; i++)
    for (let j = i + 1; j < bounds.length; j++) {
      const a = bounds[i],
        b = bounds[j];
      expect(a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top).toBe(
        true,
      );
    }
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(writes).toEqual([]);
  expect(errors).toEqual([]);
});

test("the operations drawer reports real health and provides an offline backup entry without writing", async ({
  page,
}) => {
  const { writes } = await setup(page);
  await page.route("**/health", (route) =>
    route.fulfill({
      json: { status: "ok", db: "up", version: "1.0", env: "test" },
    }),
  );
  await page.goto("/?settings=operations");
  const drawer = page.getByTestId("global-settings-drawer");
  await expect(drawer.getByText("服务就绪", { exact: true })).toBeVisible();
  await expect(drawer.getByRole("heading", { name: "离线备份与恢复" })).toBeVisible();
  await expect(drawer.getByText(/python scripts\/maintenance_cold_backup.py/)).toBeVisible();
  await page.route("**/health", (route) =>
    route.fulfill({ status: 503, json: { detail: "offline" } }),
  );
  await drawer.getByRole("button", { name: "刷新状态", exact: true }).click();
  await expect(drawer.getByText("服务未就绪", { exact: true })).toBeVisible();
  expect(writes).toEqual([]);
});

test("the removed settings and project child URLs do not resolve to legacy views", async ({
  page,
}) => {
  await setup(page);
  for (const path of ["/settings/models", `/projects/${PROJECT_ID}/script`]) {
    await page.goto(path);
    await expect(page.getByRole("heading", { name: "找不到这个页面" })).toBeVisible();
    await expect(page.getByTestId("global-settings-drawer")).toBeHidden();
  }
});
