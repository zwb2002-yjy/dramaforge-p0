import { expect, test } from "@playwright/test";
import { installProfessionalMock, PROJECT_ID, WORKSPACE_ID } from "./professional-mocks";

test("closing the provider dialog returns keyboard focus to its opening action", async ({
  page,
}) => {
  await installProfessionalMock(page);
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
          models: [],
        },
      ],
    }),
  );
  await page.goto("/?settings=models");
  const trigger = page.getByTestId("add-provider");
  for (const close of ["escape", "cancel", "button"]) {
    await trigger.click();
    const dialog = page.getByTestId("add-provider-dialog");
    await expect(dialog).toBeVisible();
    await dialog.getByLabel("服务地址").focus();
    if (close === "escape") await page.keyboard.press("Escape");
    else
      await dialog
        .getByRole("button", { name: close === "cancel" ? "取消" : "关闭", exact: true })
        .click();
    await expect(dialog).toBeHidden();
    await expect(trigger).toBeFocused();
  }
});

test("a submitted creation form freezes popup choices and retains its draft after a server error", async ({
  page,
}) => {
  await installProfessionalMock(page);
  await page.route("**/api/v1/workspaces", (route) =>
    route.fulfill({ json: [{ id: WORKSPACE_ID, name: "我的工作空间" }] }),
  );
  await page.route("**/api/v1/creative-capabilities/catalog", (route) =>
    route.fulfill({
      json: {
        genres: [{ key: "suspense", display_name: "悬疑" }],
        styles: [{ key: "real", display_name: "写实" }],
        shot_languages: [],
        quality_policies: [],
        skills: [],
      },
    }),
  );
  let release!: () => void;
  const pending = new Promise<void>((resolve) => {
    release = resolve;
  });
  const submissions: unknown[] = [];
  await page.route("**/api/v1/projects", async (route) => {
    if (route.request().method() !== "POST") return route.fallback();
    submissions.push(route.request().postDataJSON());
    await pending;
    await route.fulfill({ status: 409, json: { code: "FIXTURE", detail: "创建失败，请重试" } });
  });
  await page.goto("/?create=true");
  const creation = page.getByRole("region", { name: "新建项目", exact: true });
  await creation.getByLabel("项目名", { exact: true }).fill("保留我的故事");
  await creation.getByRole("combobox", { name: "作品类型", exact: true }).click();
  await page.getByRole("option", { name: "单集漫剧", exact: true }).click();
  await expect(creation.getByRole("textbox", { name: "想做什么" })).toBeVisible();
  await creation.getByRole("button", { name: "作品规格与风格（可选）", exact: true }).click();
  const genre = creation.getByRole("combobox", { name: "题材偏好", exact: true });
  await expect(genre).toBeEnabled();
  await creation.getByRole("button", { name: "创建并进入工作台", exact: true }).click();
  await expect.poll(() => submissions.length).toBe(1);
  await expect(creation.getByRole("button", { name: "正在创建…", exact: true })).toBeDisabled();
  for (const label of ["作品类型", "题材偏好", "画面风格"]) {
    const select = creation.getByRole("combobox", { name: label, exact: true });
    await expect(select).toBeDisabled();
    const root = select.locator(
      "xpath=ancestor::*[contains(concat(' ',normalize-space(@class),' '),' ant-select ')][1]",
    );
    await expect(root).toHaveClass(/ant-select-disabled/);
    const box = (await root.boundingBox())!;
    await page.mouse.click(box.x + box.width - 5, box.y + box.height / 2);
    await expect(page.locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden)")).toHaveCount(
      0,
    );
    await expect(root).toHaveAttribute(
      "data-selected-value",
      label === "作品类型" ? "single_comic" : "",
    );
  }
  release();
  await expect(creation.getByRole("alert")).toContainText("创建失败");
  await expect(genre).toBeEnabled();
  await expect(creation.getByLabel("项目名", { exact: true })).toHaveValue("保留我的故事");
  const nameBox = (await creation.getByLabel("项目名", { exact: true }).boundingBox())!;
  const ratioBox = (await creation
    .getByLabel("画幅", { exact: true })
    .locator("xpath=ancestor::*[contains(@class, 'ant-select')][1]")
    .boundingBox())!;
  expect(nameBox.width).toBeGreaterThan(ratioBox.width);
  expect(ratioBox.y).toBeGreaterThan(nameBox.y + nameBox.height);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(submissions).toEqual([
    {
      workspace_id: WORKSPACE_ID,
      name: "保留我的故事",
      work_type: "single_comic",
      creative_goal: "",
      audience: "",
      planned_duration_seconds: null,
      planned_episode_count: null,
      aspect_ratio: "9:16",
    },
  ]);
});

test("settings Escape restores the fixed trigger on five successive opens", async ({ page }) => {
  await installProfessionalMock(page);
  await page.goto(`/projects/${PROJECT_ID}`);
  const trigger = page.getByRole("button", { name: "设置", exact: true });
  const drawer = page.getByTestId("global-settings-drawer");
  for (let attempt = 0; attempt < 5; attempt++) {
    await trigger.click();
    await expect(drawer).toBeVisible();
    await drawer.getByRole("button", { name: "模型", exact: true }).focus();
    await page.keyboard.press("Escape");
    await expect(drawer).toBeHidden();
    await expect(trigger).toBeFocused();
  }
});

test("model and story confirmation actions use the library's primary variant", async ({ page }) => {
  await installProfessionalMock(page);
  await page.route("**/api/v1/model-slots", (route) =>
    route.fulfill({
      json: ["planning.brief", "planning.script", "planning.storyboard"].map((id) => ({
        id,
        display_name: id,
        capabilities: [],
        p0_scope: true,
      })),
    }),
  );
  await page.goto(`/projects/${PROJECT_ID}?settings=models&settingsProject=true`);
  await expect(page.getByRole("button", { name: "保存媒体默认", exact: true })).toHaveClass(
    /ant-btn-primary/,
  );
  await page.getByRole("button", { name: "语言模型", exact: true }).click();
  await expect(page.getByRole("button", { name: "保存语言模型", exact: true })).toHaveClass(
    /ant-btn-primary/,
  );
  await page.goto(`/projects/${PROJECT_ID}?tool=script`);
  await page.getByRole("button", { name: "手工编辑或导入" }).click();
  await expect(page.getByTestId("story-proposal-create")).toHaveClass(/ant-btn-primary/);
});
