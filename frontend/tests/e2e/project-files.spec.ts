import { expect, test } from "@playwright/test";
import { installProfessionalMock, PROJECT_ID } from "./professional-mocks";

test("the file reader keeps each selected original and confirms unlinking its fixed version", async ({
  page,
}) => {
  await installProfessionalMock(page);
  const path = `/api/v1/projects/${PROJECT_ID}`;
  const files = ["第一份资料.txt", "第二份资料.txt"].map((filename, index) => ({
    id: `source-${index}`,
    filename,
    revision_id: `revision-${index}`,
    content_version: 2,
    version: index + 3,
    byte_size: 140,
    status: "parsed",
    source_available: true,
  }));
  let unlinked = 0;
  await page.route("**/api/v1/library/items?**", (route) => {
    const visible = files
      .filter((file) => file.source_available)
      .map((file) => ({
        source_id: file.id,
        revision_id: file.revision_id,
        title: file.filename,
        scope: "project",
        kind: "project_file",
        permission: "ai_reference",
        permission_revision: 1,
        status: file.status,
        version: file.version,
        tags: [],
        has_original: true,
        can_edit: true,
      }));
    return route.fulfill({ json: { items: visible, total: visible.length, next_offset: null } });
  });
  await page.route("**/api/v1/library/items/*/revisions/*/chunks?**", (route) =>
    route.fulfill({ json: { items: [], total: 0, next_offset: null } }),
  );
  await page.route(`**${path}/files/source-*`, (route) => {
    const id = new URL(route.request().url()).pathname.split("/").at(-1);
    if (route.request().method() !== "GET") return route.fallback();
    return route.fulfill({ json: files.find((file) => file.id === id) });
  });
  await page.route(`**${path}/file-revisions/*`, (route) =>
    route.fulfill({ json: { extraction: null } }),
  );
  await page.route(`**${path}/files/source-1?*`, (route) => {
    expect(route.request().method()).toBe("DELETE");
    expect(new URL(route.request().url()).searchParams.get("expected_version")).toBe("4");
    unlinked++;
    files[1] = { ...files[1], source_available: false };
    return route.fulfill({ json: files[1] });
  });
  await page.goto(`/projects/${PROJECT_ID}?tool=materials`);

  const rows = page.getByRole("region", { name: "资料目录" });
  await rows.getByRole("button", { name: new RegExp(files[0].filename) }).click();
  await page.getByRole("button", { name: "解析记录", exact: true }).click();
  const reader = page.getByRole("region", { name: "解析结果" });
  await expect(reader.getByRole("heading", { name: files[0].filename })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(reader).toBeHidden();
  await rows.getByRole("button", { name: new RegExp(files[1].filename) }).click();
  await page.getByRole("button", { name: "解析记录", exact: true }).click();
  await expect(reader.getByRole("heading", { name: files[1].filename })).toBeVisible();
  await expect(reader.getByRole("link", { name: "下载此版本原件" })).toHaveAttribute(
    "href",
    new RegExp(`${path}/file-revisions/revision-1/original`),
  );

  await reader.getByRole("button", { name: "解除关联" }).click();
  const dialog = page.getByRole("dialog", { name: "解除资料关联" });
  await expect(dialog).toContainText(files[1].filename);
  await expect(dialog).toContainText("已有解析和引用记录保留");
  await dialog.getByRole("button", { name: "取消" }).click();
  await expect(dialog).toBeHidden();
  expect(unlinked).toBe(0);

  await reader.getByRole("button", { name: "解除关联" }).click();
  await dialog.getByRole("button", { name: "确认解除关联" }).click();
  await expect(reader.getByRole("heading", { name: files[1].filename })).toBeVisible();
  await expect(reader.getByText("此原件已解除关联，可继续核对保留的解析记录。")).toBeVisible();
  await expect(reader.getByRole("link", { name: "下载此版本原件" })).toHaveCount(0);
  expect(unlinked).toBe(1);
});
