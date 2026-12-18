import { expect, test } from "@playwright/test";
import { installProfessionalMock } from "./professional-mocks";

test("the cultural library opens to a catalogue and reader, and edits only on request", async ({
  page,
}) => {
  await installProfessionalMock(page);
  const entry = {
    id: "11111111-aaaa-4aaa-8aaa-111111111111",
    current_revision_id: "22222222-aaaa-4aaa-8aaa-222222222222",
    kind: "person",
    publication_status: "published",
    shared_content_state: "complete",
    title: "古桥匠人",
    summary: "桥东的匠人",
    version: 2,
    allowed_uses: ["research"],
  };
  const revision = {
    id: entry.current_revision_id,
    entry_id: entry.id,
    title: entry.title,
    number: 2,
    operation: "publish",
    publication_status: "published",
    shared_content_state: "complete",
    allowed_uses: entry.allowed_uses,
    body: { schema_version: 1, display_name: "张师傅", description: "在桥东修整青石。" },
    public_source_notes: [],
  };
  const writes: string[] = [];
  const item = {
    source_id: entry.id,
    revision_id: revision.id,
    title: entry.title,
    tags: ["古桥"],
    kind: "knowledge",
    scope: "institution",
    permission: "ai_reference",
    permission_revision: 1,
    has_original: false,
    can_edit: true,
    version: entry.version,
    status: "published",
  };
  const passage = {
    ...item,
    chunk_id: "archived-passage",
    chunk_index: 0,
    locator: { kind: "section", section: "正文" },
    text: "在桥东修整青石。",
    content_hash: "a".repeat(64),
  };
  await page.route("**/api/v1/library/items?**", (route) =>
    route.fulfill({ json: { items: [item], total: 1, next_offset: null } }),
  );
  await page.route("**/api/v1/library/items/*/revisions/*/chunks?**", (route) =>
    route.fulfill({ json: { items: [passage], total: 1, next_offset: null } }),
  );
  await page.route("**/api/v1/library/search?**", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/v1/knowledge/entries**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (request.method() !== "GET") {
      writes.push(request.method());
      return route.fulfill({ status: 405 });
    }
    if (url.pathname.endsWith("/revisions"))
      return route.fulfill({ json: { items: [revision], total: 1, next_offset: null } });
    if (url.pathname.endsWith(entry.id)) return route.fulfill({ json: entry });
    const items =
      url.searchParams.get("status") === "published" && !url.searchParams.get("q") ? [entry] : [];
    return route.fulfill({ json: { items, total: items.length, next_offset: null } });
  });
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/knowledge");
  const catalogue = page.getByRole("region", { name: "资料目录", exact: true });
  const reader = page.getByRole("region", { name: "资料阅读" });
  await expect(reader.getByText("在桥东修整青石。")).toBeVisible();
  await expect(reader.getByLabel("正文")).toHaveCount(0);
  const [catalogueBox, readerBox] = await Promise.all([
    catalogue.boundingBox(),
    reader.boundingBox(),
  ]);
  expect(catalogueBox!.x + catalogueBox!.width).toBeLessThanOrEqual(readerBox!.x + 1);
  await page.getByRole("button", { name: "写条目", exact: true }).click();
  await page.getByRole("textbox", { name: "标题", exact: true }).fill("待核对的草稿");
  await page
    .getByRole("dialog", { name: "写知识条目" })
    .getByRole("button", { name: "取消", exact: true })
    .click();
  await expect(reader.getByRole("heading", { name: entry.title })).toBeVisible();
  await reader.getByRole("button", { name: "编辑条目" }).click();
  const editor = page.getByRole("dialog", { name: "编辑知识条目" });
  await expect(editor.getByLabel("正文")).toHaveValue("张师傅");
  await page.keyboard.press("Escape");
  await expect(editor).toBeHidden();
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByRole("searchbox", { name: "搜索资料" }).fill("无匹配");
  await page.getByRole("button", { name: "搜索", exact: true }).click();
  await expect(catalogue.getByText("没有找到相关片段。")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(writes).toEqual([]);
});
