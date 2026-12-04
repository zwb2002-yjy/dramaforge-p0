import { expect, test, type Page } from "@playwright/test";
import { installProfessionalMock, PROJECT_ID, SCENE_ID, WORKSPACE_ID } from "./professional-mocks";
import { expectLibraryGeometry } from "./layoutGeometry";

async function setup(page: Page) {
  await installProfessionalMock(page);
  await page.route("**/api/v1/auth/me", (r) =>
    r.fulfill({ json: { id: "owner", email: "owner@example.com", display_name: "创作者" } }),
  );
  await page.route("**/api/v1/auth/bootstrap-status", (r) =>
    r.fulfill({ json: { owner_initialized: true } }),
  );
  await page.route("**/api/v1/workspaces", (r) =>
    r.fulfill({ json: [{ id: WORKSPACE_ID, name: "我的空间" }] }),
  );
  await page.route(`**/api/v1/workspaces/${WORKSPACE_ID}/projects`, (r) =>
    r.fulfill({
      json: [
        {
          id: PROJECT_ID,
          name: "渡口天亮 · 一个足够长的真实项目标题",
          workspace_id: WORKSPACE_ID,
          stage: "draft",
          aspect_ratio: "9:16",
        },
      ],
    }),
  );
}

const scenarios = [
  ["大厅", "/"],
  ["新建", "/?create=true"],
  ["工作空间", "/?panel=workspace"],
  ["模型设置", "/?settings=models"],
  ["账号", "/?settings=account"],
  ["项目模型", `/projects/${PROJECT_ID}?settings=models&settingsProject=true`],
  ...["script", "assets", "scenes", "production", "review", "edit"].map((v) => [
    v,
    `/projects/${PROJECT_ID}/${v}`,
  ]),
  ["场景画布", `/projects/${PROJECT_ID}?sceneId=${SCENE_ID}`],
];

async function expectEntryGeometry(page: Page, wide: boolean) {
  const sample = page.locator(".df-entry-sample");
  const entry = page.locator(".df-entry-panel");
  await expect(sample).toContainText("水乡灯影 · 作品示例");
  await expect
    .poll(() => sample.locator("img").evaluate((image: HTMLImageElement) => image.naturalWidth))
    .toBeGreaterThan(0);
  const sampleBox = (await sample.boundingBox())!;
  const entryBox = (await entry.boundingBox())!;
  if (wide) expect(sampleBox.x + sampleBox.width).toBeLessThan(entryBox.x);
  else expect(entryBox.y + entryBox.height).toBeLessThan(sampleBox.y);
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    .toBe(true);
}

for (const initialized of [true, false]) {
  test(`institution account entry keeps geometry and submits by keyboard when owner initialized is ${initialized}`, async ({
    page,
  }) => {
    await setup(page);
    const user = { id: "owner", email: "owner@example.test", display_name: "机构用户" };
    let authenticated = false;
    const submitted: unknown[] = [];
    await page.route("**/api/v1/auth/me", (route) =>
      authenticated
        ? route.fulfill({ json: user })
        : route.fulfill({ status: 401, json: { detail: "not authenticated" } }),
    );
    await page.route("**/api/v1/auth/bootstrap-status", (route) =>
      route.fulfill({
        json: {
          owner_initialized: initialized || authenticated,
          registration_available: !initialized && !authenticated,
        },
      }),
    );
    await page.route(`**/api/v1/auth/${initialized ? "login" : "register"}`, async (route) => {
      expect(route.request().method()).toBe("POST");
      submitted.push(route.request().postDataJSON());
      authenticated = true;
      await route.fulfill({ json: user });
    });
    await page.goto("/");
    const title = initialized ? "登录工作台" : "创建管理员账号";
    const email = page.getByLabel("邮箱", { exact: true });
    const password = page.getByLabel("密码", { exact: true });
    const displayName = page.getByLabel("显示名", { exact: true });
    const submit = page.getByRole("button", {
      name: initialized ? "登录" : "初始化 Owner",
      exact: true,
    });
    await expect(page.getByRole("heading", { level: 1, name: title })).toBeVisible();
    await expect(email).toBeVisible();
    await expect(password).toBeVisible();
    await expect(submit).toBeDisabled();
    for (const width of [1440, 900, 390]) {
      await page.setViewportSize({ width, height: 1000 });
      const emailBox = (await email.boundingBox())!;
      const passwordBox = (await password.boundingBox())!;
      expect(emailBox.width).toBeGreaterThan(200);
      expect(Math.abs(emailBox.width - passwordBox.width)).toBeLessThan(1);
      await expectEntryGeometry(page, width >= 800);
      await expectLibraryGeometry(page);
    }
    await email.fill(user.email);
    await page.keyboard.press("Tab");
    await expect(password).toBeFocused();
    await password.fill("test-account-password");
    if (!initialized) {
      await page.keyboard.press("Tab");
      await expect(displayName).toBeFocused();
      await displayName.fill(user.display_name);
    }
    await expect(submit).toBeEnabled();
    expect(submitted).toEqual([]);
    await page.keyboard.press("Enter");
    await expect(page.getByRole("heading", { level: 1, name: "我的项目" })).toBeVisible();
    expect(submitted).toEqual([
      {
        email: user.email,
        password: "test-account-password",
        ...(!initialized && { display_name: user.display_name }),
      },
    ]);
  });
}
for (const width of [1920, 1440, 1024, 768]) {
  test(`web workspace matrix at ${width}px`, async ({ page }) => {
    test.setTimeout(90_000);
    await setup(page);
    await page.setViewportSize({ width, height: 1000 });
    const errors: string[] = [];
    const writes: string[] = [];
    page.on("pageerror", (e) => errors.push(e.message));
    page.on("request", (r) => {
      if (
        ["POST", "PATCH", "PUT", "DELETE"].includes(r.method()) &&
        !new URL(r.url()).pathname.endsWith("/workspace-state") &&
        // Resolving a shot's saved references is a read-only POST.
        !new URL(r.url()).pathname.endsWith("/references/resolve")
      )
        writes.push(r.url());
    });
    for (const [name, url] of scenarios) {
      await test.step(name, async () => {
        await page.goto(url);
        await expect(page.locator(".df-shell-content h1").first()).toBeVisible();
        await expect
          .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
          .toBe(true);
        const projectRoute = url.startsWith("/projects/");
        const settingsRoute = url.startsWith("/settings");
        const sidebar = page.locator(".df-context-sidebar");
        const sidebarVisible = (projectRoute && width >= 800) || (settingsRoute && width >= 1100);
        if (projectRoute || settingsRoute) {
          await expect(sidebar).toBeVisible({ visible: sidebarVisible });
        } else {
          await expect(sidebar).toHaveCount(0);
        }
        const content = await page.locator(".df-shell-content").boundingBox();
        expect(content!.width).toBeGreaterThan(width * (sidebarVisible ? 0.7 : 0.85));
        if (projectRoute) {
          // One project navigation only; the in-page step map is gone.
          await expect(page.getByRole("navigation", { name: "创作流程" })).toHaveCount(0);
        }
        await expectLibraryGeometry(page);
      });
    }
    expect(errors).toEqual([]);
    expect(writes).toEqual([]);
  });
}

test("lobby, creation and workspace management are separate tasks", async ({ page }) => {
  await setup(page);
  await page.setViewportSize({ width: 746, height: 900 });
  await page.goto("/");
  await expect(page.locator(".sr-only").first()).toHaveCSS("position", "absolute");
  const card = page.locator(".df-project-card").first();
  await expect(card).toBeVisible();
  expect((await card.boundingBox())!.height).toBeLessThan(180);
  await page.getByRole("button", { name: "新建项目", exact: true }).click();
  await expect(page.getByRole("heading", { name: "新建项目", level: 1 })).toBeVisible();
  await expect(page.getByRole("heading", { name: "全部项目" })).not.toBeVisible();
  const name = page.getByRole("textbox", { name: "项目名" });
  await expect(name).toBeFocused();
  await expect(page.getByRole("combobox", { name: "作品类型" })).toBeVisible();
  await expect(page.getByRole("button", { name: "创建并进入工作台" })).toBeInViewport();
  await expectEntryGeometry(page, false);
  await page.setViewportSize({ width: 919, height: 900 });
  await expectEntryGeometry(page, true);
  await name.fill("待创建的项目");
  await page.getByRole("button", { name: "作品规格与风格（可选）" }).click();
  await expect(page.getByRole("combobox", { name: "画幅" })).toBeVisible();
  await page.getByRole("button", { name: "取消", exact: true }).press("Enter");
  await expect(page).toHaveURL("/");
  await page.getByRole("button", { name: "新建项目", exact: true }).click();
  await expect(name).toHaveValue("待创建的项目");
  await page.getByRole("button", { name: "取消", exact: true }).click();
  await page.getByRole("link", { name: "管理工作空间", exact: true }).click();
  await expect(page.getByRole("heading", { name: "工作空间", level: 1 })).toBeVisible();
  await expect(page.getByRole("textbox", { name: "新空间名" })).toBeFocused();
  await expectEntryGeometry(page, true);
  await expect(page.getByRole("heading", { name: "全部项目" })).not.toBeVisible();
});

test("navigation folds on resize and does not obscure the creation workflow", async ({ page }) => {
  await setup(page);
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(`/projects/${PROJECT_ID}?tool=script`);
  await expect(page.locator(".df-context-sidebar")).toBeVisible();
  await page.setViewportSize({ width: 768, height: 900 });
  await expect(page.locator(".df-context-sidebar")).not.toBeVisible();
  await page.getByRole("button", { name: "项目导航", exact: true }).click();
  await expect(page.getByRole("navigation", { name: "创作导航" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.locator(".df-context-sidebar")).not.toBeVisible();
  await page.getByRole("button", { name: "项目导航", exact: true }).click();
  await page
    .getByRole("navigation", { name: "创作导航" })
    .getByRole("link", { name: "素材", exact: true })
    .click();
  await expect(page).toHaveURL(/\/assets$/);
});
