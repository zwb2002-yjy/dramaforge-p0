import { expect, test, type Page } from "@playwright/test";
import { installProfessionalMock, PROJECT_ID, SCENE_ID, SHOT_ID } from "./professional-mocks";

test("hidden panels perform no reads for 60 seconds and retain an advanced draft", async ({
  page,
}) => {
  await installProgressMock(page);
  const reads = { experiments: 0, candidates: 0, workflow: 0, creative: 0, todos: 0 };
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/experiments")) reads.experiments += 1;
    if (path.endsWith("/model-candidates")) reads.candidates += 1;
    if (path.endsWith("/production-workflow/overview")) reads.workflow += 1;
    if (path.includes("/creative-capabilities/")) reads.creative += 1;
    if (path.endsWith("/production-todos")) reads.todos += 1;
  });
  await page.route("**/creative-capabilities/catalog", (route) =>
    route.fulfill({
      json: {
        genres: [
          { key: "noir", display_name: "黑色故事" },
          { key: "comedy", display_name: "喜剧" },
        ],
        styles: [],
        shot_languages: [],
        quality_policies: [],
        skills: [],
      },
    }),
  );
  await page.route("**/creative-capabilities/provenance?**", (route) =>
    route.fulfill({
      json: {
        target: "scene",
        creative_capabilities: { genre: { key: "noir" } },
      },
    }),
  );
  await page.goto(`/projects/${PROJECT_ID}?tool=production`);
  await expect(page.getByTestId("production-next-step")).toBeVisible();
  await page.clock.install();
  await page.clock.fastForward(60000);
  expect(reads.experiments).toBe(0);
  expect(reads.candidates).toBe(0);
  expect(reads.workflow).toBe(0);
  expect(reads.creative).toBe(0);
  await page.getByRole("tab", { name: "导演手法", exact: true }).click();
  const panel = page.getByTestId("creative-capabilities-panel").filter({ visible: true });
  const genre = panel.getByRole("combobox").first();
  await genre.click();
  await page.getByRole("option", { name: "喜剧", exact: true }).click();
  await expect(panel).toContainText("喜剧");
  await page.getByRole("tab", { name: "作品进度", exact: true }).click();
  const hiddenReads = reads.creative;
  await page.clock.fastForward(60000);
  expect(reads.creative).toBe(hiddenReads);
  expect(reads.experiments).toBe(0);
  await page.getByRole("tab", { name: "导演手法", exact: true }).click();
  await expect(panel).toContainText("喜剧");
  await expect.poll(() => reads.creative).toBeGreaterThan(hiddenReads);
});

async function installProgressMock(page: Page) {
  await page.addInitScript(() => {
    const sources: EventTarget[] = [];
    class TestEventSource extends EventTarget {
      constructor() {
        super();
        sources.push(this);
      }
      close() {
        sources.splice(sources.indexOf(this), 1);
      }
    }
    Object.defineProperty(window, "EventSource", { value: TestEventSource });
    (
      window as typeof window & { emitProductionNotice?: (data: unknown) => void }
    ).emitProductionNotice = (data: unknown) =>
      sources.forEach((source) =>
        source.dispatchEvent(
          new MessageEvent("production.facts.v1", { data: JSON.stringify(data) }),
        ),
      );
  });
  const state = await installProfessionalMock(page);
  state.formalKeyframeArtifactId = "artifact-keyframe-1";
  state.formalVideoArtifactId = "artifact-video-1";
  const progress = { videos: 1, sceneReads: 0, shotReads: 0 };
  const writes: string[] = [];
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (
      url.pathname.startsWith("/api/") &&
      !["GET", "HEAD", "OPTIONS"].includes(request.method()) &&
      // Resolving saved references is a read, despite using POST.
      !(
        request.method() === "POST" &&
        /^\/api\/v1\/projects\/[^/]+\/shots\/[^/]+\/references\/resolve$/.test(url.pathname)
      ) &&
      // Existing navigation persistence changes only UserProjectPreference,
      // not production facts. All other writes remain forbidden here.
      !(
        request.method() === "PATCH" &&
        url.pathname === `/api/v1/projects/${PROJECT_ID}/workspace-state`
      )
    ) {
      writes.push(`${request.method()} ${url.pathname}`);
    }
    if (url.pathname === `/api/v1/projects/${PROJECT_ID}/shots`) progress.shotReads += 1;
  });
  await page.route(
    (url) => url.pathname === `/api/v1/projects/${PROJECT_ID}/scenes`,
    (route) => {
      progress.sceneReads += 1;
      return route.fulfill({
        json: [
          {
            id: SCENE_ID,
            episode_id: "episode-1",
            episode_number: 1,
            scene_number: 1,
            location_name: "雨夜街口",
            time_of_day: "night",
            synopsis: "",
            version: 1,
            shot_count: 2,
            formal_keyframe_count: 2,
            formal_video_count: progress.videos,
            risk_count: 0,
            pending_review_count: 0,
            generating_count: 0,
            failed_count: 0,
            unknown_count: 0,
            representative_artifact: null,
          },
        ],
      });
    },
  );
  return { progress, writes, errors };
}

async function rememberNavigation(page: Page) {
  await page.evaluate(() => {
    (window as typeof window & { __productionMarker?: string }).__productionMarker = "alive";
  });
}
async function expectClientNavigation(page: Page) {
  expect(
    await page.evaluate(
      () => (window as typeof window & { __productionMarker?: string }).__productionMarker,
    ),
  ).toBe("alive");
}

test("overview keeps primary progress ahead of details and shares aligned choice controls", async ({
  page,
}) => {
  const { writes, errors } = await installProgressMock(page);
  await page.goto(`/projects/${PROJECT_ID}?tool=production`);
  for (const width of [1440, 1024, 760]) {
    await page.setViewportSize({ width, height: 900 });
    await expect(page.getByRole("combobox", { name: "导演参与度" })).toHaveCount(0);
    const tabsBox = (await page
      .getByRole("region", { name: "制作内容", exact: true })
      .getByRole("tablist")
      .boundingBox())!;
    const monitorBox = (await page.getByTestId("production-monitor").boundingBox())!;
    expect(monitorBox.y - tabsBox.y - tabsBox.height).toBeLessThanOrEqual(24);
    for (const selector of [
      ".monitor-table th",
      ".monitor-scene-description",
      ".monitor-overview span",
      ".monitor-execution-status",
    ]) {
      expect(
        await page
          .locator(selector)
          .first()
          .evaluate((el) => parseFloat(getComputedStyle(el).fontSize)),
      ).toBeGreaterThanOrEqual(14);
    }
    expect(
      await page
        .locator(".monitor-table tbody tr strong")
        .first()
        .evaluate((el) => parseFloat(getComputedStyle(el).fontSize)),
    ).toBeGreaterThanOrEqual(15);
    await expect(page.getByTestId(`monitor-scene-${SCENE_ID}`)).toBeInViewport();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(
      true,
    );
  }
  const tabs = page.getByRole("region", { name: "制作内容", exact: true }).getByRole("tablist");
  await expect(
    tabs.locator(
      "xpath=ancestor::div[contains(concat(' ', normalize-space(@class), ' '), ' ant-tabs ')][1]",
    ),
  ).toHaveClass(/ant-tabs/);
  const filters = page.getByRole("radiogroup", { name: "场景状态筛选", exact: true });
  await expect(filters).toHaveClass(/ant-segmented/);
  const all = filters.getByRole("radio", { name: "全部场景", exact: true });
  await all.focus();
  await page.keyboard.press("ArrowRight");
  await expect(filters.getByRole("radio", { name: "未完成", exact: true })).toBeChecked();
  await page.keyboard.press("ArrowRight");
  await expect(filters.getByRole("radio", { name: "仅看风险", exact: true })).toBeChecked();
  await expect(page.getByText("当前没有带风险的场景；未完成制作请切换到“未完成”。")).toBeVisible();
  await page.keyboard.press("ArrowRight");
  await expect(all).toBeChecked();
  await expect(page.getByTestId(`monitor-scene-${SCENE_ID}`)).toBeVisible();
  await page.getByRole("tab", { name: "导演手法", exact: true }).click();
  const scopes = page.getByRole("radiogroup", { name: "修改范围", exact: true });
  await expect(scopes).toHaveClass(/ant-segmented/);
  await scopes.getByRole("radio", { name: "单个镜头", exact: true }).locator("..").click();
  await expect(page.getByRole("combobox", { name: "设置目标镜头", exact: true })).toBeVisible();
  expect(writes).toEqual([]);
  expect(errors).toEqual([]);
});

test("narrow desktop exposes incomplete scenes without production writes", async ({ page }) => {
  const { writes, errors } = await installProgressMock(page);
  await page.setViewportSize({ width: 760, height: 730 });
  await page.goto(`/projects/${PROJECT_ID}?tool=production`);
  const next = page.getByTestId("production-next-step");
  await expect(next).toContainText("还有 1 个镜头未确认正式视频");
  const action = next.getByRole("link", { name: "继续制作", exact: true });
  await expect(action).toHaveAttribute("href", `/projects/${PROJECT_ID}?sceneId=${SCENE_ID}`);
  await expect(action).toBeInViewport();
  await expect(page.getByTestId("stat-risks")).toHaveText("0");
  await expect(page.getByTestId(`monitor-scene-${SCENE_ID}`)).toContainText("1 / 2");
  await page.getByRole("radio", { name: "仅看风险", exact: true }).locator("..").click();
  await expect(page.getByText("当前没有带风险的场景；未完成制作请切换到“未完成”。")).toBeVisible();
  await page.getByRole("radio", { name: "未完成", exact: true }).locator("..").click();
  await expect(page.getByTestId(`monitor-scene-${SCENE_ID}`)).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await rememberNavigation(page);
  await action.click();
  await expect(page).toHaveURL(`/projects/${PROJECT_ID}?sceneId=${SCENE_ID}`);
  // The next-step link lands on the project page scoped to the scene; the scene
  // workspace opens from the screening room's explicit action.
  const screeningRoom = page.getByRole("region", { name: "作品放映台" });
  await screeningRoom.getByRole("button", { name: "制作镜头", exact: true }).click();
  await expect(page.getByTestId("scene-workspace")).toBeVisible();
  await expectClientNavigation(page);
  expect(writes).toEqual([]);
  expect(errors).toEqual([]);
});

test("production notices refresh formal counts and next step while retaining the read-only filter", async ({
  page,
}) => {
  const { progress, writes, errors } = await installProgressMock(page);
  await page.route("**/production-todos", (route) =>
    route.fulfill({
      json: {
        project_id: PROJECT_ID,
        counts: progress.videos === 1 ? { generating: 1 } : {},
        items:
          progress.videos === 1
            ? [
                {
                  shot_id: SHOT_ID,
                  scene_id: SCENE_ID,
                  shot_number: 1,
                  category: "generating",
                  stage: "video",
                  detail: "RUNNING",
                },
              ]
            : [],
        consistency_risks: [],
      },
    }),
  );
  await page.goto(`/projects/${PROJECT_ID}?tool=production`);
  await expect(page.getByTestId("production-next-step")).toContainText("未确认正式视频");
  const todos = page.getByTestId("production-todo-queue");
  await expect(todos.getByRole("link", { name: /镜头 1.*生成中/ })).toBeVisible();
  await page.getByRole("radio", { name: "未完成", exact: true }).locator("..").click();
  progress.videos = 2;
  await page.evaluate(
    ({ projectId, shotId }) => {
      (
        window as typeof window & { emitProductionNotice?: (data: unknown) => void }
      ).emitProductionNotice?.({
        topic: "production.facts.v1",
        project_id: projectId,
        payload: { notice: { kind: "formal_selected", shot_id: shotId } },
      });
    },
    { projectId: PROJECT_ID, shotId: SHOT_ID },
  );
  await expect(page.getByTestId("stat-formal-videos")).toHaveText("2", { timeout: 10000 });
  await expect(todos.getByText("当前分类没有待处理镜头。", { exact: true })).toBeVisible();
  await expect(page.getByRole("radio", { name: "未完成", exact: true })).toBeChecked();
  await expect(page.getByText("所有场景的正式产物均已齐备。")).toBeVisible();
  await expect(page.getByTestId("production-next-step")).not.toContainText("已导出成片");
  expect(progress.sceneReads).toBeGreaterThan(1);
  await expect.poll(() => progress.shotReads).toBeGreaterThan(1);
  await rememberNavigation(page);
  await page.getByRole("link", { name: "进入剪辑", exact: true }).click();
  await expect(page).toHaveURL(`/projects/${PROJECT_ID}?tool=editing`);
  await expectClientNavigation(page);
  expect(writes).toEqual([]);
  expect(errors).toEqual([]);
});

test("failed executions expand on demand and locate the shot without retrying", async ({
  page,
}) => {
  const { writes, errors } = await installProgressMock(page);
  await page.route(
    (url) => url.pathname === `/api/v1/projects/${PROJECT_ID}/production-summary`,
    (route) =>
      route.fulfill({
        json: {
          project_id: PROJECT_ID,
          total_runs: 1,
          completed_runs: 0,
          running_runs: 0,
          failed_runs: 1,
          artifact_count: 0,
          has_more_failures: false,
          stages: [],
          recent_failures: [
            {
              id: "failed-video",
              node_key: "video",
              status: "failed",
              attempt_no: 1,
              shot_id: SHOT_ID,
              execution_branch: "formal",
              experiment_id: null,
              result_artifact_id: null,
              created_at: "2026-09-19T00:00:00Z",
              error_code: null,
              error_summary: null,
            },
          ],
        },
      }),
  );
  await page.goto(`/projects/${PROJECT_ID}`);
  const screening = page.getByRole("region", { name: "作品放映台" });
  const filmMode = screening.getByRole("button", { name: "成片", exact: true });
  await filmMode.click();
  await expect(filmMode).toHaveAttribute("aria-pressed", "true");
  await page.getByRole("button", { name: "制作进度", exact: true }).click();
  await expect(page.getByTestId("stat-failed")).toHaveText("1");
  await expect(page.getByTestId("stat-risks")).toHaveText("0");
  const toggle = page.getByTestId("production-failures-disclosure").getByRole("button").first();
  await toggle.focus();
  await page.keyboard.press("Enter");
  const details = page.getByRole("region", { name: "失败执行详情" });
  await expect(details).toBeVisible();
  await expect(details).toContainText("不会自动重试");
  await details.evaluate(async (section) => {
    const collapse = section.closest(".ant-collapse");
    if (!collapse) throw new Error("Production failures disclosure is missing.");
    await Promise.all(
      collapse
        .getAnimations({ subtree: true })
        .map((animation) => animation.finished.catch(() => undefined)),
    );
  });
  await rememberNavigation(page);
  await details.getByRole("link", { name: /查看镜头 1/ }).click();
  await expect(page).toHaveURL(
    `/projects/${PROJECT_ID}?sceneId=${SCENE_ID}&shotId=${SHOT_ID}&focus=storyboard`,
  );
  await expect(page.getByRole("dialog", { name: "制作进度" })).toBeHidden();
  await expect(page.getByTestId("shot-strip")).toHaveAttribute("data-selected-shot-id", SHOT_ID);
  await expect(screening.getByRole("heading", { name: "第1镜", exact: true })).toBeVisible();
  await expectClientNavigation(page);
  expect(writes).toEqual([]);
  expect(errors).toEqual([]);
});
