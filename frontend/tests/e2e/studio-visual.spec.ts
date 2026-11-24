import { expect, test } from "@playwright/test";
import { installProfessionalMock, PROJECT_ID } from "./professional-mocks";

test("overview navigation can be folded and reopened by mouse and keyboard", async ({ page }) => {
  await installProfessionalMock(page);
  await page.setViewportSize({ width: 949, height: 820 });
  await page.goto("/projects/" + PROJECT_ID);
  const project = page.getByRole("region", { name: "项目概览" });
  const fold = page.getByRole("button", { name: "收起项目导航" });
  const reopen = page.getByRole("button", { name: "项目导航", exact: true });
  const compose = page.getByRole("textbox", { name: "给导演的想法" });
  await expect(project).toBeVisible();
  await compose.fill("尚未发送的草稿");
  for (const width of [949, 1440]) {
    await page.setViewportSize({ width, height: 820 });
    await expect(fold).toBeInViewport();
    const box = await fold.boundingBox();
    const sidebar = await page.getByRole("complementary", { name: "二级导航" }).boundingBox();
    expect(box!.x + box!.width).toBeLessThanOrEqual(sidebar!.x + sidebar!.width + 1);
    await fold.click();
    await expect(reopen).toBeFocused();
    await expect(reopen).toHaveAttribute("aria-expanded", "false");
    await reopen.press("Enter");
    await expect(fold).toBeFocused();
    await fold.press("Space");
    await expect(reopen).toBeFocused();
    await reopen.click();
    await expect(fold).toBeVisible();
    await expect(compose).toHaveValue("尚未发送的草稿");
    await expect(project).toBeVisible();
  }
});

const routes = [
  "/",
  "/settings/models",
  "/settings/account",
  "/settings/workspaces",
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
    if (path === "/settings/workspaces")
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
    expect(theme).toEqual({ control: "6px", card: "10px", canvas: "#111315" });
    for (const width of [1440, 900, 390]) {
      await page.setViewportSize({ width, height: 900 });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(
        true,
      );
    }
    await page.emulateMedia({ reducedMotion: "reduce" });
    const nav = page
      .locator(path.startsWith("/projects/") ? ".institution-brandbar a" : ".df-primary-sidebar a")
      .first();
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
  await page.goto("/projects/" + PROJECT_ID + "/assets");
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
  await page.goto("/projects/" + PROJECT_ID + "/assets");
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
