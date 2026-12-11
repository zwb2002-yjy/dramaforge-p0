import { expect, test, type Locator } from "@playwright/test";
import { PROJECT_ID, WORKSPACE_ID, installProfessionalMock } from "./professional-mocks";

async function controlStyle(locator: Locator) {
  return locator.evaluate((element) => {
    const control = element.closest(".ant-select") ?? element;
    const s = getComputedStyle(control);
    return {
      height: control.getBoundingClientRect().height,
      font: s.fontSize,
    };
  });
}

async function surfaceStyle(locator: Locator) {
  return locator.evaluate((element) => {
    const s = getComputedStyle(element);
    return {
      radius: s.borderRadius,
      border: s.borderColor,
      padding: s.padding,
      shadow: s.boxShadow,
      background: s.backgroundColor,
    };
  });
}

test("real creation, model and script forms use one control recipe across lazy route loads", async ({
  page,
}) => {
  const state = await installProfessionalMock(page);
  await page.route("**/api/v1/workspaces", (route) =>
    route.fulfill({ json: [{ id: WORKSPACE_ID, name: "我的工作空间" }] }),
  );
  await page.route("**/api/v1/creative-capabilities/catalog", (route) =>
    route.fulfill({
      json: { genres: [], styles: [], shot_languages: [], quality_policies: [], skills: [] },
    }),
  );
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
          paid_capabilities: [],
          capabilities: ["auth_models"],
          model_list_path: "/models",
          models: [],
        },
      ],
    }),
  );
  await page.route(`**/api/v1/workspaces/${WORKSPACE_ID}/projects`, (route) =>
    route.fulfill({ json: [] }),
  );
  await page.goto("/");
  const emptyProjectsCard = page.getByRole("article").filter({ hasText: "当前空间暂无项目。" });
  const cardRecipe = await surfaceStyle(emptyProjectsCard);
  await page.goto("/?create=true");
  const creation = page.getByRole("region", { name: "新建项目" });
  const input = creation.getByLabel("项目名", { exact: true });
  const entryCard = page.locator(".df-entry-panel.df-card");
  await expect(entryCard.getByRole("region", { name: "新建项目" })).toBeVisible();
  await expect(entryCard.locator(".df-card")).toHaveCount(0);
  expect(await surfaceStyle(entryCard)).toEqual(cardRecipe);
  await creation.getByRole("combobox", { name: "作品类型" }).click();
  await page.getByRole("option", { name: "动画宣传片", exact: true }).click();
  await creation.getByRole("button", { name: "作品规格与风格（可选）" }).click();
  const select = creation.getByLabel("画幅", { exact: true });
  await expect(input).toHaveClass(/ant-input/);
  await expect(
    select.locator("xpath=ancestor::*[contains(@class, 'ant-select')][1]"),
  ).toBeVisible();
  const expected = await controlStyle(input);
  expect(expected.height).toBe(40);
  // Text inputs and the library's popup selectors keep the same control geometry.
  expect(await controlStyle(select)).toEqual(expected);
  await expect(input).toBeEnabled();
  await input.focus();
  await expect(input).toBeFocused();
  expect(await input.evaluate((el) => getComputedStyle(el).boxShadow)).not.toBe("none");
  const primaryContrast = () =>
    creation.getByRole("button", { name: "创建并进入工作台", exact: true }).evaluate((element) => {
      const style = getComputedStyle(element);
      const luminance = (color: string) =>
        color
          .match(/[\d.]+/g)!
          .slice(0, 3)
          .map(Number)
          .map((channel) => {
            const value = channel / 255;
            return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
          })
          .reduce((sum, value, index) => sum + value * [0.2126, 0.7152, 0.0722][index], 0);
      const text = luminance(style.color),
        background = luminance(style.backgroundColor);
      return (Math.max(text, background) + 0.05) / (Math.min(text, background) + 0.05);
    });
  await expect.poll(primaryContrast).toBeGreaterThanOrEqual(4.5);

  await page.goto("/?settings=models");
  await expect(page.getByLabel("文本模型", { exact: true })).toHaveCount(0);
  await page.getByTestId("add-provider").click();
  const address = page.getByTestId("add-provider-dialog").getByLabel("服务地址");
  await expect(address).toHaveClass(/ant-input/);
  await expect.poll(() => controlStyle(address)).toEqual(expected);
  await page.keyboard.press("Escape");
  await page.goto(`/projects/${PROJECT_ID}?tool=script`);
  await page.getByRole("button", { name: "手工编辑或导入" }).click();
  await expect(page.getByLabel("剧本文档名")).toHaveClass(/ant-input/);
  expect(await controlStyle(page.getByLabel("剧本文档名"))).toEqual(expected);
  await expect(page.getByLabel("剧本文本")).toHaveClass(/ant-input/);
  await expect(page.getByTestId("story-proposal-generate")).toHaveClass(/ant-btn/);
  await page.route(`**/api/v1/projects/${PROJECT_ID}/creative-capabilities/catalog`, (route) =>
    route.fulfill({
      json: {
        genres: [],
        styles: [],
        shot_languages: [],
        quality_policies: [],
        skills: [{ key: "identity", display_name: "角色一致性", description: "保持相貌一致" }],
      },
    }),
  );
  await page.goto(`/projects/${PROJECT_ID}?tool=production`);
  await page.getByRole("tab", { name: "导演手法", exact: true }).click();
  const advanced = page.getByTestId("creative-capabilities-panel").filter({ visible: true });
  expect(await controlStyle(advanced.getByLabel("风格", { exact: true }))).toEqual(expected);
  await advanced.getByText("镜头语言、质量与创作手法", { exact: true }).click();
  const checkbox = advanced.getByRole("checkbox", { name: "角色一致性", exact: true });
  await expect(checkbox).toHaveClass(/ant-checkbox-input/);
  const checkboxBox = (await checkbox.boundingBox())!;
  expect(checkboxBox.width).toBeGreaterThanOrEqual(16);
  expect(checkboxBox.height).toBe(checkboxBox.width);
  await checkbox.locator("xpath=ancestor::label[1]").click();
  await expect(checkbox).toBeChecked();
  for (const width of [1280, 390]) {
    await page.setViewportSize({ width, height: 844 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(
      true,
    );
  }
  // Navigating between form surfaces does not create or change creative facts.
  expect(
    state.editing.requests.filter(
      (r) => r.method !== "GET" && !r.path.endsWith("/workspace-state"),
    ),
  ).toEqual([]);
});

test("page headings use shared typography and keyboard tab navigation retains drafts", async ({
  page,
}) => {
  test.setTimeout(60_000);
  const state = await installProfessionalMock(page);
  await page.route("**/api/v1/workspaces", (route) =>
    route.fulfill({ json: [{ id: WORKSPACE_ID, name: "我的工作空间" }] }),
  );
  await page.route(`**/api/v1/workspaces/${WORKSPACE_ID}/projects`, (route) =>
    route.fulfill({ json: [] }),
  );
  await page.route(`**/api/v1/projects/${PROJECT_ID}/creative-capabilities/catalog`, (route) =>
    route.fulfill({
      json: {
        genres: [],
        styles: [],
        shot_languages: [],
        quality_policies: [],
        skills: [{ key: "identity", display_name: "角色一致性", description: "保持相貌一致" }],
      },
    }),
  );
  for (const [path, title] of [
    ["/", "项目大厅"],
    ["/?create=true", "新建项目"],
    [`/projects/${PROJECT_ID}?tool=script`, "故事剧本"],
    [`/projects/${PROJECT_ID}?tool=assets`, "项目资产"],
    [`/projects/${PROJECT_ID}`, "项目工作台"],
    [`/projects/${PROJECT_ID}?tool=production`, "制作进度"],
    [`/projects/${PROJECT_ID}?tool=review`, "审片确认"],
    [`/projects/${PROJECT_ID}?tool=editing`, "剪辑成片"],
  ]) {
    await page.goto(path);
    const heading = page.getByRole("heading", { level: 1, name: title, exact: true });
    await expect(heading).toBeVisible();
    await expect(page.getByRole("heading", { level: 1 })).toHaveCount(1);
    // The lobby is a hero surface; it keeps its own larger title size.
    const sizeToken = "--df-page-title-size";
    const hero = path === "/";
    const { actual, expected } = await heading.evaluate((element, token) => {
      function typography(node: Element) {
        const style = getComputedStyle(node);
        return { font: style.fontFamily, size: style.fontSize, weight: style.fontWeight };
      }
      const baseline = document.createElement("span");
      baseline.style.fontFamily = "var(--df-font-sans)";
      baseline.style.fontSize = `var(${token})`;
      baseline.style.fontWeight = "var(--df-weight-semibold)";
      document.body.append(baseline);
      const expected = typography(baseline);
      baseline.remove();
      return { actual: typography(element), expected };
    }, sizeToken);
    if (!hero) expect(actual, `heading typography on ${path}`).toEqual(expected);
  }
  // The settings drawer keeps the page h1 and titles itself with h2.
  await page.goto("/?settings=models");
  await expect(
    page.getByRole("heading", { level: 2, name: "模型设置", exact: true }),
  ).toBeVisible();
  await expect(page.getByRole("heading", { level: 1 })).toHaveCount(1);

  await page.goto(`/projects/${PROJECT_ID}?tool=production`);
  const tabs = page.getByRole("region", { name: "制作内容", exact: true }).getByRole("tab");
  const first = tabs.filter({ hasText: "作品进度" });
  await first.focus();
  await page.keyboard.press("ArrowRight");
  await expect(tabs.filter({ hasText: "生成任务" })).toBeFocused();
  const methods = tabs.filter({ hasText: "导演手法" });
  await methods.click();
  await expect(methods).toHaveAttribute("aria-selected", "true");
  const advanced = page.getByTestId("creative-capabilities-panel").filter({ visible: true });
  await advanced.getByText("镜头语言、质量与创作手法", { exact: true }).click();
  const draft = advanced.getByRole("checkbox", { name: "角色一致性", exact: true });
  await draft.locator("xpath=ancestor::label[1]").click();
  await expect(draft).toBeChecked();
  await methods.focus();
  await page.keyboard.press("Home");
  await expect(first).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(first).toHaveAttribute("aria-selected", "true");
  await page.keyboard.press("End");
  await expect(methods).toBeFocused();
  await page.keyboard.press("Space");
  await expect(methods).toHaveAttribute("aria-selected", "true");
  await expect(draft).toBeChecked();
  await expect(page.getByRole("tab", { name: "版本尝试" })).toHaveCount(0);
  expect(
    state.editing.requests.filter(
      (request) => request.method !== "GET" && !request.path.endsWith("/workspace-state"),
    ),
  ).toEqual([]);
});
