import { expect, test, type Page } from "@playwright/test";

import { PROJECT_ID, SHOT_ID, installProfessionalMock } from "./professional-mocks";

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
  await page.route(`**/shots/${SHOT_ID}/workbench`, (route) =>
    route.fulfill({
      json: {
        shot: {
          id: SHOT_ID,
          version: state.shotVersion,
          formal_keyframe_artifact_id: state.formalKeyframeArtifactId,
          formal_video_artifact_id: null,
          duration_seconds: "5",
        },
        candidates: [],
      },
    }),
  );
  await page.route(
    (url) => url.pathname.endsWith(`/artifacts/${state.formalKeyframeArtifactId}/content`),
    (route) =>
      route.fulfill({
        contentType: "image/svg+xml",
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="720" height="1280"><rect width="720" height="1280" fill="gray"/></svg>',
      }),
  );
  await page.goto(`/projects/${PROJECT_ID}/review`);
  await expect(page.getByRole("heading", { name: "审片确认" })).toBeVisible({ timeout: 15000 });
  await expect(page.getByRole("heading", { name: "审片确认" })).toBeInViewport();
  await expect
    .poll(() =>
      page
        .getByRole("img", { name: "review target" })
        .evaluate((image) => (image as HTMLImageElement).naturalHeight),
    )
    .toBe(1280);
  return { errors, writes };
}

async function scrollReview(page: Page) {
  const viewport = page.viewportSize()!;
  const main = await page.getByRole("main").boundingBox();
  await page.mouse.move(main!.x + main!.width / 2, viewport.height * 0.7);
  await page.mouse.wheel(0, 1100);
  await expect(page.getByRole("heading", { name: "审片确认" })).not.toBeInViewport();
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBeGreaterThan(0);
}

async function expectPrimaryVisible(page: Page) {
  const primary = page.locator(".institution-brandbar");
  for (const link of [
    primary.getByRole("link", { name: /DramaForge 机构版/ }),
    primary.getByRole("link", { name: "平台设置" }),
  ]) {
    await expect(link).toBeInViewport({ ratio: 1 });
    expect(
      await link.evaluate((el) => {
        const r = el.getBoundingClientRect();
        return el.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
      }),
    ).toBe(true);
  }
  await expect
    .poll(() =>
      primary.evaluate((el) => {
        const notice = document.querySelector(".df-production-stream-status");
        return Math.abs(
          el.getBoundingClientRect().top - (notice?.getBoundingClientRect().bottom ?? 0),
        );
      }),
    )
    .toBeLessThanOrEqual(1);
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
    .toBe(true);
}

for (const viewport of [
  { width: 1440, height: 900 },
  { width: 1280, height: 720 },
]) {
  test(`portrait review keeps navigation visible at ${viewport.width}×${viewport.height}`, async ({
    page,
  }) => {
    await page.setViewportSize(viewport);
    const { errors, writes } = await openPortraitReview(page);
    await scrollReview(page);

    await expectPrimaryVisible(page);
    const secondary = page.locator("#project-navigation");
    for (const name of ["项目概览", "资料", "研究", "内容", "素材", "交付"]) {
      await expect(secondary.getByRole("link", { name, exact: true })).toBeInViewport({
        ratio: 1,
      });
    }
    const brand = (await page.locator(".institution-brandbar").boundingBox())!;
    await expect.poll(async () => (await secondary.boundingBox())?.y).toBe(brand.y + brand.height);

    // Folding the navigation must not take the user back to the top or hide L1.
    const primary = page.locator(".institution-brandbar");
    const creation = page.getByRole("button", { name: "项目导航", exact: true });
    await creation.click();
    await expect(secondary).not.toBeVisible();
    await expectPrimaryVisible(page);
    await expect.poll(() => page.evaluate(() => window.scrollY)).toBeGreaterThan(0);
    await creation.click();
    await expect(secondary.getByRole("link", { name: "交付", exact: true })).toBeInViewport();

    // Keep normal router scroll reset and remembered-project reentry intact.
    await primary.getByRole("link", { name: "平台设置", exact: true }).click();
    await expect(page).toHaveURL(/\/settings\/models(?:\?|$)/);
    await expect(page.getByRole("heading", { name: "模型设置", exact: true })).toBeVisible({
      timeout: 15000,
    });
    await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(0);
    await page.getByRole("link", { name: "返回工作台" }).click();
    await expect(page).toHaveURL(`/projects/${PROJECT_ID}/review`);
    await expect(page.getByRole("heading", { name: "审片确认" })).toBeInViewport();
    expect(writes).toEqual([]);
    expect(errors).toEqual([]);
  });
}

test("narrow-window drawer remains usable after scrolling a long review", async ({ page }) => {
  await page.setViewportSize({ width: 600, height: 800 });
  const { errors, writes } = await openPortraitReview(page);
  await scrollReview(page);

  await expectPrimaryVisible(page);
  const chatButton = page.getByRole("button", { name: "创意助手" });
  await chatButton.click();
  const director = page.getByRole("complementary", { name: "项目导演对话" });
  await expect(director).toBeVisible();
  const navigationBar = await page.locator(".qc-project-bar").boundingBox();
  expect((await director.boundingBox())!.y).toBeGreaterThanOrEqual(
    navigationBar!.y + navigationBar!.height,
  );
  await page.getByRole("button", { name: "返回作品" }).click();
  await expect(director).toBeHidden();
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBeGreaterThan(0);
  const secondary = page.locator("#project-navigation");
  const creation = page.getByRole("button", { name: "项目导航", exact: true });
  await expect(secondary).not.toBeVisible();
  await creation.focus();
  await page.keyboard.press("Enter");
  await expect(secondary.getByRole("link", { name: "交付", exact: true })).toBeInViewport();
  await page.keyboard.press("Escape");
  await expect(secondary).not.toBeVisible();
  await expect(creation).toBeFocused();
  await creation.click();
  await secondary.getByRole("link", { name: "内容", exact: true }).click();
  await expect(page).toHaveURL(`/projects/${PROJECT_ID}/script`);
  await expect(secondary).not.toBeVisible();
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(0);
  await expectPrimaryVisible(page);
  expect(writes).toEqual([]);
  expect(errors).toEqual([]);
});

test("short desktop window scrolls secondary navigation independently during a stream outage", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1280, height: 320 });
  await page.route("**/api/v1/events/stream?**", (route) => route.abort("connectionreset"));
  const { errors, writes } = await openPortraitReview(page);
  await expect(page.getByRole("button", { name: "重新连接" })).toBeInViewport();
  const secondary = page.locator("#project-navigation");
  const director = page.getByRole("complementary", { name: "项目导演对话" });
  const panel = await secondary.boundingBox();
  // A wheel over the visible sidebar must not programmatically scroll its whole box into view.
  await page.mouse.move(panel!.x + panel!.width / 2, panel!.y + 60);
  await page.mouse.wheel(0, await secondary.evaluate((el) => el.scrollHeight));
  await expect.poll(() => secondary.evaluate((element) => element.scrollTop)).toBeGreaterThan(0);
  await expect(secondary.getByRole("link", { name: "文化知识库", exact: true })).toBeInViewport({
    ratio: 1,
  });
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(0);
  await expectPrimaryVisible(page);
  expect(panel!.y + panel!.height).toBeLessThanOrEqual(321);
  const initialDirector = (await director.boundingBox())!;
  expect(initialDirector.y + initialDirector.height).toBeLessThanOrEqual(321);
  await scrollReview(page);
  await expectPrimaryVisible(page);
  const brand = (await page.locator(".institution-brandbar").boundingBox())!;
  const bar = (await page.locator(".qc-project-bar").boundingBox())!;
  const side = (await secondary.boundingBox())!;
  const rail = (await director.boundingBox())!;
  expect(side.y).toBe(brand.y + brand.height);
  expect(bar.y).toBe(side.y);
  expect(rail.y).toBeGreaterThanOrEqual(bar.y + bar.height);
  expect(rail.y + rail.height).toBeLessThanOrEqual(321);
  await expect(secondary.getByRole("link", { name: "文化知识库", exact: true })).toBeInViewport({
    ratio: 1,
  });
  expect(writes).toEqual([]);
  expect(errors).toEqual([]);
});
