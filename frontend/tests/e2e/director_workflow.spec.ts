import { expect, test } from "@playwright/test";
import { exerciseContextualDirector, installContextualDirectorMock } from "./contextual-director";
import { PROJECT_ID, installProfessionalMock } from "./professional-mocks";

test("contextual design uses the project workbench without a separate experiment workspace", async ({
  page,
}) => {
  const state = await installProfessionalMock(page);
  const suggestion = await installContextualDirectorMock(page, state);
  await page.goto(`/projects/${PROJECT_ID}?tool=production`);
  await expect(page.getByTestId("production-monitor")).toBeVisible();
  await exerciseContextualDirector(page, state, suggestion);
  await page.goto(`/projects/${PROJECT_ID}?tool=production`);
  await expect(page.getByRole("tab", { name: "版本尝试" })).toHaveCount(0);
});
