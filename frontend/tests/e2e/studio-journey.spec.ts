import { expect, test } from "@playwright/test";
import { installProfessionalMock, PROJECT_ID } from "./professional-mocks";

test("the production drawer keeps engine details behind a disclosure", async ({ page }) => {
  const state = await installProfessionalMock(page);
  await page.goto(`/projects/${PROJECT_ID}?tool=production`);
  const workspace = page.getByTestId("project-workspace");
  const tools = workspace.getByRole("navigation", { name: "项目工具" });
  const drawer = page.getByRole("dialog", { name: "制作进度", exact: true });
  await expect(drawer.getByRole("heading", { name: "制作进度", exact: true })).toBeVisible();
  await expect(tools).toHaveCount(1);
  await expect(page.getByRole("navigation", { name: "创作流程" })).toHaveCount(0);
  await expect(drawer.getByTestId("production-stage-prompt")).toBeHidden();
  await drawer.getByRole("button", { name: "查看执行环节", exact: true }).click();
  await expect(drawer.getByTestId("production-stage-prompt")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();
  await expect(workspace.getByRole("region", { name: "作品放映台" })).toBeVisible();
  expect(state.editing.requests.filter((request) => request.method === "POST")).toEqual([]);
});

test("the screening room and Director share the institution canvas on a desktop", async ({
  page,
}) => {
  await installProfessionalMock(page);
  await page.setViewportSize({ width: 1920, height: 1080 });
  await page.goto(`/projects/${PROJECT_ID}`);
  const tools = page.getByRole("navigation", { name: "项目工具" });
  const screening = page.getByRole("region", { name: "作品放映台" });
  const director = page.getByRole("complementary", { name: "项目导演对话" });
  await expect(tools).toBeVisible();
  await expect(screening).toBeVisible();
  await expect(director).toBeVisible();
  const [left, center, right] = await Promise.all([
    tools.boundingBox(),
    screening.boundingBox(),
    director.boundingBox(),
  ]);
  expect(left!.x + left!.width).toBeLessThanOrEqual(center!.x + 1);
  expect(center!.x + center!.width).toBeLessThanOrEqual(right!.x + 1);
  expect(center!.width).toBeGreaterThan(right!.width);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(1920);
});
