import { servePlaybackFixture } from "./playback-fixture";
import { expect, test } from "@playwright/test";
import type { components } from "../../src/shared/api/generated";
import { installProfessionalMock, PROJECT_ID } from "./professional-mocks";

for (const video of [false, true]) {
  test(`公共资产固定引用与导演附件（${video ? "视频" : "图片"}）`, async ({ page }) => {
    await installProfessionalMock(page);
    const base = `/api/v1/projects/${PROJECT_ID}/public-asset-links`;
    const asset = {
      id: "fixture-public",
      safe_name: "灯会画面",
      safe_description: "合成画面",
      kind: video ? "video" : "image",
      status: "available",
      usable: true,
      items: [
        {
          id: "image",
          media_kind: video ? "video" : "image",
          mime_type: video ? "video/mp4" : "image/png",
          preview_available: true,
        },
      ],
    };
    const item = {
      source_id: asset.id,
      revision_id: "published-version",
      title: asset.safe_name,
      kind: "public_asset",
      scope: "institution",
      status: "available",
      tags: [],
      permission: "ai_reference",
      permission_revision: 1,
      version: 1,
      can_edit: false,
      preview_item_id: "image",
      media_type: asset.items[0].mime_type,
      has_original: false,
    };
    await page.route("**/api/v1/library/items?**", (route) =>
      route.fulfill({
        json: {
          items: [
            item,
            {
              ...item,
              source_id: "blocked",
              title: "撤权素材",
              preview_item_id: null,
              status: "restricted",
              permission: "internal_only",
            },
          ],
          total: 2,
          next_offset: null,
        },
      }),
    );
    await page.route("**/api/v1/library/items/*/revisions/*/chunks?**", (route) =>
      route.fulfill({ json: { items: [], total: 0, next_offset: null } }),
    );
    await page.route("**/api/v1/public-assets/fixture-public", (route) =>
      route.fulfill({ json: asset }),
    );
    await page.route("**/public-assets/fixture-public/items/image/content*", (route) =>
      route.fulfill({
        contentType: "image/svg+xml",
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="8" height="8"><circle cx="4" cy="4" r="3"/></svg>',
      }),
    );
    if (video) {
      await servePlaybackFixture(page, "**/public-assets/fixture-public/items/image/content*");
    }
    let link: {
      id: string;
      publication_id: string;
      version: number;
      detached_at: string | null;
    } | null = null;
    const writes: string[] = [];
    await page.route(
      (url) => url.pathname === base || url.pathname === base + "/fixed",
      async (route) => {
        const method = route.request().method();
        if (method === "GET")
          return route.fulfill({
            json: {
              items: link ? [{ ...link, availability: "available" }] : [],
              total: Number(Boolean(link)),
              next_offset: null,
            },
          });
        const data = route.request().postDataJSON();
        if (method === "POST") {
          expect(data.publication_id).toBe(asset.id);
          link = { id: "fixed", publication_id: asset.id, version: 1, detached_at: null };
        } else {
          expect(data.expected_version).toBe(link?.version);
          if (!link) throw Error("missing library link");
          link = {
            ...link,
            version: link.version + 1,
            detached_at: data.attached ? null : "2026-11-23",
          };
        }
        writes.push(method);
        return route.fulfill({ json: link });
      },
    );
    const hash = "a".repeat(64);
    const publicPart = {
      kind: "public_asset",
      public_asset_link_id: "fixed",
      publication_item_id: "image",
      expected_content_hash: hash,
      transform: { max_edge: 1024, frame_time_ms: video ? 600 : null },
    };
    type Schema = components["schemas"];
    const goal = {
      id: "visual-goal",
      project_id: PROJECT_ID,
      source_thread_id: "thread",
      origin_turn_id: "visual-goal-origin",
      goal: "核对灯会画面",
      status: "waiting",
      desired_state: "run",
      revision: 1,
      control_epoch: 0,
      current_plan_id: null,
      current_plan_revision: null,
      wait_reason: null,
      deadline_at: null,
      finished_at: null,
      archived_at: null,
      progress: {},
      unresolved_external_count: 0,
      available_actions: ["pause", "cancel"],
    } satisfies Schema["RunRead"];
    if (video) {
      const goalBase = `/api/v1/projects/${PROJECT_ID}/director/master-runs`;
      const goalPage = { items: [goal], next_offset: null } satisfies Schema["RunPage"];
      await page.route(
        (url) => url.pathname === goalBase || url.pathname.startsWith(goalBase + "/"),
        (route) => {
          const request = route.request();
          const path = new URL(request.url()).pathname;
          expect(request.method()).toBe("GET");
          if (path === goalBase) return route.fulfill({ json: goalPage });
          if (path === `${goalBase}/${goal.id}`) return route.fulfill({ json: goal });
          if (path === `${goalBase}/${goal.id}/plans`) return route.fulfill({ json: [] });
          throw new Error(`Unexpected goal read: ${path}`);
        },
      );
    }
    let messages = 0;
    await page.route(
      (url) => url.pathname === base + "/fixed/items/image/content",
      (route) => {
        expect(route.request().method()).toBe("HEAD");
        return route.fulfill({ status: 200, headers: { ETag: '"' + hash + '"' } });
      },
    );
    await page.route(
      (url) => url.pathname === base + "/fixed/items/image/vision-preview",
      (route) => {
        expect(new URL(route.request().url()).searchParams.get("expected_content_hash")).toBe(hash);
        return route.fulfill({
          contentType: "image/svg+xml",
          body: '<svg xmlns="http://www.w3.org/2000/svg" width="8" height="8"><circle cx="4" cy="4" r="3"/></svg>',
        });
      },
    );
    await page.route("**/director/threads**", (route) => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      if (path.endsWith("/messages") && request.method() === "POST") {
        const body = request.postDataJSON();
        expect(body.media_parts).toEqual([publicPart]);
        expect(body.ui_context?.selected_refs ?? []).toEqual([]);
        expect(body.intent).toBe(video ? "continue_goal" : "conversation");
        if (video) expect(body.master_run_id).toBe(goal.id);
        messages++;
        return route.fulfill({
          status: 202,
          json: { thread_id: "thread", turn_id: "turn", status: "queued" },
        });
      }
      if (path.endsWith("/requests"))
        return route.fulfill({ json: { turn: { status: "completed" } } });
      return route.fulfill({
        json: {
          id: "thread",
          scope_type: "project",
          scope_entity_id: PROJECT_ID,
          messages: messages
            ? [
                {
                  id: "message",
                  turn_id: "turn",
                  role: "user",
                  content: "画面中有什么？",
                  media_parts: [publicPart],
                },
              ]
            : [],
        },
      });
    });
    const openLibrary = () => page.goto(`/knowledge?project=${PROJECT_ID}`);
    const catalogue = page.getByRole("region", { name: "资料目录", exact: true });
    const reader = page.getByRole("region", { name: "资料阅读", exact: true });
    const openPublication = async () => {
      await catalogue.getByRole("button", { name: /灯会画面/ }).click();
      await reader.getByRole("button", { name: "采用素材", exact: true }).click();
    };
    await openLibrary();
    await catalogue.getByRole("button", { name: /撤权素材/ }).click();
    await expect(reader.getByRole("heading", { name: "撤权素材" })).toBeVisible();
    await expect(reader.getByRole("button", { name: "采用素材", exact: true })).toHaveCount(0);
    await openPublication();
    const library = page.getByRole("region", { name: "公共资产" });
    const card = library.getByRole("article").filter({ hasText: "灯会画面" });
    if (video) {
      await card.locator("video").evaluate(async (el: HTMLVideoElement) => {
        if (!el.readyState)
          await new Promise<void>((r) =>
            el.addEventListener("loadedmetadata", () => r(), { once: true }),
          );
        await new Promise<void>((r) => {
          el.addEventListener("seeked", () => r(), { once: true });
          el.currentTime = 0.6;
        });
      });
      expect(
        await card.locator("video").evaluate((el: HTMLVideoElement) => el.currentTime),
      ).toBeCloseTo(0.6, 3);
    } else await expect(card.getByRole("img", { name: asset.safe_name })).toBeVisible();
    expect(writes).toEqual([]);
    await card.getByRole("button", { name: "引用到当前项目" }).click();
    await expect(card.getByText("当前项目已引用")).toBeVisible();
    await card.getByRole("button", { name: video ? "将当前帧附给导演" : "将图片附给导演" }).click();
    await expect(page.getByRole("img", { name: "将随消息发送的公共画面" })).toBeVisible();
    if (video) {
      await page.getByRole("button", { name: "持续目标", exact: true }).click();
      await page.getByRole("button", { name: "继续讨论这个目标" }).click();
      await expect(page.getByText(`继续讨论 · ${goal.goal}`, { exact: true })).toBeVisible();
      await expect(page.getByRole("img", { name: "将随消息发送的公共画面" })).toBeVisible();
    }
    expect(messages).toBe(0);
    await page.getByRole("textbox", { name: "给导演的想法" }).fill("画面中有什么？");
    await page.getByRole("button", { name: "发送给导演" }).click();
    await expect(page.getByRole("img", { name: "发送给导演的画面" })).toBeVisible();
    expect(messages).toBe(1);
    await openLibrary();
    await openPublication();
    await card.getByRole("button", { name: "解除项目引用" }).click();
    await card.getByRole("button", { name: "重新引用到项目" }).click();
    await expect(card.getByText("当前项目已引用")).toBeVisible();
    expect(writes).toEqual(["POST", "PATCH", "PATCH"]);
  });
}
