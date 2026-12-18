import { expect, test } from "@playwright/test";
import { installProfessionalMock, PROJECT_ID } from "./professional-mocks";
import { selectValue } from "./selectValue";

test("compares two fixed event sources and preserves an unknown year after the owner decides", async ({
  page,
}) => {
  await installProfessionalMock(page);
  const root = `/api/v1/projects/${PROJECT_ID}`;
  const records = [
    ["first", "地方志", "老灯坊初建于1886年。"],
    ["other", "合成口述", "老灯坊初建于1892年。"],
  ].map(([id, title, quote]) => ({
    result: {
      id,
      kind: "event",
      current_revision_id: `${id}-revision`,
      current: { summary: title },
      version: 2,
    },
    revision: {
      id: `${id}-revision`,
      result_id: id,
      number: 1,
      origin: "model",
      verification: "unverified",
      body: { description: title },
      citations: [
        {
          id: `${id}-citation`,
          filename: `${title}.txt`,
          file_version: 1,
          file_revision_id: `${id}-file`,
          source_fragment_id: `${id}-fragment`,
          claim_key: "root",
          extraction_method: "native_text",
          extraction_schema_version: 2,
          locator: {
            kind: "paragraph",
            container_key: "text-lines",
            paragraph_start: 0,
            paragraph_end: 1,
          },
          source_available: true,
          quoted_text: quote,
        },
      ],
    },
  }));
  let writes = 0;
  let adopted: { id: string; body: Record<string, unknown> } | undefined;
  await page.route(`**${root}/**`, async (route) => {
    const request = route.request();
    const { pathname } = new URL(request.url());
    if (
      request.method() === "GET" &&
      (pathname.endsWith("/revisions") || pathname.endsWith("/analyses"))
    ) {
      return route.fulfill({ json: { items: [], total: 0, next_offset: null } });
    }
    if (pathname === `${root}/files`) return route.fulfill({ json: [] });
    if (pathname === `${root}/research-results`) {
      return route.fulfill({
        json: {
          items: records.map(({ result }, index) =>
            index === 0 && adopted
              ? { ...result, version: 3, current_revision_id: adopted.id }
              : result,
          ),
          total: 2,
        },
      });
    }
    if (pathname === `${root}/research-results/first/revisions` && request.method() === "POST") {
      const input = request.postDataJSON();
      expect(input).toMatchObject({
        expected_version: 2,
        base_revision_id: "first-revision",
        verification: "user_asserted",
        body: {
          time_review: {
            stage: "first_build",
            choice: "unknown",
            year: null,
            evidence: [
              { revision_id: "first-revision", citation_id: "first-citation" },
              { revision_id: "other-revision", citation_id: "other-citation" },
            ],
          },
        },
      });
      writes++;
      adopted = { id: "saved-review", body: { ...input.body, time: null } };
      return route.fulfill({ status: 201, json: { revision_id: adopted.id, result_version: 3 } });
    }
    if (pathname === `${root}/research-revisions/${adopted?.id}` && adopted) {
      return route.fulfill({
        json: {
          ...records[0].revision,
          ...adopted,
          number: 2,
          origin: "user",
          verification: "user_asserted",
          citations: records.flatMap(({ revision }) => revision.citations),
        },
      });
    }
    const revision = records.find(
      ({ revision }) => pathname === `${root}/research-revisions/${revision.id}`,
    )?.revision;
    if (revision) return route.fulfill({ json: revision });
    return route.fallback();
  });

  await page.goto(`/projects/${PROJECT_ID}?tool=materials`);
  await page.getByRole("button", { name: "研究与校订", exact: true }).click();
  await page.getByText("对照事件年代", { exact: true }).click();
  await selectValue(page.locator("#research-time-alternate"), "other");
  const compare = page.getByRole("region", { name: "事件年代对照" });
  await expect(compare.getByRole("article", { name: "第一条说法" })).toContainText("1886年");
  await expect(compare.getByRole("article", { name: "第二条说法" })).toContainText("1892年");
  await selectValue(page.locator("#research-time-first-citation"), "first-citation");
  await selectValue(page.locator("#research-time-second-citation"), "other-citation");

  const save = compare.getByRole("button", { name: "保存年代判断为新版本" });
  await selectValue(page.locator("#research-time-relation"), "different");
  await expect(compare.getByText("分开保留这两条说法，不合并、不补写年份。")).toBeVisible();
  await expect(save).toHaveCount(0);
  expect(writes).toBe(0);

  await selectValue(page.locator("#research-time-relation"), "same_stage");
  await selectValue(page.locator("#research-time-stage"), "first_build");
  await selectValue(page.locator("#research-time-choice"), "unknown");
  await save.click();
  const details = page.getByRole("region", { name: "研究详情" });
  await expect(details.getByText(/人工判断：年份未知/u)).toBeVisible();
  await expect(details.getByLabel("引用来源")).toContainText("1886年");
  await expect(details.getByLabel("引用来源")).toContainText("1892年");
  expect(writes).toBe(1);
});
