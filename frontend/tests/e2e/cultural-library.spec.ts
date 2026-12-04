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
  await page.setViewportSize({ width: 919, height: 900 });
  await page.goto("/knowledge");
  const navigation = page.getByRole("complementary", { name: "知识库导航" });
  const catalogue = page.getByRole("region", { name: "知识条目", exact: true });
  const reader = page.getByRole("region", { name: "知识详情" });
  await expect(reader.getByText("在桥东修整青石。")).toBeVisible();
  await expect(reader.getByLabel("新版本内容")).toHaveCount(0);
  const [navBox, catalogueBox, readerBox] = await Promise.all(
    [navigation, catalogue, reader].map((item) => item.boundingBox()),
  );
  expect(navBox!.x + navBox!.width).toBeLessThanOrEqual(catalogueBox!.x + 1);
  expect(catalogueBox!.x + catalogueBox!.width).toBeLessThanOrEqual(readerBox!.x + 1);
  await page.getByRole("button", { name: "新建知识条目" }).click();
  await page.getByRole("textbox", { name: "标题", exact: true }).fill("待核对的草稿");
  await page.getByRole("button", { name: "返回条目" }).click();
  await expect(reader.getByRole("heading", { name: entry.title })).toBeVisible();
  await reader.getByRole("button", { name: "编辑新版本" }).click();
  await expect(reader.getByLabel("新版本内容")).toHaveValue("张师傅");
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByRole("textbox", { name: "知识关键词" }).fill("无匹配");
  await page.getByRole("button", { name: "检索知识" }).click();
  await expect(catalogue.getByText("未找到匹配的知识")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(writes).toEqual([]);
});
