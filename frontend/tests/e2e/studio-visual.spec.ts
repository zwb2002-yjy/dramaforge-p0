import { expect, test } from "@playwright/test";
import { installProfessionalMock, PROJECT_ID, SCENE_ID, WORKSPACE_ID } from "./professional-mocks";

test("overview navigation can be folded and reopened by mouse and keyboard", async ({ page }) => {
  await installProfessionalMock(page);
  await page.setViewportSize({ width: 949, height: 820 });
  await page.goto("/projects/" + PROJECT_ID);
  const project = page.getByRole("region", { name: "项目概览" });
  const brand = page.locator(".institution-brandbar");
  const toggle = brand.getByRole("button", { name: "项目导航", exact: true });
  const sidebar = page.getByRole("complementary", { name: "二级导航" });
  const director = page.getByRole("complementary", { name: "项目导演对话" });
  const compose = page.getByRole("textbox", { name: "给导演的想法" });
  await expect(project).toBeVisible();
  await compose.fill("尚未发送的草稿");
  for (const width of [949, 1440]) {
    await page.setViewportSize({ width, height: 820 });
    await expect(toggle).toBeInViewport();
    await expect(sidebar).toBeVisible();
    const barBox = (await brand.boundingBox())!;
    const sidebarBox = (await sidebar.boundingBox())!;
    const centerBox = (await project.boundingBox())!;
    const directorBox = (await director.boundingBox())!;
    expect(barBox.width).toBe(width);
    expect(barBox.height).toBeLessThanOrEqual(60);
    expect(sidebarBox.x).toBe(0);
    expect(sidebarBox.y).toBe(barBox.y + barBox.height);
    expect(centerBox.x).toBeGreaterThanOrEqual(sidebarBox.width);
    expect(directorBox.x).toBeGreaterThanOrEqual(centerBox.x + centerBox.width - 1);
    expect(centerBox.width).toBeGreaterThan(directorBox.width);
    expect(directorBox.width).toBeGreaterThan(sidebarBox.width);
    await toggle.click();
    await expect(toggle).toBeFocused();
    await expect(toggle).toHaveAttribute("aria-expanded", "false");
    await expect(sidebar).toBeHidden();
    await toggle.press("Enter");
    await expect(toggle).toBeFocused();
    await expect(sidebar).toBeVisible();
    await toggle.press("Space");
    await expect(toggle).toBeFocused();
    await expect(sidebar).toBeHidden();
    await toggle.click();
    await expect(sidebar).toBeVisible();
    await expect(compose).toHaveValue("尚未发送的草稿");
    await expect(project).toBeVisible();
  }
});

test("the institution workbench routes are reachable through their visible navigation", async ({
  page,
}) => {
  test.setTimeout(90_000);
  const state = await installProfessionalMock(page);
  const projectName = "统一创作主链验收";
  const project = `/projects/${PROJECT_ID}`;
  const apiProject = `/api/v1${project}`;
  const responseByPath: Record<string, unknown> = {
    "/api/v1/auth/bootstrap-status": { owner_initialized: true, registration_available: false },
    "/api/v1/workspaces": [{ id: WORKSPACE_ID, name: "创作空间" }],
    [`/api/v1/workspaces/${WORKSPACE_ID}/projects`]: [
      {
        id: PROJECT_ID,
        workspace_id: WORKSPACE_ID,
        name: projectName,
        stage: "production",
        aspect_ratio: "16:9",
      },
    ],
    "/api/v1/knowledge/entries": { items: [], total: 0 },
    [`${apiProject}/files`]: [],
    [`${apiProject}/source-capabilities`]: { formats: [] },
    [`${apiProject}/research-results`]: { items: [], total: 0 },
    [`${apiProject}/script`]: { document: null, episodes: [] },
  };
  await page.route(
    (url) => Object.hasOwn(responseByPath, url.pathname),
    async (route) => {
      if (route.request().method() !== "GET") return route.fallback();
      await route.fulfill({ json: responseByPath[new URL(route.request().url()).pathname] });
    },
  );
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.setViewportSize({ width: 919, height: 900 });
  await page.goto("/");

  const shell = page.getByTestId("workstation-shell");
  const brand = shell.locator(":scope > .institution-brandbar");
  const global = brand.getByRole("navigation", { name: "一级导航" });
  const navigation = shell.getByRole("navigation", { name: "创作导航" });
  const content = shell.locator(".qc-project-canvas");
  const director = shell.getByRole("complementary", { name: "项目导演对话" });

  async function expectLayout(inProject = true) {
    await expect(brand).toHaveCount(1);
    await expect(brand).toBeInViewport();
    await expect(brand.getByRole("link", { name: /DramaForge 机构版/ })).toBeVisible();
    await expect
      .poll(() => page.evaluate(() => document.documentElement.scrollWidth))
      .toBeLessThanOrEqual(919);
    if (inProject) {
      await expect(navigation).toBeVisible();
      await expect(director.getByRole("textbox", { name: "给导演的想法" })).toBeVisible();
      const [sideBox, centerBox, directorBox] = await Promise.all([
        shell.locator("#project-navigation").boundingBox(),
        content.boundingBox(),
        director.boundingBox(),
      ]);
      expect(sideBox!.x + sideBox!.width).toBeLessThanOrEqual(centerBox!.x + 1);
      expect(centerBox!.x + centerBox!.width).toBeLessThanOrEqual(directorBox!.x + 1);
      await expect(
        shell.getByTestId("project-workspace-shell").locator(":scope > header"),
      ).toHaveCount(0);
    }
  }

  await expect(page.getByRole("heading", { name: "我的项目" })).toBeVisible();
  await expectLayout(false);
  await page.getByRole("button", { name: `进入工作台 ${projectName}` }).click();
  await expect(page).toHaveURL(project);
  await expect(page.getByRole("region", { name: "项目概览" })).toBeVisible();
  await expect(page.getByRole("region", { name: "生成结果" })).toBeVisible();
  await expectLayout();

  await global.getByRole("link", { name: "文化知识库", exact: true }).click();
  await expect(page).toHaveURL("/knowledge");
  await expect(page.getByRole("complementary", { name: "知识库导航" })).toBeVisible();
  await expect(page.getByRole("region", { name: "知识条目" })).toBeVisible();
  await expect(page.getByRole("button", { name: "检索知识" })).toBeEnabled();
  await expectLayout(false);
  await global.getByRole("link", { name: "我的项目", exact: true }).click();
  await page.getByRole("button", { name: `进入工作台 ${projectName}` }).click();

  const checks = [
    {
      link: "资料",
      suffix: "/files",
      heading: "项目资料",
      control: content.getByRole("button", { name: "上传并在本机识别" }),
    },
    {
      link: "研究",
      suffix: "/research",
      heading: "文化研究",
      control: content.getByRole("button", { name: "保存研究条目" }),
    },
    {
      link: "内容",
      suffix: "/script",
      heading: "故事剧本",
      control: content.getByRole("textbox", { name: "故事方向" }),
    },
    {
      link: "素材",
      suffix: "/assets",
      heading: "项目资产",
      control: content.getByRole("button", { name: "新建素材设定" }),
    },
    {
      link: "交付",
      suffix: "/edit",
      heading: "剪辑成片",
      control: content.getByTestId("create-edit-session"),
    },
    {
      link: "分镜制作",
      suffix: "/scenes",
      heading: "分镜总览",
      control: content.getByRole("link", { name: /雨夜街口/ }),
    },
    {
      link: "制作进度",
      suffix: "/production",
      heading: "制作进度",
      control: content.getByRole("region", { name: "作品进度摘要" }),
    },
    {
      link: "审片确认",
      suffix: "/review",
      heading: "审片确认",
      control: content.getByRole("combobox", { name: "当前镜头" }),
    },
  ];

  for (const { link, suffix, heading, control } of checks) {
    const tool = navigation.getByRole("link", { name: link, exact: true });
    if (!(await tool.isVisible()))
      await navigation.getByRole("button", { name: "制作工具" }).click();
    await tool.click();
    await expect(page).toHaveURL(project + suffix);
    await expect(
      content.getByRole("heading", { level: 1, name: heading, exact: true }),
    ).toBeVisible();
    await expect(control).toBeVisible();
    const controlBox = (await control.boundingBox())!;
    expect(controlBox.x).toBeGreaterThanOrEqual(0);
    expect(controlBox.x + controlBox.width).toBeLessThanOrEqual(919);
    await expectLayout();
    if (suffix === "/scenes") {
      await control.click();
      await expect(page).toHaveURL(`${project}/scenes/${SCENE_ID}`);
      await expect(content.getByTestId("scene-workspace")).toBeVisible();
      await expectLayout();
    }
  }

  await global.getByRole("link", { name: "平台设置", exact: true }).click();
  await expect(page.getByRole("heading", { name: "模型设置", exact: true })).toBeVisible();
  await expect(page.getByTestId("add-provider")).toBeVisible();
  await global.getByRole("link", { name: "设置", exact: true }).click();
  await page
    .getByRole("navigation", { name: "设置导航" })
    .getByRole("link", { name: "账号", exact: true })
    .click();
  await expect(page.getByRole("region", { name: "当前账号" })).toContainText("项目创作者");
  await expect(page.getByTestId("logout-button")).toBeEnabled();
  await expectLayout(false);
  await page.getByRole("link", { name: "返回工作台", exact: true }).click();
  await expect(page).toHaveURL(`${project}/review`);
  await expectLayout();

  expect(errors).toEqual([]);
  expect(
    state.editing.requests.filter(
      ({ method, path }) =>
        method !== "GET" && !(method === "PATCH" && path.endsWith("/workspace-state")),
    ),
  ).toEqual([]);
});

const routes = [
  "/",
  "/?settings=models",
  "/?settings=account",
  "/?settings=workspace",
  ...["script", "assets", "scenes", "production", "review", "edit"].map(
    (view) => "/projects/" + PROJECT_ID + "/" + view,
  ),
];
for (const path of routes) {
  test("studio visual foundation and narrow layout: " + path, async ({ page }) => {
    await installProfessionalMock(page);
    await page.goto(path);
    await expect(page.locator(".df-page-header h1")).toBeVisible();
    // The shell heading appears before the lazy form and its initial autofocus.
    if (path === "/?settings=workspace")
      await expect(page.getByTestId("workspace-settings-page")).toBeVisible();
    const shell = page.locator(".df-shell-content");
    await expect(shell).toHaveCSS("background-image", "none");
    const theme = await page.evaluate(() => {
      const s = getComputedStyle(document.documentElement);
      return {
        control: s.getPropertyValue("--df-radius-control").trim(),
        card: s.getPropertyValue("--df-radius-container").trim(),
        canvas: s.getPropertyValue("--df-surface-0").trim(),
      };
    });
    expect(theme).toEqual({ control: "6px", card: "10px", canvas: "#0c1617" });
    for (const width of [1440, 900, 390]) {
      await page.setViewportSize({ width, height: 900 });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(
        true,
      );
    }
    await page.emulateMedia({ reducedMotion: "reduce" });
    const nav = page.locator(".institution-brandbar .studio-brand");
    // Return through the actual tab order, including routes with autofocus inputs.
    await nav.focus();
    await page.keyboard.press("Tab");
    await page.keyboard.press("Shift+Tab");
    await expect(nav).toBeFocused();
    await expect(nav).toHaveCSS("outline-style", "solid");
    expect(
      await nav.evaluate((el) => parseFloat(getComputedStyle(el).transitionDuration)),
    ).toBeLessThan(0.001);
  });
}

test("asset gallery keeps edits explicit, retains failed drafts and separates per-card inputs", async ({
  page,
}) => {
  const state = await installProfessionalMock(page);
  state.assets.push(
    ...["a", "b"].map((id) => ({
      id,
      project_id: PROJECT_ID,
      name: "雨夜的故事" + id,
      kind: "video",
      status: "active",
      version: 1,
      description: "",
      metadata: {},
      tags: ["雨夜"],
      created_at: "2026-09-18T00:00:00Z",
      updated_at: "2026-09-18T00:00:00Z",
    })),
  );
  let saves = 0;
  await page.route("**/assets/*/tags", async (route) => {
    saves++;
    if (saves === 1) {
      return route.fulfill({ status: 500, json: { detail: "test failure" } });
    }
    const assetId = new URL(route.request().url()).pathname.split("/").at(-2);
    const tags = (route.request().postDataJSON() as { tags: string[] }).tags;
    const asset = state.assets.find((item) => item.id === assetId);
    if (asset) asset.tags = tags;
    return route.fulfill({ json: tags });
  });
  await page.goto(`/projects/${PROJECT_ID}?tool=assets`);
  const cards = page.getByTestId("asset-card");
  await expect(cards).toHaveCount(2);
  await expect(cards.first().getByLabel("视频素材类型封面")).toBeVisible();
  await expect(cards.first().getByText("视频 · 第 1 版")).toBeVisible();
  await expect(cards.first().getByLabel("资产标签", { exact: true })).toBeHidden();
  expect(saves).toBe(0);
  for (const card of await cards.all()) await card.getByText("管理素材", { exact: true }).click();
  const first = cards.first().getByLabel("资产标签", { exact: true });
  const second = cards.nth(1).getByLabel("资产标签", { exact: true });
  expect(await first.getAttribute("list")).not.toBe(await second.getAttribute("list"));
  await first.fill("重逢");
  await cards.first().getByRole("button", { name: "保存", exact: true }).click();
  await expect(first).toHaveAttribute("placeholder", "标签保存失败");
  await expect(first).toHaveValue("重逢");
  await expect(cards.first().getByRole("alert")).toHaveText("标签保存失败，输入已保留。");
  await cards.first().getByRole("button", { name: "保存", exact: true }).click();
  await expect(first).toHaveValue("");
  expect(saves).toBe(2);
  // The successful save must mutate the mocked server state and be reflected
  // back to the card; a no-op 200 would make this e2e unable to detect a lost
  // tag write.
  await expect(cards.first().getByText("重逢", { exact: true })).toBeVisible();
  await second.fill("未保存标签");
  await cards.nth(1).getByText("管理素材", { exact: true }).click();
  await cards.nth(1).getByText("管理素材", { exact: true }).click();
  await expect(second).toHaveValue("未保存标签");
  await page.setViewportSize({ width: 390, height: 844 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("asset empty and failure states do not misrepresent loading or missing results", async ({
  page,
}) => {
  await installProfessionalMock(page);
  await page.goto(`/projects/${PROJECT_ID}?tool=assets`);
  await expect(page.getByRole("heading", { name: "故事的素材，从这里积累" })).toBeVisible();
  await page.getByLabel("资产名称过滤").fill("不存在");
  await expect(page.getByRole("heading", { name: "没有找到匹配的素材" })).toBeVisible();
  await page.getByRole("button", { name: "清除筛选" }).click();
  await expect(page.getByLabel("资产名称过滤")).toHaveValue("");
  await page.route("**/api/v1/projects/" + PROJECT_ID + "/assets", (route) =>
    route.fulfill({ status: 403, json: { detail: "forbidden" } }),
  );
  await page.reload();
  await expect(page.getByText(/无法读取资产/)).toBeVisible();
  await expect(page.locator(".df-empty-state")).toHaveCount(0);
});

test("the same two shot candidates remain comparable from the overview through review without a production write", async ({
  page,
}) => {
  const state = await installProfessionalMock(page);
  const ids = ["c0e1ec73-be55-4328-8a86-123456789001", "c0e1ec73-be55-4328-8a86-123456789002"];
  state.candidates = ids.map((artifact_id, index) => ({
    artifact_id,
    node_run_id: "run-" + index,
    node_key: "keyframe",
    stage: "image_keyframe",
    status: "completed",
    artifact_type: "image",
    mime_type: "image/png",
    storage_state: "available",
    content_hash: String(index + 1).repeat(64),
  }));
  const writes: string[] = [];
  page.on("request", (req) => {
    if (req.method() === "POST" && req.url().includes("/api/"))
      writes.push(new URL(req.url()).pathname);
  });
  await page.goto("/projects/" + PROJECT_ID);
  for (const surface of ["overview", "review"]) {
    if (surface === "review") {
      await page.locator('a[href*="/review?"]').filter({ hasText: "当前素材" }).click();
      await expect(page).toHaveURL(new RegExp("artifactId=" + ids[0]));
    }
    await page.getByRole("button", { name: "比较同镜头候选", exact: true }).click();
    await expect(page.getByRole("img", { name: "当前候选图", exact: true })).toHaveAttribute(
      "src",
      new RegExp(ids[0]),
    );
    await expect(page.getByRole("img", { name: "对照候选图", exact: true })).toHaveAttribute(
      "src",
      new RegExp(ids[1]),
    );
  }
  expect(writes).toEqual([]);
});
