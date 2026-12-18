import { expect, test, type Page } from "@playwright/test";
import {
  installProfessionalMock,
  PROJECT_ID,
  WORKSPACE_ID,
  SCENE_ID,
  SHOT_ID,
} from "./professional-mocks";

const OTHER_WS = "workspace-other";
const ROOT = `/projects/${PROJECT_ID}`;
const SCENE = `${ROOT}?sceneId=${SCENE_ID}&shotId=${SHOT_ID}`;

async function setup(page: Page, count = 1) {
  const production = await installProfessionalMock(page);
  const writes: string[] = [];
  const errors: string[] = [];
  const modelHeaders: string[] = [];
  const state = {
    lastView: null as string | null,
    restoreStatus: 200,
    projectStatus: 200,
    sceneStatus: 200,
    listStatus: 200,
    spacesStatus: 200,
    modelStatus: 200,
    delayModels: false,
    delayRestore: false,
  };
  production.editing.created = true;
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (
      path.startsWith("/api/") &&
      !["GET", "HEAD", "OPTIONS"].includes(request.method()) &&
      !path.endsWith("/workspace-state") &&
      !path.endsWith("/references/resolve")
    )
      writes.push(path);
  });
  await page.route("**/api/v1/auth/me", (route) =>
    route.fulfill({ json: { id: "owner", email: "owner@test.invalid" } }),
  );
  await page.route("**/api/v1/auth/bootstrap-status", (route) =>
    route.fulfill({ json: { owner_initialized: true } }),
  );
  await page.route("**/api/v1/workspaces", (route) =>
    route.fulfill({
      status: state.spacesStatus,
      json:
        state.spacesStatus === 200
          ? [
              { id: WORKSPACE_ID, name: "空间一" },
              { id: OTHER_WS, name: "空间二" },
            ]
          : { detail: "workspace read failed" },
    }),
  );
  await page.route(`**/api/v1/workspaces/${WORKSPACE_ID}/projects`, (route) =>
    route.fulfill({
      status: state.listStatus,
      json:
        state.listStatus === 200
          ? Array.from({ length: count }, (_, i) => ({
              id: i ? `project-${i}` : PROJECT_ID,
              workspace_id: WORKSPACE_ID,
              name: `项目一 ${i + 1}`,
              stage: "production",
              aspect_ratio: "9:16",
              version: 1,
            }))
          : { detail: "project list failed" },
    }),
  );
  await page.route(`**/api/v1/workspaces/${OTHER_WS}/projects`, (route) =>
    route.fulfill({
      json: [{ id: "other-project", workspace_id: OTHER_WS, name: "项目二", aspect_ratio: "16:9" }],
    }),
  );
  await page.route(`**/api/v1/projects/${PROJECT_ID}`, (route) =>
    state.projectStatus === 200
      ? route.fallback()
      : route.fulfill({
          status: state.projectStatus,
          json: { detail: state.projectStatus === 403 ? "无权访问项目" : "项目不存在" },
        }),
  );
  await page.route(`**/api/v1/projects/${PROJECT_ID}/workspace-state`, async (route) => {
    if (route.request().method() !== "GET")
      return route.fulfill({ json: { state: route.request().postDataJSON().state } });
    if (state.delayRestore) await new Promise((resolve) => setTimeout(resolve, 600));
    return route.fulfill({
      status: state.restoreStatus,
      json:
        state.restoreStatus === 200
          ? { state: { last_view: state.lastView } }
          : { detail: "restore read failed" },
    });
  });
  await page.route(`**/api/v1/projects/${PROJECT_ID}/scenes/${SCENE_ID}/workspace`, (route) =>
    state.sceneStatus === 200
      ? route.fallback()
      : route.fulfill({ status: state.sceneStatus, json: { detail: "scene unavailable" } }),
  );
  await page.route("**/api/v1/provider-plugins", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/v1/workspaces/*/provider-connections", async (route) => {
    modelHeaders.push(route.request().headers()["x-workspace-id"]);
    if (state.delayModels) await new Promise((resolve) => setTimeout(resolve, 500));
    return route.fulfill({
      status: state.modelStatus,
      json: state.modelStatus === 200 ? [] : { detail: "connections unavailable" },
    });
  });
  return { state, writes, errors, modelHeaders };
}

test("the lobby exposes one card per project and entering uses the studio route", async ({
  page,
}) => {
  const { writes } = await setup(page, 3);
  await page.goto("/");
  const card = page.getByRole("article", { name: "项目一 1", exact: true });
  await expect(card).toHaveCount(1);
  await card.getByRole("button", { name: "进入工作台 项目一 1", exact: true }).click();
  await expect(page).toHaveURL(ROOT);
  await expect(page.getByTestId("project-workspace")).toBeVisible();
  expect(writes).toEqual([]);
});

test("workspace changes replace lobby facts and prior project context is reactivated on history", async ({
  page,
}) => {
  const { modelHeaders, writes } = await setup(page);
  await page.route("**/api/v1/projects/other-project", (route) =>
    route.fulfill({
      json: { id: "other-project", workspace_id: OTHER_WS, name: "项目二", aspect_ratio: "16:9" },
    }),
  );
  await page.goto(SCENE);
  await expect(page.getByTestId("project-workspace")).toBeVisible();
  await page.getByRole("link", { name: "项目大厅", exact: true }).click();
  await page.getByRole("button", { name: "设置", exact: true }).click();
  const settings = page.getByTestId("global-settings-drawer");
  await settings.getByRole("button", { name: "工作空间", exact: true }).click();
  await settings.getByRole("button", { name: "空间二", exact: true }).click();
  await settings.getByRole("button", { name: "关闭", exact: true }).click();
  await expect(page.getByRole("article", { name: "项目二" })).toBeVisible();
  await expect(page.getByRole("article", { name: "项目一 1" })).toHaveCount(0);
  await page.goBack();
  await expect(page).toHaveURL(SCENE);
  await expect(page.getByTestId("project-workspace")).toBeVisible();
  await page.getByRole("button", { name: "设置", exact: true }).click();
  await settings.getByRole("button", { name: "模型", exact: true }).click();
  await expect(settings.getByTestId("model-settings-page")).toBeVisible();
  await expect.poll(() => modelHeaders.at(-1)).toBe(WORKSPACE_ID);
  expect(writes).toEqual([]);
});

for (const source of ["listStatus", "spacesStatus"] as const) {
  test(`a failed ${source} read stays distinct from an empty successful lobby`, async ({
    page,
  }) => {
    const { state, writes } = await setup(page);
    state[source] = 500;
    await page.goto("/");
    await expect(page.getByRole("article", { name: "项目一 1" })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "重新加载列表", exact: true })).toBeVisible();
    expect(writes).toEqual([]);
  });
}

for (const status of [403, 404, 500]) {
  test(`a project read failure ${status} never opens another project`, async ({ page }) => {
    const { state } = await setup(page);
    state.projectStatus = status;
    await page.goto(SCENE);
    await expect(page.getByRole("heading", { name: "无法恢复项目工作区" })).toBeVisible();
    await expect(page.getByTestId("project-workspace")).toHaveCount(0);
    await expect(page).toHaveURL(SCENE);
    state.projectStatus = 200;
    await page.getByRole("button", { name: "重试", exact: true }).click();
    await expect(page.getByTestId("project-workspace")).toBeVisible();
  });
}

test("an inactive model query cannot overwrite the user’s destination when it returns", async ({
  page,
}) => {
  const { state, writes, errors } = await setup(page);
  state.delayModels = true;
  await page.goto(SCENE);
  await expect(page.getByTestId("project-workspace")).toBeVisible();
  await page.getByRole("button", { name: "设置", exact: true }).click();
  const settings = page.getByTestId("global-settings-drawer");
  const modelRead = page.waitForResponse((response) =>
    /provider-connections$/.test(response.url()),
  );
  await settings.getByRole("button", { name: "模型", exact: true }).click();
  await settings.getByRole("button", { name: "关闭", exact: true }).click();
  await page.getByRole("link", { name: "项目大厅", exact: true }).click();
  await modelRead;
  await expect(page).toHaveURL("/");
  await expect(settings).toBeHidden();
  expect(writes).toEqual([]);
  expect(errors).toEqual([]);
});

for (const width of [1440, 768, 390]) {
  test(`global navigation and settings remain reachable at ${width}px`, async ({ page }) => {
    const { errors, writes } = await setup(page);
    await page.setViewportSize({ width, height: 900 });
    await page.goto(ROOT);
    await expect(page.getByRole("link", { name: "项目大厅", exact: true })).toBeVisible();
    await expect(page.getByRole("link", { name: "文化知识库", exact: true })).toBeVisible();
    const trigger = page.getByRole("button", { name: "设置", exact: true });
    await trigger.focus();
    await page.keyboard.press("Enter");
    const settings = page.getByTestId("global-settings-drawer");
    await expect(settings).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(settings).toBeHidden();
    await expect(trigger).toBeFocused();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(
      width + 2,
    );
    expect(errors).toEqual([]);
    expect(writes).toEqual([]);
  });
}
