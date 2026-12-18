import { expect, test, type Page } from "@playwright/test";

import { PROJECT_ID, SCENE_ID, SHOT_ID, installProfessionalMock } from "./professional-mocks";

async function openPortraitReview(page: Page) {
  const errors: string[] = [];
  const writes: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    // Remembering the current view is UI state, not a production or review write.
    if (
      path.startsWith("/api/") &&
      !["GET", "HEAD", "OPTIONS"].includes(request.method()) &&
      !(request.method() === "PATCH" && path === `/api/v1/projects/${PROJECT_ID}/workspace-state`)
    ) {
      writes.push(`${request.method()} ${path}`);
    }
  });
  const state = await installProfessionalMock(page);
  state.formalKeyframeArtifactId = "sidebar-portrait";
  await page.route(
    (url) => url.pathname.endsWith(`/artifacts/${state.formalKeyframeArtifactId}/content`),
    (route) =>
      route.fulfill({
        contentType: "image/svg+xml",
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="720" height="1280"><rect width="720" height="1280" fill="gray"/></svg>',
      }),
  );
  await page.goto(`/projects/${PROJECT_ID}?tool=review&sceneId=${SCENE_ID}&shotId=${SHOT_ID}`);
  await expect(page.getByRole("heading", { name: "审片确认" })).toBeVisible({ timeout: 15000 });
  await expect(page.getByRole("dialog", { name: "审片", exact: true })).toBeVisible();
  await expect
    .poll(() =>
      page
        .getByRole("img", { name: "review target" })
        .evaluate((image) => (image as HTMLImageElement).naturalHeight),
    )
    .toBe(1280);
  return { errors, writes };
}

for (const viewport of [
  { width: 1440, height: 900 },
  { width: 600, height: 640 },
  { width: 1280, height: 320 },
]) {
  test(`portrait review scrolls inside its drawer at ${viewport.width}×${viewport.height}`, async ({
    page,
  }) => {
    await page.setViewportSize(viewport);
    const { errors, writes } = await openPortraitReview(page);
    const review = page.getByRole("dialog", { name: "审片", exact: true });
    const body = review.locator(".ant-drawer-body");
    const close = review.getByRole("button", { name: "关闭", exact: true });
    const before = await page.evaluate(() => window.scrollY);
    await expect(close).toBeInViewport();
    const height = await body.evaluate((el) => ({
      visible: el.clientHeight,
      content: el.scrollHeight,
    }));
    if (height.content > height.visible) {
      // At 320px the dock can be partially visible. Move to its visible
      // intersection without Playwright first scrolling the whole body into view.
      const pointer = await body.evaluate((el) => {
        const rect = el.getBoundingClientRect();
        const x = (Math.max(0, rect.left) + Math.min(innerWidth, rect.right)) / 2;
        const y = (Math.max(0, rect.top) + Math.min(innerHeight, rect.bottom)) / 2;
        return { x, y, hitsBody: el.contains(document.elementFromPoint(x, y)) };
      });
      expect(pointer.hitsBody).toBe(true);
      await page.mouse.move(pointer.x, pointer.y);
      expect(await page.evaluate(() => window.scrollY)).toBe(before);
      await page.mouse.wheel(0, height.content);
      await expect.poll(() => body.evaluate((el) => el.scrollTop)).toBeGreaterThan(0);
      await expect(close).toBeInViewport();
    }
    expect(await page.evaluate(() => window.scrollY)).toBe(before);
    await page.keyboard.press("Escape");
    await expect(review).toBeHidden();
    const settings = page.getByRole("button", { name: "设置", exact: true });
    await expect(settings).toBeInViewport();
    await settings.click();
    const dialog = page.getByTestId("global-settings-drawer");
    await expect(dialog).toBeVisible();
    await dialog.getByRole("button", { name: "模型", exact: true }).click();
    await expect(dialog.getByTestId("model-settings-page")).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(dialog).toBeHidden();
    await expect(settings).toBeFocused();
    await expect(page).toHaveURL((url) => url.searchParams.get("shotId") === SHOT_ID);
    await page
      .getByRole("navigation", { name: "项目工具" })
      .getByRole("button", { name: "审片", exact: true })
      .click();
    await expect(review.getByRole("img", { name: "review target" })).toHaveAttribute(
      "src",
      /sidebar-portrait/,
    );
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(
      viewport.width,
    );
    expect(writes).toEqual([]);
    expect(errors).toEqual([]);
  });
}
