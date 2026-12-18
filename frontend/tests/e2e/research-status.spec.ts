import { expect, test } from "@playwright/test";
import { installProfessionalMock, PROJECT_ID } from "./professional-mocks";

test("keeps the research receipt and failure attached to a source selected from a citation", async ({
  page,
}) => {
  await installProfessionalMock(page);
  const root = `/api/v1/projects/${PROJECT_ID}`;
  const file = {
    id: "cited-file",
    revision_id: "cited-file-v1",
    current_extraction_id: "cited-extraction",
    filename: "合成县志.txt",
    source_available: true,
    status: "parsed",
    content_version: 1,
    attempt: 1,
    version: 2,
  };
  const result = {
    id: "research-entry",
    kind: "summary",
    version: 2,
    current_revision_id: "research-version",
    current: { summary: "古桥研究" },
  };
  const previousSummary = "合成县志记载了古桥。";
  const emptyPage = { items: [], total: 0, next_offset: null };
  const source = `${root}/file-revisions/${file.revision_id}`;
  const flowId = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
  let previews = 0;
  let admissions = 0;
  let flowReads = 0;
  let failed = false;

  await page.route(`**${root}/**`, async (route) => {
    const request = route.request();
    const { pathname } = new URL(request.url());
    switch (pathname) {
      case `${root}/files`:
        return route.fulfill({ json: [file] });
      case `${root}/research-results`:
        return route.fulfill({ json: { ...emptyPage, items: [result], total: 1 } });
      case `${root}/research-revisions/${result.current_revision_id}`:
        return route.fulfill({
          json: {
            id: result.current_revision_id,
            result_id: result.id,
            number: 1,
            origin: "user",
            verification: "user_asserted",
            body: { schema_version: 1, text: previousSummary },
            citations: [
              {
                id: "source-citation",
                file_revision_id: file.revision_id,
                file_version: file.content_version,
                filename: file.filename,
                source_available: true,
                extraction_method: "native_text",
                extraction_schema_version: 2,
                locator: {
                  kind: "paragraph",
                  container_key: "text-lines",
                  paragraph_start: 0,
                  paragraph_end: 1,
                },
                quoted_text: previousSummary,
              },
            ],
          },
        });
      case `${root}/research-results/${result.id}/revisions`:
        return route.fulfill({ json: emptyPage });
      case `${source}/analysis-preview`:
        expect(request.method()).toBe("POST");
        expect(request.postDataJSON()).toMatchObject({
          source_extraction_id: file.current_extraction_id,
          expected_file_version: file.version,
        });
        previews++;
        return route.fulfill({
          json: {
            blockers: previews === 1 ? ["source_use_blocked"] : [],
            missing_categories: [],
            max_model_calls: 1,
            model_identity: { model_id: "synthetic-research" },
            preview_fingerprint: "f".repeat(64),
          },
        });
      case `${source}/analyses`:
        if (request.method() === "GET") return route.fulfill({ json: emptyPage });
        expect(request.method()).toBe("POST");
        admissions++;
        expect(request.postDataJSON()).toMatchObject({
          preview: {
            source_extraction_id: file.current_extraction_id,
            expected_file_version: file.version,
          },
          preview_fingerprint: "f".repeat(64),
        });
        return route.fulfill({
          status: 202,
          json: { turn_id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", flow_instance_id: flowId },
        });
      case `${root}/director/business-flows/${flowId}`:
        flowReads++;
        return route.fulfill({ json: { id: flowId, status: failed ? "failed" : "waiting" } });
      default:
        return route.fallback();
    }
  });

  await page.goto(`/projects/${PROJECT_ID}?tool=materials`);
  await page.getByRole("button", { name: "研究与校订", exact: true }).click();
  const panel = page.getByRole("region", { name: "文化研究" });
  const preview = panel.getByRole("button", { name: "分析预览", exact: true });
  const confirm = panel.getByRole("button", { name: "确认分析", exact: true });
  await expect(panel.getByText(/合成县志\.txt · 原件第 1 版 · 解析第 1 次/u)).toBeVisible();
  await expect(preview).toBeEnabled();
  await expect(confirm).toHaveCount(0);
  expect(admissions).toBe(0);

  await preview.click();
  await expect(panel.getByText("阻断：source_use_blocked", { exact: true })).toBeVisible();
  await expect(confirm).toHaveCount(0);
  expect(admissions).toBe(0);

  await preview.click();
  await expect(confirm).toBeVisible();
  expect(admissions).toBe(0);
  await confirm.click();
  await expect(panel.getByText(/已受理分析/u)).toBeVisible();
  expect(admissions).toBe(1);

  failed = true;
  await expect(
    panel.getByText("本次分析未完成。原件和已有研究结果仍可查看。", { exact: true }),
  ).toBeVisible();
  await expect(panel.getByRole("region", { name: "研究详情" })).toContainText(previousSummary);
  await expect(panel.getByText("执行结果稍后可见。", { exact: false })).toHaveCount(0);
  expect(flowReads).toBeGreaterThan(0);
  expect(admissions).toBe(1);
});
