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
  await page.route(`**${path}/files`, (route) => route.fulfill({ json: files }));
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
  await page.goto(`/projects/${PROJECT_ID}/files`);

  const rows = page.getByRole("list", { name: "资料列表" });
  const reader = page.getByRole("region", { name: "解析结果" });
  await expect(reader.getByRole("heading", { name: files[0].filename })).toBeVisible();
  await rows.getByRole("button", { name: new RegExp(files[1].filename) }).click();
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
  await expect(reader.getByText("此原件已解除关联，可继续核对保留的解析记录。")).toBeVisible();
  await expect(reader.getByRole("link", { name: "下载此版本原件" })).toHaveCount(0);
  expect(unlinked).toBe(1);
});
