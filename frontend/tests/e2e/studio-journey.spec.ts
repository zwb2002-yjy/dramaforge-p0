import { expect, test } from "@playwright/test";
import { installProfessionalMock, PROJECT_ID } from "./professional-mocks";

test("the overview keeps engine details behind one disclosure and one project nav", async ({
  page,
}) => {
  await installProfessionalMock(page);
  await page.goto(`/projects/${PROJECT_ID}?tool=production`);
  await expect(page.getByRole("heading", { name: "制作进度", exact: true })).toBeVisible();
  // Only one project navigation exists; there is no second in-page step map.
  await expect(page.getByRole("navigation", { name: "创作流程" })).toHaveCount(0);
  const nav = page.getByRole("navigation", { name: "创作导航", exact: true });
  await expect(nav).toContainText("故事内容");
  await expect(nav).toContainText("交付");
  await expect(page.getByTestId("production-stage-prompt")).not.toBeVisible();
  await page.getByRole("button", { name: "查看执行环节", exact: true }).click();
  await expect(page.getByTestId("production-stage-prompt")).toBeVisible();
});

test("each creative workspace can reach the next stage through studio navigation without generating", async ({
  page,
}) => {
  const state = await installProfessionalMock(page);
  for (const [view, label, destination, advanced] of [
    ["script", "素材", "assets", false],
    ["assets", "分镜制作", "scenes", true],
    ["scenes", "审片确认", "review", true],
    ["review", "交付", "edit", false],
    ["edit", "项目概览", "", false],
  ] as const) {
    await page.goto(`/projects/${PROJECT_ID}/${view}`);
    const navigation = page.getByRole("navigation", { name: "创作导航", exact: true });
    const next = navigation.getByRole("link", { name: label, exact: true });
    if (advanced && !(await next.isVisible()))
      await navigation.getByRole("button", { name: "制作工具" }).click();
    await expect(next).toHaveCount(1);
    await next.click();
    await expect(page).toHaveURL(`/projects/${PROJECT_ID}${destination ? "/" + destination : ""}`);
  }
  expect(state.editing.requests.filter((request) => request.method === "POST")).toEqual([]);
});

test("the studio uses the shared institution canvas and fits visible desktop work areas", async ({
  page,
}) => {
  await installProfessionalMock(page);
  await page.setViewportSize({ width: 1920, height: 1080 });
  await page.goto(`/projects/${PROJECT_ID}?tool=production`);
  await expect(page.locator(".qc-project-canvas")).toBeVisible();
  await expect(page.locator("#project-chat-rail")).toBeVisible();
  const values = await page.evaluate(() => {
    const style = getComputedStyle(document.querySelector(".df-global-shell")!);
    const institutionCanvas = getComputedStyle(document.documentElement)
      .getPropertyValue("--df-institution-canvas")
      .trim();
    const colorSample = document.createElement("span");
    colorSample.style.backgroundColor = institutionCanvas;
    const canvas = document.querySelector(".qc-project-canvas")!.getBoundingClientRect();
    return {
      control: style.getPropertyValue("--df-radius-control").trim(),
      background: style.getPropertyValue("--df-surface-0").trim(),
      institutionCanvas,
      canvasColor: colorSample.style.backgroundColor,
      shellColor: style.backgroundColor,
      width: canvas.width,
      canvasRight: canvas.right,
      directorLeft: document.querySelector("#project-chat-rail")!.getBoundingClientRect().left,
      directorWidth: document.querySelector("#project-chat-rail")!.getBoundingClientRect().width,
      viewport: innerWidth,
      overflow: document.documentElement.scrollWidth > innerWidth,
    };
  });
  expect(values.control).toBe("6px");
  expect(values.canvasColor).not.toBe("");
  expect(values.background).toBe(values.institutionCanvas);
  expect(values.shellColor).toBe(values.canvasColor);
  expect(values.width).toBeGreaterThan(values.viewport / 2);
  expect(values.directorWidth).toBeGreaterThan(250);
  expect(values.canvasRight).toBeLessThanOrEqual(values.directorLeft + 1);
  expect(values.overflow).toBe(false);
});
