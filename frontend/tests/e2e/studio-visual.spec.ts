import { expect, test } from "@playwright/test";
import { installProfessionalMock, PROJECT_ID, SCENE_ID, SHOT_ID } from "./professional-mocks";

test("project tools remain reachable from the same workbench without changing the conversation", async ({
  page,
}) => {
  const state = await installProfessionalMock(page);
  const project = `/projects/${PROJECT_ID}`;
  await page.setViewportSize({ width: 919, height: 900 });
  await page.goto(project);
  const tools = page.getByRole("navigation", { name: "项目工具" });
  const draft = page.getByRole("textbox", { name: "给导演的想法" });
  await draft.fill("不应因切换项目工具而消失");
  for (const [name, tool, ready] of [
    ["项目资料", "materials", () => page.getByRole("region", { name: "资料目录" })],
    ["剧本精修", "script", () => page.getByRole("heading", { name: "故事剧本", exact: true })],
    ["素材", "assets", () => page.getByLabel("资产名称过滤")],
    ["审片", "review", () => page.getByRole("combobox", { name: "当前镜头" })],
    ["字幕与剪辑", "editing", () => page.getByTestId("create-edit-session")],
    ["制作进度", "production", () => page.getByRole("region", { name: "作品进度摘要" })],
  ] as const) {
    const action = tools.getByRole("button", { name, exact: true });
    await action.press("Enter");
    await expect(page).toHaveURL(`${project}?tool=${tool}`);
    const dialog = page.getByRole("dialog", { name, exact: true });
    await expect(dialog).toBeVisible();
    await expect(ready()).toBeVisible();
    await expect(dialog.getByRole("button", { name: "关闭", exact: true })).toBeInViewport();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(
      919,
    );
    await page.keyboard.press("Escape");
    await expect(dialog).toBeHidden();
    await expect(page).toHaveURL(project);
    await expect(draft).toHaveValue("不应因切换项目工具而消失");
  }
  expect(state.editing.requests.filter(({ method }) => method !== "GET")).toEqual([]);
});

const cases = [
  "/",
  "/?settings=models",
  "/?settings=account",
  "/?settings=workspace",
  `/projects/${PROJECT_ID}`,
  ...["script", "assets", "materials", "production", "review", "editing"].map(
    (tool) => `/projects/${PROJECT_ID}?tool=${tool}`,
  ),
];

for (const path of cases) {
  test(`shared visual tokens and no horizontal overflow at ${path}`, async ({ page }) => {
    await installProfessionalMock(page);
    await page.goto(path);
    await expect(page.getByTestId("workstation-shell")).toBeVisible();
    if (path.includes("settings="))
      await expect(page.getByTestId("global-settings-drawer")).toBeVisible();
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
      await expect
        .poll(() => page.evaluate(() => document.documentElement.scrollWidth))
        .toBeLessThanOrEqual(width);
    }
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
  // Review only accepts a formal artifact of the shot as its explicit target.
  state.formalKeyframeArtifactId = ids[1];
  page.on("request", (req) => {
    if (req.method() === "POST" && req.url().includes("/api/"))
      writes.push(new URL(req.url()).pathname);
  });
  await page.goto(`/projects/${PROJECT_ID}?sceneId=${SCENE_ID}&shotId=${SHOT_ID}`);
  const screen = page.getByRole("region", { name: "作品放映台" });
  await screen.getByRole("button", { name: "候选对比", exact: true }).click();
  for (const id of ids) {
    await screen.getByTestId(`shot-candidate-select-${id}`).click();
    await expect(screen.getByTestId(`shot-candidate-preview-${id}`)).toBeVisible();
  }
  const expectSamePair = async (section: typeof screen) => {
    await section.getByRole("button", { name: "比较同镜头候选", exact: true }).click();
    await expect(section.getByRole("img", { name: "当前候选图", exact: true })).toHaveAttribute(
      "src",
      new RegExp(ids[1]),
    );
    await expect(section.getByRole("img", { name: "对照候选图", exact: true })).toHaveAttribute(
      "src",
      new RegExp(ids[0]),
    );
  };
  await expectSamePair(screen);
  await page.goto(
    `/projects/${PROJECT_ID}?tool=review&sceneId=${SCENE_ID}&shotId=${SHOT_ID}` +
      `&artifactId=${ids[1]}&stage=formal_keyframe&reviewKind=identity`,
  );
  // The review surface is the tool drawer's workspace, not a named dialog.
  const review = page.getByTestId("review-workspace");
  await expect(review.getByRole("combobox", { name: "当前镜头" })).toBeVisible();
  await expectSamePair(review);
  expect(writes).toEqual([]);
});
