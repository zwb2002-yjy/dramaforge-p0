import { expectSelectValue, selectValue } from "./selectValue";
import { expect, test, type Page } from "@playwright/test";
import {
  EDIT_SESSION_ID,
  PROJECT_ID,
  WORKSPACE_ID,
  SCENE_ID,
  SHOT_ID,
  installProfessionalMock,
} from "./professional-mocks";

async function setup(page: Page) {
  const state = await installProfessionalMock(page);
  state.editing.created = true;
  const writes: string[] = [];
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (
      path.startsWith("/api/") &&
      !["GET", "HEAD", "OPTIONS"].includes(request.method()) &&
      !path.endsWith("/workspace-state")
    )
      writes.push(path);
  });
  await page.route("**/api/v1/workspaces", (route) =>
    route.fulfill({
      json: [
        { id: WORKSPACE_ID, name: "当前空间" },
        { id: "workspace-other", name: "其他空间" },
      ],
    }),
  );
  await page.route(`**/api/v1/workspaces/${WORKSPACE_ID}/projects`, (route) =>
    route.fulfill({
      json: [
        {
          id: PROJECT_ID,
          workspace_id: WORKSPACE_ID,
          name: "正在创作的作品",
          aspect_ratio: "9:16",
          stage: "production",
        },
      ],
    }),
  );
  await page.route("**/api/v1/workspaces/workspace-other/projects", (route) =>
    route.fulfill({ json: [] }),
  );
  return { state, writes };
}

test("project model drilldown preserves the exact saved editing session without writes", async ({
  page,
}) => {
  const { state, writes } = await setup(page);
  const origin = `/projects/${PROJECT_ID}?tool=editing&sessionId=${EDIT_SESSION_ID}`;
  await page.goto(origin);
  await expect(page.getByTestId("edit-session-editor")).toBeVisible();
  const settingsFromEditing = page.getByRole("button", { name: "打开全局设置", exact: true });
  await settingsFromEditing.click();
  const settings = page.getByTestId("global-settings-drawer");
  await settings.getByRole("button", { name: "模型", exact: true }).click();
  await settings.getByRole("button", { name: "当前项目模型", exact: true }).click();
  await expect(settings.getByTestId("project-settings-page")).toBeVisible();
  await expect(page).toHaveURL(/settingsProject=true/);
  expect(new URL(page.url()).searchParams.get("sessionId")).toBe(EDIT_SESSION_ID);
  await settings.getByRole("button", { name: "关闭", exact: true }).click();
  await expect(settings).toBeHidden();
  await expect(settingsFromEditing).toBeFocused();
  await settingsFromEditing.click();
  await settings.getByRole("button", { name: "模型", exact: true }).click();
  await settings.getByRole("button", { name: "当前项目模型", exact: true }).click();
  await expect(page).toHaveURL(/settingsProject=true/);
  await page.reload();
  await expect(settings.getByTestId("project-settings-page")).toBeVisible();
  await settings.getByRole("button", { name: "账号", exact: true }).click();
  await page.keyboard.press("Escape");
  await expect(settings).toBeHidden();
  await expect(page).toHaveURL(origin);
  await expect(page.getByTestId("edit-session-editor")).toBeVisible();
  await expect(settingsFromEditing).toBeFocused();
  expect(state.editing.session.version).toBe(1);
  expect(writes).toEqual([]);
});

test("settings deep links keep the exact scene and shot when closed", async ({ page }) => {
  const { writes } = await setup(page);
  const origin = `/projects/${PROJECT_ID}?sceneId=${SCENE_ID}&shotId=${SHOT_ID}`;
  await page.goto(origin + "&settings=models");
  const settings = page.getByTestId("global-settings-drawer");
  await expect(settings.getByTestId("model-settings-page")).toBeVisible();
  await settings.getByRole("button", { name: "关闭", exact: true }).click();
  await expect(settings).toBeHidden();
  await expect(page).toHaveURL(origin);
  expect(writes).toEqual([]);
});

test("the project drawer pins supplier settings to the project's space; the lobby can switch spaces", async ({
  page,
}) => {
  const { writes } = await setup(page);
  await page.goto(`/projects/${PROJECT_ID}?settings=models`);
  const settings = page.getByTestId("global-settings-drawer");
  await expect(settings.getByTestId("model-settings-page")).toBeVisible();
  await expect(settings.getByRole("combobox", { name: "设置工作空间" })).toHaveCount(0);
  expect(
    await page.evaluate(() => sessionStorage.getItem("dramaforge.selected-workspace-id")),
  ).toBe(WORKSPACE_ID);

  await page.goto("/?settings=models");
  const selector = settings.getByRole("combobox", { name: "设置工作空间", exact: true });
  await selectValue(selector, "workspace-other");
  await expectSelectValue(selector, "workspace-other");
  expect(
    await page.evaluate(() => sessionStorage.getItem("dramaforge.selected-workspace-id")),
  ).toBe("workspace-other");
  expect(writes).toEqual([]);
});
