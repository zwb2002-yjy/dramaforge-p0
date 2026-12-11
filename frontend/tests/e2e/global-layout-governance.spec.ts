import { expect, test } from "@playwright/test";

import { PROJECT_ID, SCENE_ID, SECOND_SHOT_ID, SHOT_ID } from "./professional-mocks";
import { installShotJourneyMock } from "./shot-journey-mocks";

const layouts = [
  { name: "1440×900", width: 1440, height: 900, scale: 1 },
  { name: "390px narrow", width: 390, height: 844, scale: 1 },
  // A 1440×900 desktop at 200% zoom lays out a 720×450 CSS viewport at 2× scale.
  { name: "200% zoom", width: 720, height: 450, scale: 2 },
] as const;

for (const { name, width, height, scale } of layouts) {
  test.describe(name, () => {
    test.use({ viewport: { width, height }, deviceScaleFactor: scale });
    test.describe.configure({ retries: 0 });

    test("the Director, screening area and timeline fit without document horizontal overflow", async ({
      page,
    }) => {
      const state = await installShotJourneyMock(page);
      const errors: string[] = [];
      page.on("pageerror", (error) => errors.push(error.message));
      await page.goto(`/projects/${PROJECT_ID}?sceneId=${SCENE_ID}`);

      const director = page.getByRole("complementary", { name: "项目导演对话" });
      const screening = page.getByRole("region", { name: "作品放映台" });
      const strip = page.getByTestId("shot-strip");
      const first = strip.getByTestId(`shot-strip-card-${SHOT_ID}`);
      const second = strip.getByTestId(`shot-strip-card-${SECOND_SHOT_ID}`);
      await expect(page.getByTestId("project-workspace")).toHaveAttribute(
        "data-layout",
        "expanded",
      );
      await expect(director.getByRole("textbox", { name: "给导演的想法" })).toBeVisible();
      await expect(screening).toBeVisible();
      await expect(first).toBeVisible();

      const extent = () =>
        page.evaluate(() => ({
          viewport: document.documentElement.clientWidth,
          page: document.documentElement.scrollWidth,
          window: innerWidth,
          zoom: devicePixelRatio,
        }));
      const before = await extent();
      expect(before.window).toBe(width);
      expect(before.zoom).toBe(scale);
      expect(before.page).toBe(before.viewport);
      await second.scrollIntoViewIfNeeded();
      await second.focus();
      await expect(second).toBeFocused();
      await page.keyboard.press("Enter");
      await expect(second).toHaveAttribute("aria-pressed", "true");
      await expect(first).toHaveAttribute("aria-pressed", "false");
      await expect(director.getByTestId("director-current-scope")).toContainText(/第\s*2\s*镜/);
      const after = await extent();
      expect(after.page).toBe(after.viewport);
      expect(await page.evaluate(() => scrollX)).toBe(0);
      expect(errors).toEqual([]);
      expect(state.requests).toEqual([]);
    });
  });
}
