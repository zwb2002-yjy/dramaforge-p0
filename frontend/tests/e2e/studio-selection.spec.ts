import { servePlaybackFixture } from "./playback-fixture";
import { expect, test } from "@playwright/test";
import { fileURLToPath } from "node:url";
import type { components } from "../../src/shared/api/generated";
import { installProfessionalMock, PROJECT_ID, SHOT_ID } from "./professional-mocks";

for (const mode of ["reference", "image", "video"] as const) {
  const attach = mode !== "reference";
  const video = mode === "video";
  const candidateLabel = video ? "预览视频候选" : "预览关键帧候选";
  test(`project chat keeps the selected candidate across reload (${mode})`, async ({ page }) => {
    const state = await installProfessionalMock(page);
    if (video) await page.setViewportSize({ width: 1440, height: 900 });
    const first = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1",
      second = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2",
      third = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa3";
    const thread = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
      turn = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";
    const context = {
      selected_refs: [
        { kind: "shot", id: SHOT_ID },
        { kind: "artifact", id: second },
      ],
    };
    let requestKey = "",
      submissions = 0,
      complete = false,
      replyArrived = false;
    await page.route("**/opencut-manifest", (route) => route.fulfill({ json: { tracks: [] } }));
    state.candidates = [first, second, third].map((artifact_id, index) => ({
      node_run_id: `dddddddd-dddd-4ddd-8ddd-00000000000${index + 1}`,
      node_key: video ? "video" : "keyframe",
      stage: video ? "video" : "image_keyframe",
      artifact_id,
      artifact_type: video ? "video" : "image",
      mime_type: video ? "video/mp4" : "image/png",
      content_hash: "a".repeat(64),
      status: "completed",
      storage_state: "available",
    }));
    // An existing project thread also exposes its goal directory to the overview.
    const goals = { items: [], next_offset: null } satisfies components["schemas"]["RunPage"];
    await page.route(
      (url) => url.pathname === `/api/v1/projects/${PROJECT_ID}/director/master-runs`,
      (route) => {
        expect(route.request().method()).toBe("GET");
        return route.fulfill({ json: goals });
      },
    );
    const parts = [
      {
        kind: "artifact",
        artifact_id: second,
        expected_content_hash: "a".repeat(64),
        transform: { max_edge: 1024, frame_time_ms: video ? 600 : null },
      },
    ];
    await page.route("**/vision-preview?**", (route) =>
      route.fulfill({
        contentType: "image/png",
        body: Buffer.from(
          "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a5xkAAAAASUVORK5CYII=",
          "base64",
        ),
      }),
    );
    await page.route("**/director/threads**", async (route) => {
      const r = route.request(),
        path = new URL(r.url()).pathname;
      if (path.endsWith("/messages") && r.method() === "POST") {
        const input = r.postDataJSON();
        expect(input.ui_context).toEqual(context);
        expect(input.media_parts).toEqual(attach ? parts : undefined);
        expect(input.content).toBe("让第二个画面更明亮");
        requestKey = input.request_key;
        submissions++;
        return route.fulfill({
          status: 202,
          json: { thread_id: thread, turn_id: turn, request_key: requestKey, status: "queued" },
        });
      }
      if (path.endsWith("/threads"))
        return route.fulfill({
          json: { id: thread, scope_type: "project", scope_entity_id: PROJECT_ID },
        });
      if (path.endsWith("/requests"))
        return route.fulfill({
          json: {
            acceptance: { thread_id: thread, turn_id: turn },
            turn: { thread_id: thread, turn_id: turn, status: complete ? "completed" : "thinking" },
          },
        });
      return route.fulfill({
        json: {
          id: thread,
          scope_type: "project",
          scope_entity_id: PROJECT_ID,
          messages: submissions
            ? [
                {
                  id: "user-message",
                  role: "user",
                  media_parts: attach ? parts : [],
                  content: "让第二个画面更明亮",
                  turn_id: turn,
                  context,
                },
              ]
            : video
              ? [
                  { id: "hello", role: "assistant", content: "先看看两个画面。" },
                  { id: "previous-question", role: "user", content: "想保留当时的氛围。" },
                  { id: "previous-reply", role: "assistant", content: "可以先调整明暗。", context },
                  ...(replyArrived
                    ? [{ id: "later-reply", role: "assistant", content: "也可以让暗部保留细节。" }]
                    : []),
                ]
              : [],
        },
      });
    });
    if (video) {
      await servePlaybackFixture(page, "**/artifacts/*/content**");
    } else {
      const path = fileURLToPath(
        new URL("../../../fixtures/playback/blue-frame.png", import.meta.url),
      );
      await page.route("**/artifacts/*/content", (route) => route.fulfill({ path }));
    }
    await page.goto(`/projects/${PROJECT_ID}`);
    // The screening room opens on 分镜; candidates live in 候选对比.
    const screeningRoom = page.getByRole("region", { name: "作品放映台" });
    await screeningRoom.getByRole("button", { name: "候选对比", exact: true }).click();
    const secondCandidate = page.getByTestId(`shot-candidate-select-${second}`);
    // The canvas itself is the single live preview surface (StudioOverview is retired).
    const mainPreview = page.getByTestId("cinematic-canvas").locator("video").first();
    await secondCandidate.click();
    await expect(secondCandidate).toHaveAttribute("aria-pressed", "true");
    expect(submissions).toBe(0);
    if (video) {
      const tray = page.getByTestId("shot-candidate-tray");
      const previews = tray.getByRole("button", { name: new RegExp(candidateLabel) });
      await expect(previews).toHaveCount(3);
      await expect(secondCandidate.locator(".studio-media-duration")).toHaveText(/00:\d\d/);
      await expect(page.getByTestId(`shot-candidate-${second}`)).toHaveAttribute(
        "data-selected",
        "true",
      );
      const assistantMedia = page.getByRole("link", { name: "查看本条讨论的画面" });
      await expect(assistantMedia.locator("video")).toHaveAttribute("src", new RegExp(second));
      const contextCard = page.getByRole("article", { name: "当前讨论的画面" });
      // Previewing a candidate can scroll the page; bring the conversation rail back.
      await page.locator("#project-chat-rail").scrollIntoViewIfNeeded();
      await expect(contextCard).toHaveClass(/studio-context-compact/);
      await expect(contextCard.locator("video[controls]")).toHaveCount(0);
      // The rail scrolls with the page; reaching the control is a scroll away.
      await contextCard.scrollIntoViewIfNeeded();
      await expect(contextCard.getByRole("button", { name: "附上当前视频帧" })).toBeVisible();
      // Presence here; the transcript scroll check below brings them into view.
      await expect(page.getByText("先看看两个画面。", { exact: true })).toBeAttached();
      await expect(page.getByText("想保留当时的氛围。", { exact: true })).toBeAttached();

      const transcript = page.getByLabel("项目对话记录", { exact: true });
      await page.setViewportSize({ width: 1440, height: 580 });
      await expect
        .poll(() => transcript.evaluate((el) => el.scrollHeight - el.clientHeight))
        .toBeGreaterThan(100);
      await transcript.hover();
      await page.mouse.wheel(0, -1000);
      await expect.poll(() => transcript.evaluate((el) => el.scrollTop)).toBe(0);
      replyArrived = true;
      await page.evaluate(() => window.dispatchEvent(new Event("offline")));
      await page.evaluate(() => window.dispatchEvent(new Event("online")));
      await expect(page.getByText("也可以让暗部保留细节。", { exact: true })).toBeAttached();
      await expect.poll(() => transcript.evaluate((el) => el.scrollTop)).toBe(0);
      await expect(page.getByText("先看看两个画面。", { exact: true })).toBeInViewport();
      await page.setViewportSize({ width: 1440, height: 900 });
      await expect.poll(() => transcript.evaluate((el) => el.scrollTop)).toBe(0);
      await page.setViewportSize({ width: 1440, height: 580 });
      await expect.poll(() => transcript.evaluate((el) => el.scrollTop)).toBe(0);
      await transcript.focus();
      await page.keyboard.press("End");
      const distanceFromLatest = () =>
        transcript.evaluate((el) => el.scrollHeight - el.clientHeight - el.scrollTop);
      await expect.poll(distanceFromLatest).toBeLessThan(2);
      await page.setViewportSize({ width: 1440, height: 900 });
      await expect.poll(distanceFromLatest).toBeLessThan(2);

      const input = page.getByRole("textbox", { name: "给导演的想法" });
      await input.fill("先保留这个动作");
      await page.getByRole("button", { name: "继续优化" }).click();
      await expect(input).toHaveValue("先保留这个动作\n请在当前画面的基础上继续优化，重点是");
      await expect(input).toBeFocused();
      expect(submissions).toBe(0);
      const main = mainPreview;
      await expect(main).toHaveAttribute("src", new RegExp(second));
      await main.evaluate(async (el: HTMLVideoElement) => {
        if (!el.readyState)
          await new Promise<void>((r) =>
            el.addEventListener("loadedmetadata", () => r(), { once: true }),
          );
        await new Promise<void>((r) => {
          el.addEventListener("seeked", () => r(), { once: true });
          el.currentTime = 0.6;
        });
      });
    }
    if (video)
      expect(await mainPreview.evaluate((el: HTMLVideoElement) => el.currentTime)).toBeCloseTo(
        0.6,
        3,
      );
    if (attach)
      await page.getByRole("button", { name: video ? "附上当前视频帧" : "附上这张图片" }).click();
    if (video) {
      const contextCard = page.getByRole("article", { name: "当前讨论的画面" });
      await expect(contextCard.getByRole("img", { name: "将随消息发送的画面" })).toBeVisible();
      await contextCard.getByRole("button", { name: "移除附件" }).click();
      await expect(contextCard.getByRole("img", { name: "将随消息发送的画面" })).toHaveCount(0);
      await contextCard.getByRole("button", { name: "附上当前视频帧" }).click();
    }
    await page.getByRole("textbox", { name: "给导演的想法" }).fill("让第二个画面更明亮");
    await page.getByRole("button", { name: "发送给导演" }).click();
    await expect.poll(() => submissions).toBe(1);
    await page.reload();
    await expect(page.getByRole("link", { name: "查看本条讨论的画面" })).toBeVisible();
    expect(submissions).toBe(1);
    if (attach) await expect(page.getByRole("img", { name: "发送给导演的画面" })).toBeVisible();
    complete = true;
    await page.getByRole("link", { name: "查看本条讨论的画面" }).click();
    // The screening room reloads on 分镜; the selection assertion needs the tray.
    await page
      .getByRole("region", { name: "作品放映台" })
      .getByRole("button", { name: "候选对比", exact: true })
      .click();
    await expect(page.getByTestId(`shot-candidate-select-${second}`)).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    // The restored artifact must not pin the selection: switching to another
    // candidate updates both the tray and the canvas.
    await page.getByTestId(`shot-candidate-select-${third}`).click();
    await expect(page.getByTestId(`shot-candidate-select-${third}`)).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    await expect(page.getByTestId(`shot-candidate-select-${second}`)).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    await expect(page.getByTestId(`shot-candidate-preview-${third}`)).toBeVisible();
    await expect(page.getByTestId(`shot-candidate-preview-${third}`)).toHaveAttribute(
      "src",
      new RegExp(third),
    );
    await expect(page.getByRole("textbox", { name: "给导演的想法" })).toBeVisible();
    expect(submissions).toBe(1);
  });
}
