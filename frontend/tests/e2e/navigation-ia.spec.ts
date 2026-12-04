import { expectSelectValue, selectValue } from "./selectValue";
import { expect, test, type Page } from "@playwright/test";

import {
  installProfessionalMock as installBaseMock,
  PROJECT_ID,
  SHOT_ID,
  SCENE_ID,
  WORKSPACE_ID,
} from "./professional-mocks";

async function installProfessionalMock(page: Page) {
  const state = await installBaseMock(page);
  await page.route(
    (url) => url.pathname === "/api/v1/workspaces",
    (route) => route.fulfill({ json: [{ id: WORKSPACE_ID, name: "创作空间" }] }),
  );
  await page.route(
    (url) => url.pathname === `/api/v1/workspaces/${WORKSPACE_ID}/projects`,
    (route) =>
      route.fulfill({
        json: [
          {
            id: PROJECT_ID,
            workspace_id: WORKSPACE_ID,
            name: "统一创作主链验收",
            stage: "production",
            aspect_ratio: "16:9",
          },
        ],
      }),
  );
  await page.route(
    (url) =>
      url.pathname === "/api/v1/public-assets" ||
      url.pathname === `/api/v1/projects/${PROJECT_ID}/public-asset-links`,
    (route) => route.fulfill({ json: { items: [], total: 0, next_offset: null } }),
  );
  return state;
}

test("Project Lobby removes empty and internal explanation clutter", async ({ page }) => {
  await installProfessionalMock(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/");

  await expect(page.getByRole("heading", { name: "我的项目" })).toBeVisible();
  await expect(page.getByText("PROJECTS", { exact: true })).toHaveCount(0);
  await expect(page.getByText("服务就绪", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "继续创作" })).toHaveCount(0);
  await expect(page.getByText("项目卡片只呈现作品选择所需的信息。")).toHaveCount(0);
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
    .toBe(true);
});

test("global navigation owns projects and settings; the project top bar controls L2", async ({
  page,
}) => {
  const pageErrors: string[] = [];
  page.on("pageerror", (error) => pageErrors.push(error.stack ?? String(error)));
  await installProfessionalMock(page);
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(`/projects/${PROJECT_ID}/production`);

  const primaryNavigation = page.getByRole("navigation", { name: "一级导航" });
  const brand = page.locator(".institution-brandbar");
  await expect(brand.getByRole("link", { name: /DramaForge 机构版/ })).toHaveAttribute("href", "/");
  await expect(brand.getByRole("link", { name: "平台设置" })).toBeVisible();
  const creationEntry = page.getByRole("button", { name: "项目导航", exact: true });
  await expect(creationEntry).toHaveAttribute("aria-controls", "project-navigation");

  await creationEntry.click();
  await expect(creationEntry).toHaveAttribute("aria-expanded", "false");
  await creationEntry.click();
  await expect(creationEntry).toHaveAttribute("aria-expanded", "true");
  await expect(page).toHaveURL(`/projects/${PROJECT_ID}/production`);
  await expect(page.getByText("正在恢复上次创作位置…")).toHaveCount(0);

  const creationNavigation = page.getByRole("navigation", { name: "创作导航" });
  for (const [name, suffix] of [
    ["项目概览", ""],
    ["资料", "/files"],
    ["研究", "/research"],
    ["内容", "/script"],
    ["素材", "/assets"],
    ["交付", "/edit"],
  ]) {
    await expect(creationNavigation.getByRole("link", { name, exact: true })).toHaveAttribute(
      "href",
      "/projects/" + PROJECT_ID + suffix,
    );
  }
  const tools = creationNavigation.getByRole("button", { name: "制作工具" });
  await expect(creationNavigation.getByRole("link", { name: "审片确认" })).not.toBeVisible();
  await tools.click();
  await expect(creationNavigation.getByRole("link", { name: "审片确认" })).toBeVisible();
  await expect(creationNavigation.getByRole("link", { name: "制作进度" })).toHaveAttribute(
    "aria-current",
    "page",
  );
  await creationNavigation.getByRole("link", { name: "故事内容" }).click();
  await expect(page).toHaveURL(`/projects/${PROJECT_ID}/script`);
  for (const name of ["内容", "故事内容"]) {
    await expect(creationNavigation.getByRole("link", { name, exact: true })).toHaveAttribute(
      "aria-current",
      "page",
    );
  }
  await creationNavigation.getByRole("link", { name: "公共资产" }).click();
  await expect(creationNavigation.getByRole("link", { name: "公共资产" })).toHaveAttribute(
    "aria-current",
    "page",
  );
  await expect(creationNavigation.getByRole("link", { name: "故事内容" })).not.toHaveAttribute(
    "aria-current",
    "page",
  );
  await expect(page.getByTestId("project-evidence-inspector")).toHaveCount(0);
  await expect(page.getByText("已连接项目事实")).toHaveCount(0);
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
    .toBe(true);

  await page.evaluate(() => {
    (window as typeof window & { __dfNavigationMarker?: string }).__dfNavigationMarker = "alive";
  });
  await page.getByRole("link", { name: "平台设置", exact: true }).click();
  await expect(page).toHaveURL(/\/settings\/models(?:\?|$)/);
  await expect
    .poll(() =>
      page.evaluate(
        () => (window as typeof window & { __dfNavigationMarker?: string }).__dfNavigationMarker,
      ),
    )
    .toBe("alive");
  await page.waitForTimeout(100);
  expect(pageErrors).toEqual([]);
  await expect(page.getByTestId("model-settings-page")).toBeVisible();
  await expect(page.getByTestId("workstation-shell")).toHaveAttribute(
    "data-primary-section",
    "settings",
  );
  await expect(
    primaryNavigation.getByRole("link", { name: "我的项目", exact: true }),
  ).toBeVisible();
  await expect(primaryNavigation.getByRole("link", { name: "设置", exact: true })).toBeVisible();
  await expect(page.getByRole("navigation", { name: "设置导航" })).toContainText(/模型设置.*账号/s);
  await page.goto(`/settings/projects/${PROJECT_ID}`);
  await expect(page.getByTestId("project-settings-page")).toBeVisible();
});

test("Project navigation survives losing tab-scoped context", async ({ page }) => {
  await installProfessionalMock(page);
  await page.goto(`/projects/${PROJECT_ID}/script`);
  await expect(page.getByLabel("故事方向")).toBeVisible();

  await page.evaluate(() => sessionStorage.clear());
  await page.getByRole("link", { name: "平台设置", exact: true }).click();
  await expect(page).toHaveURL(/\/settings\/models(?:\?|$)/);
  await page.getByRole("link", { name: "返回工作台", exact: true }).click();

  await expect(page).toHaveURL(`/projects/${PROJECT_ID}/script`);
  await expect(page.getByLabel("故事方向")).toBeVisible();
  await expect(page.getByText(/workspace context required/)).toHaveCount(0);
});

test("project reentry preserves the scene and exposes production and editing at laptop width", async ({
  page,
}) => {
  await installProfessionalMock(page);
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.goto(`/projects/${PROJECT_ID}/scenes/${SCENE_ID}`);
  await expect(page.getByTestId("scene-workspace")).toBeVisible();
  await expect(page.getByRole("navigation", { name: "创作导航" })).toBeVisible();
  await page.getByRole("link", { name: "切换项目", exact: true }).click();
  await expect(page.getByRole("heading", { name: "我的项目" })).toBeVisible();
  await page
    .getByRole("article", { name: "统一创作主链验收" })
    .getByRole("button", { name: /统一创作主链验收/ })
    .first()
    .click();
  await expect(page).toHaveURL(`/projects/${PROJECT_ID}`);
  await page.getByRole("link", { name: "继续上次工作" }).click();
  await expect(page).toHaveURL(`/projects/${PROJECT_ID}/scenes/${SCENE_ID}`);
  await page.getByRole("button", { name: "制作工具" }).click();
  await page.getByRole("link", { name: "制作进度", exact: true }).click();
  await expect(page).toHaveURL(`/projects/${PROJECT_ID}/production`);
  await page.getByRole("link", { name: "交付", exact: true }).click();
  await expect(page).toHaveURL(`/projects/${PROJECT_ID}/edit`);
  await page.getByRole("button", { name: "项目导航", exact: true }).click();
  await page.getByRole("button", { name: "项目导航", exact: true }).click();
  await expect(page.getByRole("navigation", { name: "创作导航" })).toBeVisible();
  await expect(page).toHaveURL(`/projects/${PROJECT_ID}/edit`);
});

test("lobby filters are a focused view rather than a scroll anchor", async ({ page }) => {
  await installProfessionalMock(page);
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.goto("/");
  await page.getByRole("link", { name: "管理工作空间", exact: true }).click();
  await expect(page).toHaveURL(/panel=workspace/);
  expect(new URL(page.url()).hash).toBe("");
  await expect(page.getByRole("textbox", { name: "新空间名" })).toBeFocused();
  const box = await page.getByRole("textbox", { name: "新空间名" }).boundingBox();
  expect(box!.y).toBeLessThan(400);
  await page.getByRole("link", { name: "我的项目", exact: true }).click();
  await page.getByRole("link", { name: "最近打开", exact: true }).click();
  await expect(page.getByText("当前空间还没有最近打开的项目。")).toBeVisible();
  await expect(page.getByRole("list", { name: "项目列表" })).not.toBeVisible();
  await page.getByRole("link", { name: "全部项目", exact: true }).click();
  await expect(page.getByRole("list", { name: "项目列表" })).toBeVisible();
  await page.goto("/?create=false#project-filters");
  await expect(page).toHaveURL(/panel=workspace$/);
  await expect(page.getByRole("textbox", { name: "新空间名" })).toBeFocused();
  expect(await page.evaluate(() => scrollY)).toBe(0);
  await page.getByRole("link", { name: "我的项目", exact: true }).click();
  await page.getByRole("button", { name: "新建项目", exact: true }).click();
  await expect(page.getByRole("region", { name: "新建项目" })).toBeVisible();
  await page.getByRole("button", { name: "取消", exact: true }).click();
  await expect(page.getByRole("region", { name: "新建项目" })).not.toBeVisible();
  await page.getByRole("button", { name: "新建项目", exact: true }).click();
  await expect(page.getByRole("region", { name: "新建项目" })).toBeVisible();
});

test("mobile keeps L1 fixed and exposes L2 as a labelled drawer without overflow", async ({
  page,
}) => {
  await installProfessionalMock(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(`/projects/${PROJECT_ID}/scenes`);

  await expect(
    page.locator(".institution-brandbar").getByRole("link", { name: /DramaForge 机构版/ }),
  ).toBeVisible();
  await page.getByRole("button", { name: "项目导航", exact: true }).click();
  await expect(page.locator("#project-navigation")).toBeVisible();
  await expect(page.getByRole("navigation", { name: "创作导航" })).toBeVisible();
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
    .toBe(true);

  await page
    .getByRole("navigation", { name: "创作导航" })
    .getByRole("link", { name: "内容", exact: true })
    .click();
  await expect(page).toHaveURL(`/projects/${PROJECT_ID}/script`);
  await expect(page.getByRole("button", { name: "项目导航", exact: true })).toHaveAttribute(
    "aria-expanded",
    "false",
  );
  await expect(page.locator("#project-navigation")).not.toBeVisible();

  await page.getByRole("button", { name: "项目导航", exact: true }).click();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("button", { name: "项目导航", exact: true })).toBeVisible();

  await page.getByRole("button", { name: "项目导航", exact: true }).click();
  const drawer = page.locator("#project-navigation");
  await expect(drawer).toBeVisible();
  const close = page.getByRole("button", { name: "关闭二级导航" });
  await expect(close).toBeVisible();
  await close.click();
  await expect(drawer).not.toBeVisible();
  await page.getByRole("button", { name: "项目导航", exact: true }).click();
  const mask = page.locator(".df-navigation-drawer .ant-drawer-mask");
  await expect(mask).toBeVisible();
  const maskBox = (await mask.boundingBox())!;
  await mask.click({ position: { x: maskBox.width - 2, y: maskBox.height / 2 } });
  await expect(drawer).not.toBeVisible();
  await expect(page.getByRole("button", { name: "项目导航", exact: true })).toBeVisible();

  await page.getByRole("link", { name: "平台设置", exact: true }).click();
  await expect(page).toHaveURL(/\/settings\/models(?:\?|$)/);
  await expect(page.getByRole("navigation", { name: "设置导航" })).not.toBeVisible();
  await page.getByRole("link", { name: "设置", exact: true }).click();
  await page.getByRole("link", { name: "账号", exact: true }).click();
  await expect(page).toHaveURL(/settings\/account/);
  await expect(page.getByRole("link", { name: "设置", exact: true })).toHaveAttribute(
    "aria-expanded",
    "false",
  );

  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
    .toBe(true);
});

test("mobile Production prioritizes the cross-scene overview and progressively discloses tools", async ({
  page,
}) => {
  await installProfessionalMock(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(`/projects/${PROJECT_ID}/production`);

  await expect(page.getByRole("heading", { level: 1, name: "制作进度" })).toBeVisible();
  const monitor = page.getByTestId("production-monitor");
  await expect(monitor).toBeVisible();
  await expect(page.getByRole("tab", { name: "作品进度", exact: true })).toHaveAttribute(
    "aria-selected",
    "true",
  );
  await expect(page.getByTestId("workflow-navigator")).not.toBeVisible();
  await expect(page.getByTestId("professional-workbench")).not.toBeVisible();

  const firstStat = await page
    .getByTestId("monitor-stats")
    .locator(":scope > div")
    .nth(0)
    .boundingBox();
  const secondStat = await page
    .getByTestId("monitor-stats")
    .locator(":scope > div")
    .nth(1)
    .boundingBox();
  expect(firstStat).not.toBeNull();
  expect(secondStat).not.toBeNull();
  expect(secondStat!.y).toBe(firstStat!.y);
  expect(secondStat!.x).toBeGreaterThan(firstStat!.x);

  const tableScroll = page.getByRole("region", { name: "跨场景状态表格" });
  const tableOverflow = await tableScroll.evaluate((element) => ({
    clientWidth: element.clientWidth,
    scrollWidth: element.scrollWidth,
  }));
  expect(tableOverflow.scrollWidth).toBeGreaterThan(tableOverflow.clientWidth);
  const sceneWorkspaceLink = page.getByRole("link", { name: /雨夜街口/ }).first();
  const sceneWorkspaceBox = await sceneWorkspaceLink.boundingBox();
  expect(sceneWorkspaceBox).not.toBeNull();
  expect(sceneWorkspaceBox!.x).toBeGreaterThanOrEqual(0);
  expect(sceneWorkspaceBox!.x + sceneWorkspaceBox!.width).toBeLessThanOrEqual(390);
  await expect(page.getByRole("columnheader", { name: "进入" })).toHaveCount(0);
  await expect(page.getByTestId("shot-timeline")).toHaveCount(0);

  await page.getByRole("tab", { name: "生成任务", exact: true }).click();
  await expect(monitor).not.toBeVisible();
  await expect(page.getByTestId("workflow-navigator")).toBeVisible();
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
    .toBe(true);
});

test("mobile Review keeps the keyframe and normalized annotation surface inside the workspace", async ({
  page,
}) => {
  const state = await installProfessionalMock(page);
  state.formalKeyframeArtifactId = "artifact-review-keyframe";
  state.annotations.push({
    id: "annotation-review-region",
    project_id: PROJECT_ID,
    shot_id: SHOT_ID,
    artifact_id: state.formalKeyframeArtifactId,
    target_kind: "image_region",
    note: "检查人物位置",
    x: "0.1",
    y: "0.2",
    width: "0.3",
    height: "0.4",
    time_start: null,
    time_end: null,
    created_at: "2026-09-13T00:00:00Z",
  });
  await page.route(`**/shots/${SHOT_ID}/workbench`, async (route) => {
    await route.fulfill({
      contentType: "application/json",
      body: JSON.stringify({
        shot: {
          id: SHOT_ID,
          formal_keyframe_artifact_id: state.formalKeyframeArtifactId,
          formal_video_artifact_id: null,
          duration_seconds: "5",
        },
      }),
    });
  });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(`/projects/${PROJECT_ID}/production`);
  await page.getByRole("button", { name: "项目导航", exact: true }).click();
  await page
    .getByRole("navigation", { name: "创作导航" })
    .getByRole("button", { name: "制作工具" })
    .click();
  await page
    .getByRole("navigation", { name: "创作导航" })
    .getByRole("link", { name: "审片确认", exact: true })
    .click();

  await expect(page).toHaveURL(`/projects/${PROJECT_ID}/review`);
  await expect(page.getByRole("heading", { level: 1, name: "审片确认" })).toBeVisible();
  const canvas = page.getByTestId("media-review-canvas");
  const image = page.getByRole("img", { name: "review target" });
  const region = page.getByTestId("review-region");
  await expect(canvas).toBeVisible();
  await expect(region).toHaveCount(1);
  await image.evaluate((element) => {
    const svg =
      '<svg xmlns="http://www.w3.org/2000/svg" width="736" height="1312"><rect width="736" height="1312" fill="#1d2530"/></svg>';
    (element as HTMLImageElement).src = `data:image/svg+xml,${encodeURIComponent(svg)}`;
  });
  await expect
    .poll(() => image.evaluate((element) => (element as HTMLImageElement).naturalWidth))
    .toBe(736);

  const geometry = await page.evaluate(() => {
    const main = document.querySelector("main")!;
    const canvasElement = document.querySelector<HTMLElement>(
      '[data-testid="media-review-canvas"]',
    )!;
    const imageElement = document.querySelector<HTMLImageElement>('img[alt="review target"]')!;
    const regionElement = document.querySelector<HTMLElement>('[data-testid="review-region"]')!;
    const canvasBox = canvasElement.getBoundingClientRect();
    const imageBox = imageElement.getBoundingClientRect();
    const regionBox = regionElement.getBoundingClientRect();
    return {
      mainFits: main.scrollWidth <= main.clientWidth,
      pageFits: document.documentElement.scrollWidth <= document.documentElement.clientWidth,
      canvas: { x: canvasBox.x, y: canvasBox.y, width: canvasBox.width, right: canvasBox.right },
      image: {
        x: imageBox.x,
        y: imageBox.y,
        width: imageBox.width,
        height: imageBox.height,
        right: imageBox.right,
      },
      region: {
        x: regionBox.x,
        y: regionBox.y,
        width: regionBox.width,
        height: regionBox.height,
      },
      contentRight: main.getBoundingClientRect().right,
    };
  });
  expect(geometry.mainFits).toBe(true);
  expect(geometry.pageFits).toBe(true);
  expect(geometry.canvas.width).toBeLessThan(736);
  expect(geometry.canvas.right).toBeLessThanOrEqual(geometry.contentRight);
  expect(geometry.image.width).toBeCloseTo(geometry.canvas.width, 1);
  expect(geometry.image.right).toBeLessThanOrEqual(geometry.contentRight);
  expect(geometry.image.width / geometry.image.height).toBeCloseTo(736 / 1312, 2);
  expect((geometry.region.x - geometry.canvas.x) / geometry.canvas.width).toBeCloseTo(0.1, 2);
  expect((geometry.region.y - geometry.canvas.y) / geometry.image.height).toBeCloseTo(0.2, 2);
  expect(geometry.region.width / geometry.canvas.width).toBeCloseTo(0.3, 2);
  expect(geometry.region.height / geometry.image.height).toBeCloseTo(0.4, 2);
});

test("global settings never adopt a remembered project and restore lobby filters", async ({
  page,
}) => {
  await installProfessionalMock(page);
  await page.goto("/?create=false&panel=workspace");
  await page.evaluate((id) => localStorage.setItem("dramaforge.last-project-id", id), PROJECT_ID);
  await page.getByRole("link", { name: "设置", exact: true }).click();
  await expect(page.getByRole("navigation", { name: "设置导航" })).toBeVisible();
  await expect(page.getByRole("link", { name: "项目设置", exact: true })).toHaveCount(0);
  await page.getByRole("link", { name: "账号", exact: true }).click();
  await page.reload();
  await page.getByRole("link", { name: "返回我的项目", exact: true }).first().click();
  await expect(page).toHaveURL(/panel=workspace/);
  await page.getByRole("link", { name: "我的项目", exact: true }).click();
  await expect(page.getByRole("heading", { name: "我的项目" })).toBeVisible();
  await expect(page).toHaveURL("/");
  await page.goBack();
  await expect(page).toHaveURL(/panel=workspace/);
  await page.goForward();
  await expect(page).toHaveURL("/");
});

test("settings activation reveals navigation without resetting the page, and returns to the exact scene", async ({
  page,
}) => {
  await installProfessionalMock(page);
  const scenePath = "/projects/" + PROJECT_ID + "/scenes/" + SCENE_ID;
  await page.goto(scenePath);
  await expect(page.getByTestId("scene-workspace")).toBeVisible();
  await page.getByRole("button", { name: "项目导航", exact: true }).click();
  await page.getByRole("link", { name: "平台设置", exact: true }).click();
  await expect(page.getByRole("navigation", { name: "设置导航" })).toBeVisible();
  await page.getByRole("link", { name: "账号", exact: true }).click();
  const settingsUrl = page.url();
  await page.getByRole("link", { name: "设置", exact: true }).click();
  await page.getByRole("link", { name: "设置", exact: true }).click();
  await expect(page).toHaveURL(settingsUrl);
  await expect(page.getByRole("navigation", { name: "设置导航" })).toBeVisible();
  await page.goBack();
  await expect(page).toHaveURL(/settings\/models/);
  await page.goForward();
  await expect(page).toHaveURL(settingsUrl);
  await page.reload();
  await page.getByRole("link", { name: "返回工作台", exact: true }).click();
  await expect(page).toHaveURL(scenePath);
});

test("production keeps risk filtering reachable across desktop widths", async ({
  browser,
  baseURL,
}) => {
  for (const width of [910, 1440]) {
    const context = await browser.newContext({ baseURL, viewport: { width, height: 900 } });
    const page = await context.newPage();
    try {
      const state = await installProfessionalMock(page);
      await page.goto(`/projects/${PROJECT_ID}/production`);
      await expect(page.getByTestId("production-monitor")).toBeVisible();
      await expect(page.getByTestId("monitor-stats").locator(":scope > div")).toHaveCount(4);
      await expect(page.getByTestId("professional-workbench")).not.toBeVisible();
      await expect(page.getByTestId("stat-completed")).not.toBeVisible();
      await expect(page.getByRole("tab", { name: "版本尝试", exact: true })).toHaveCount(0);
      await page.getByRole("tab", { name: "生成任务", exact: true }).click();
      await page.setViewportSize({ width: 700, height: 900 });
      await page.setViewportSize({ width, height: 900 });
      await page.getByRole("tab", { name: "作品进度", exact: true }).click();
      const risks = page.getByRole("radio", { name: "仅看风险" });
      await risks.locator("..").click();
      await expect(risks).toBeChecked();
      // Route restoration persists UI navigation, never production facts.
      expect(state.editing.requests.filter((request) => request.method !== "GET")).toEqual([
        {
          method: "PATCH",
          path: `/api/v1/projects/${PROJECT_ID}/workspace-state`,
          body: { state: { last_view: "production" } },
        },
      ]);
      await expect
        .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
        .toBe(true);
    } finally {
      await context.close();
    }
  }
});

test("new project keeps essentials visible and retains collapsed options without writes", async ({
  page,
}) => {
  const state = await installProfessionalMock(page);
  await page.goto("/?create=true");
  await expect(page.getByRole("region", { name: "新建项目" })).toBeVisible();
  await expect(page.getByLabel("项目名", { exact: true })).toBeFocused();
  await expect(page.getByLabel("新项目工作空间")).toHaveCount(0);
  await expect(page.getByLabel("想做什么", { exact: true })).toBeVisible();
  await expect(page.getByLabel("给谁看", { exact: true })).toBeVisible();
  await page.getByLabel("项目名", { exact: true }).fill("未提交的作品");
  const options = page.getByRole("button", { name: "作品规格与风格（可选）", exact: true });
  await options.focus();
  await page.keyboard.press("Enter");
  await selectValue(page.getByLabel("画幅", { exact: true }), "16:9");
  await options.click();
  await expect(page.getByLabel("画幅", { exact: true })).not.toBeVisible();
  await options.click();
  await expectSelectValue(page.getByLabel("画幅", { exact: true }), "16:9");
  await page.getByRole("button", { name: "取消", exact: true }).click();
  await expect(page.getByRole("region", { name: "新建项目" })).not.toBeVisible();
  await page.getByRole("button", { name: "新建项目", exact: true }).click();
  await expect(page.getByLabel("项目名", { exact: true })).toHaveValue("未提交的作品");
  await options.click();
  await expectSelectValue(page.getByLabel("画幅", { exact: true }), "16:9");
  expect(state.editing.requests.filter((request) => request.method !== "GET")).toEqual([]);
});

test("model settings activate models inside providers and add custom connections without categories", async ({
  page,
}) => {
  const state = await installProfessionalMock(page);
  await page.route("**/api/v1/provider-plugins", (route) =>
    route.fulfill({
      json: [
        {
          provider_type: "openai_compatible_media",
          protocol_profile: "openai_media_v1",
          display_name: "Fixture Provider",
          default_base_url: "https://fixture.invalid",
          kind: "media",
          implemented: true,
          auth_modes: ["bearer"],
          manual_model_ids: false,
          paid_capabilities: [],
          capabilities: ["auth_models"],
          model_list_path: "/models",
          models: [],
        },
        {
          provider_type: "litellm",
          protocol_profile: "openai_chat_v1",
          display_name: "LiteLLM / OpenAI 兼容文本服务",
          default_base_url: "http://litellm:4000",
          kind: "text",
          implemented: true,
          auth_modes: ["bearer"],
          manual_model_ids: false,
          paid_capabilities: [],
          capabilities: ["auth_models"],
          model_list_path: "/v1/models",
          models: [],
        },
      ],
    }),
  );
  await page.route(`**/api/v1/workspaces/${WORKSPACE_ID}/provider-connections`, (route) =>
    route.fulfill({ json: [] }),
  );
  await page.goto("/settings/models");
  await expect(page.getByRole("tab")).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "供应商" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "默认模型" })).toHaveCount(0);
  await expect(page.getByLabel("文本模型")).toHaveCount(0);
  const llmConfig = page.getByRole("region", { name: "LLM 配置", exact: true });
  await expect(llmConfig).toBeVisible();
  await expect(llmConfig.getByLabel("真实模型 ID", { exact: true })).toBeVisible();
  await expect(llmConfig.getByRole("button", { name: "保存 LLM 配置" })).toBeVisible();

  await page.getByTestId("add-provider").click();
  const dialog = page.getByTestId("add-provider-dialog");
  await expect(dialog.getByRole("navigation", { name: "选择供应商" })).toHaveCount(0);
  await expect(dialog.getByLabel("连接名称")).toHaveValue("");
  await expect(dialog.getByLabel("服务地址")).toHaveValue("");
  await dialog.getByLabel("服务地址").fill("https://example.invalid/unsaved");
  await expect(dialog.getByRole("button", { name: "连接并读取模型" })).toBeDisabled();
  await dialog.getByLabel("API Key").fill("sk-unsaved");
  await expect(dialog.getByRole("button", { name: "连接并读取模型" })).toBeEnabled();
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
  expect(state.editing.requests.filter((request) => request.method !== "GET")).toEqual([]);
});

test("production request failure is not presented as an empty successful project", async ({
  page,
}) => {
  await installProfessionalMock(page);
  await page.route(`**/api/v1/projects/${PROJECT_ID}/scenes`, (route) =>
    route.fulfill({ status: 503, json: { detail: "Unavailable" } }),
  );
  await page.goto(`/projects/${PROJECT_ID}/production`);
  await expect(page.getByText("正在读取场景制作进度…")).toBeVisible();
  await expect(page.getByTestId("stat-formal-videos")).toHaveText("—");
  await expect(page.getByText("无法读取场景，请重试；这不代表项目中没有场景。")).toBeVisible({
    timeout: 15000,
  });
  await expect(page.getByRole("button", { name: "重新读取状态" })).toBeVisible();
  await expect(page.getByText("尚无场景。请在场景工作区创建场景与镜头。")).toHaveCount(0);
});
