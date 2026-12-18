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

test("the project lobby and the knowledge library are the global navigation entries", async ({
  page,
}) => {
  await installProfessionalMock(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/");
  await expect(page.getByRole("article", { name: "统一创作主链验收" })).toBeVisible();
  const navigation = page.getByRole("navigation", { name: "全局导航" });
  await expect(navigation.getByRole("link")).toHaveCount(2);
  await expect(navigation.getByRole("link", { name: "项目大厅" })).toHaveAttribute(
    "aria-current",
    "page",
  );
  await expect(page.getByText("服务就绪", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "设置", exact: true })).toBeVisible();
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth))
    .toBeLessThanOrEqual(392);
});

test("keyboard opens project tools and returns to the same studio and shot", async ({ page }) => {
  const state = await installProfessionalMock(page);
  await page.goto(`/projects/${PROJECT_ID}?sceneId=${SCENE_ID}&shotId=${SHOT_ID}`);
  await expect(page.getByTestId("project-workspace")).toBeVisible();
  await expect(page.getByRole("navigation", { name: "项目工具" }).getByRole("button")).toHaveText([
    "剧本精修",
    "项目资料",
    "素材",
    "审片",
    "字幕与剪辑",
    "制作进度",
  ]);
  const trigger = page.getByRole("button", { name: "剧本精修", exact: true });
  await trigger.focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/tool=script/);
  await expect(page.getByRole("dialog").last()).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page).not.toHaveURL(/tool=script/);
  expect(new URL(page.url()).searchParams.get("shotId")).toBe(SHOT_ID);
  await expect(trigger).toBeFocused();
  expect(state.editing.requests.filter((request) => request.method !== "GET")).toEqual([]);
});

test("global settings do not adopt a remembered project", async ({ page }) => {
  const state = await installProfessionalMock(page);
  await page.addInitScript(
    (projectId) => localStorage.setItem("dramaforge.last-project-id", projectId),
    PROJECT_ID,
  );
  await page.goto("/?settings=models");
  const settings = page.getByTestId("global-settings-drawer");
  await expect(
    settings.getByRole("navigation", { name: "设置分类" }).getByRole("button"),
  ).toHaveText(["账号", "工作空间", "模型", "系统运维"]);
  await expect(settings.getByTestId("model-settings-page")).toBeVisible();
  await expect(settings.getByRole("button", { name: "当前项目模型" })).toHaveCount(0);
  await expect(settings.getByTestId("project-settings-page")).toHaveCount(0);
  await expect(page).toHaveURL("/?settings=models");
  expect(state.editing.requests.filter((request) => request.method !== "GET")).toEqual([]);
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
  await page.goto(`/projects/${PROJECT_ID}?sceneId=${SCENE_ID}&shotId=${SHOT_ID}`);
  await page.getByRole("button", { name: "审片", exact: true }).click();
  await expect(page).toHaveURL(/tool=review/);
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
    const canvasElement = document.querySelector<HTMLElement>(
      '[data-testid="media-review-canvas"]',
    )!;
    const imageElement = document.querySelector<HTMLImageElement>('img[alt="review target"]')!;
    const regionElement = document.querySelector<HTMLElement>('[data-testid="review-region"]')!;
    const main = canvasElement.closest<HTMLElement>('[role="dialog"]')!;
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

test("production keeps risk filtering reachable across desktop widths", async ({
  browser,
  baseURL,
}) => {
  for (const width of [910, 1440]) {
    const context = await browser.newContext({ baseURL, viewport: { width, height: 900 } });
    const page = await context.newPage();
    try {
      const state = await installProfessionalMock(page);
      await page.goto(`/projects/${PROJECT_ID}?tool=production`);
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
      expect(state.editing.requests.filter((request) => request.method !== "GET")).toEqual([]);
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
  await page.goto("/?settings=models");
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
  await page.goto(`/projects/${PROJECT_ID}?tool=production`);
  await expect(page.getByText("正在读取场景制作进度…")).toBeVisible();
  await expect(page.getByTestId("stat-formal-videos")).toHaveText("—");
  await expect(page.getByText("无法读取场景，请重试；这不代表项目中没有场景。")).toBeVisible({
    timeout: 15000,
  });
  await expect(page.getByRole("button", { name: "重新读取状态" })).toBeVisible();
  await expect(page.getByText("尚无场景。请在场景工作区创建场景与镜头。")).toHaveCount(0);
});
