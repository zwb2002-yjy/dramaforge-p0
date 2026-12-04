import { createHash } from "node:crypto";
import { expect, test, type Locator, type Page } from "@playwright/test";

import type { components } from "../../src/shared/api/generated";
import { installProfessionalMock, PROJECT_ID, WORKSPACE_ID } from "./professional-mocks";

type Schema = components["schemas"];
type UploadedSource = { item: Schema["LibraryItem"]; hit: Schema["SearchHit"] };

const library = "/api/v1/library";
const director = `/api/v1/projects/${PROJECT_ID}/director`;
const thread: Schema["DirectorAgentThreadRef"] = {
  id: "48040876-7148-4f2b-8162-ea4f4c9e4831",
  scope_type: "project",
  scope_entity_id: PROJECT_ID,
};
const turnId = "17d5a882-a468-420a-87c2-40ce691417bc";
const userMessageId = "0ee989d6-b70b-498a-9a17-74de1709d52f";
const assistantMessageId = "16e7b226-2840-4c31-87f6-c1d35f22432c";
const threadPath = `${director}/threads/${thread.id}`;
const date = "2026-11-11T00:00:00Z";
const searchTerm = "青石桥";
const locator = "第 1 段";
const question = "查阅文化知识库，青石桥是什么时候修葺的？请标明出处。";
const publicFile = {
  name: "青石桥修葺纪要.txt",
  text: "据桥东石匠口述，青石桥在清末分三段修葺。",
};
const internalFile = {
  name: "青石桥内部校勘笔记.txt",
  text: "青石桥封存校勘：来源未核对，供馆内查阅。",
};

async function dropText(page: Page, target: Locator, file: { name: string; text: string }) {
  const dataTransfer = await page.evaluateHandle(({ name, text }) => {
    const transfer = new DataTransfer();
    transfer.items.add(new File([text], name, { type: "text/plain" }));
    return transfer;
  }, file);
  try {
    await target.dispatchEvent("dragover", { dataTransfer });
    await target.dispatchEvent("drop", { dataTransfer });
  } finally {
    await dataTransfer.dispose();
  }
}

test("uploaded Chinese sources lead to exact Director citations with internal sources excluded", async ({
  page,
}) => {
  await installProfessionalMock(page);
  const browserErrors: string[] = [];
  page.on("pageerror", (error) => browserErrors.push(error.message));
  await page.route("**/api/v1/events/stream?*", (route) =>
    route.fulfill({ contentType: "text/event-stream", body: ": ready\n\n" }),
  );
  const sources: UploadedSource[] = [];
  const opened: Array<{ id: string; projectId: string | null; hash: string | null }> = [];

  await page.route(
    (url) => url.pathname.startsWith(library + "/"),
    (route) => {
      const request = route.request();
      const url = new URL(request.url());
      expect(request.headers()["x-workspace-id"]).toBe(WORKSPACE_ID);
      if (url.pathname === library + "/originals" && request.method() === "POST") {
        expect(request.headers()["content-type"]).toContain("text/plain");
        expect(request.headers()["x-csrf-token"]).toBe("csrf-e2e");
        expect(url.searchParams.get("request_key")).toMatch(/^[0-9a-f]{32}$/);
        const title = url.searchParams.get("filename")!;
        const text = request.postDataBuffer()!.toString("utf8");
        const permission = url.searchParams.get("permission") as Schema["LibraryPermission"];
        expect(permission).toMatch(/^(ai_reference|internal_only)$/);
        const serial = String(sources.length + 1).padStart(12, "0");
        const item: Schema["LibraryItem"] = {
          source_id: `01234567-1000-4000-8000-${serial}`,
          revision_id: `01234567-2000-4000-8000-${serial}`,
          scope: "institution",
          kind: "knowledge",
          title,
          permission,
          status: "published",
          version: 2,
          permission_revision: 1,
          has_original: true,
          media_type: "text/plain",
          can_edit: true,
        };
        const hit: Schema["SearchHit"] = {
          chunk_id: `01234567-3000-4000-8000-${serial}`,
          chunk_index: 0,
          source_id: item.source_id,
          revision_id: item.revision_id,
          scope: item.scope,
          kind: item.kind,
          title,
          locator: {
            kind: "paragraph",
            container_key: "text-lines",
            paragraph_start: 0,
            paragraph_end: 1,
            ordinal: 0,
          },
          content_hash: createHash("sha256").update(text).digest("hex"),
          text,
          permission,
          score: 1,
        };
        sources.push({ item, hit });
        return route.fulfill({ status: 201, json: item });
      }
      expect(request.method()).toBe("GET");
      if (url.pathname === library + "/items") {
        expect(url.searchParams.get("scope")).toBe("institution");
        return route.fulfill({
          json: {
            items: sources.map(({ item }) => item),
            total: sources.length,
            next_offset: null,
          },
        });
      }
      if (url.pathname === library + "/search") {
        expect(url.searchParams.get("scope")).toBe("institution");
        const query = url.searchParams.get("q")!;
        return route.fulfill({
          json: sources
            .map(({ hit }) => hit)
            .filter((hit) => (hit.title + hit.text).includes(query)),
        });
      }
      for (const { item, hit } of sources) {
        if (
          url.pathname === `${library}/items/${item.source_id}/revisions/${item.revision_id}/chunks`
        ) {
          return route.fulfill({ json: { items: [hit], total: 1, next_offset: null } });
        }
        if (url.pathname === `${library}/chunks/${hit.chunk_id}`) {
          const hash = url.searchParams.get("expected_hash");
          expect(hash).toBe(hit.content_hash);
          opened.push({ id: hit.chunk_id, projectId: url.searchParams.get("project_id"), hash });
          return route.fulfill({ json: hit });
        }
      }
      throw new Error(`Unexpected library request: ${request.method()} ${url.pathname}`);
    },
  );

  await page.goto("/knowledge");
  const desk = page.getByRole("region", { name: "文化知识库", exact: true });
  const catalogue = desk.getByRole("region", { name: "资料目录", exact: true });
  await expect(desk.getByRole("combobox", { name: "新上传资料" })).toHaveValue("ai_reference");
  await dropText(page, desk, publicFile);
  await expect(catalogue.getByRole("button").filter({ hasText: publicFile.name })).toBeVisible();
  await desk.getByRole("combobox", { name: "新上传资料" }).selectOption("internal_only");
  await dropText(page, desk, internalFile);
  const internalEntry = catalogue.getByRole("button").filter({ hasText: internalFile.name });
  await expect(internalEntry).toContainText("仅内部存档");
  expect(sources.map(({ item, hit }) => [item.title, item.permission, hit.text])).toEqual([
    [publicFile.name, "ai_reference", publicFile.text],
    [internalFile.name, "internal_only", internalFile.text],
  ]);
  await catalogue.getByRole("searchbox", { name: "搜索资料" }).fill(searchTerm);
  await catalogue.getByRole("button", { name: "搜索", exact: true }).click();
  const match = catalogue.getByRole("button").filter({ hasText: publicFile.name });
  await expect(match).toContainText(locator);
  await expect(match).toContainText(publicFile.text);
  await match.click();
  const dialog = page.getByRole("dialog").filter({
    has: page.getByRole("heading", { name: publicFile.name, exact: true }),
  });
  await expect(dialog.locator("mark")).toHaveText(publicFile.text);
  await dialog.getByRole("button", { name: "关闭", exact: true }).click();
  await expect(dialog).toBeHidden();

  let acceptance: Schema["AgentAcceptance"] | undefined;
  let completed = false;
  let streamed = 0;
  let answer = "";
  let citations: Schema["LibraryCitation"][] = [];
  await page.route(
    (url) => url.pathname.startsWith(director + "/"),
    (route) => {
      const request = route.request();
      const url = new URL(request.url());
      const verb = request.method();
      if (verb === "GET" && url.pathname === `${director}/turns/${turnId}/stream`) {
        expect(url.searchParams.get("workspace_id")).toBe(WORKSPACE_ID);
        streamed++;
        completed = true;
        return route.fulfill({
          contentType: "text/event-stream",
          body: [
            `id: 1\nevent: thinking_step\ndata: ${JSON.stringify({ turn_id: turnId })}\n\n`,
            `id: 2\nevent: token_delta\ndata: ${JSON.stringify({ turn_id: turnId, text: answer })}\n\n`,
            `id: 3\nevent: turn_done\ndata: ${JSON.stringify({
              turn_id: turnId,
              status: "completed",
              text: answer,
              citations,
              proposal_ids: [],
            })}\n\n`,
          ].join(""),
        });
      }
      if (url.pathname === director + "/threads" && verb === "GET") {
        expect(url.searchParams.get("scope_type")).toBe("project");
        expect(url.searchParams.get("scope_entity_id")).toBe(PROJECT_ID);
        return route.fulfill({ json: thread });
      }
      if (url.pathname === threadPath + "/messages" && verb === "POST") {
        expect(acceptance).toBeUndefined();
        expect(request.headers()["x-workspace-id"]).toBe(WORKSPACE_ID);
        const input: Schema["AgentRequest"] = request.postDataJSON();
        expect(input.content).toBe(question);
        const aiHits = sources
          .map(({ hit }) => hit)
          .filter((hit) => hit.permission === "ai_reference");
        citations = aiHits.map(
          ({ source_id, chunk_id, revision_id, scope, kind, title, content_hash }) => ({
            doc_id: source_id,
            chunk_id,
            revision_id,
            scope,
            kind,
            title,
            content_hash,
            locator,
          }),
        );
        answer = aiHits.map(({ text }) => text).join("\n");
        acceptance = {
          thread_id: thread.id,
          turn_id: turnId,
          user_message_id: userMessageId,
          status: "queued",
          accepted_revision: 1,
          request_key: input.request_key,
          read_url: `${threadPath}/requests?request_key=${encodeURIComponent(input.request_key)}`,
        };
        return route.fulfill({ status: 202, json: acceptance });
      }
      if (url.pathname === threadPath && verb === "GET") {
        const messages: Schema["DirectorAgentMessageRead"][] = acceptance
          ? [
              {
                id: userMessageId,
                turn_id: turnId,
                role: "user",
                content: question,
                created_at: date,
              },
            ]
          : [];
        if (completed)
          messages.push({
            id: assistantMessageId,
            turn_id: turnId,
            role: "assistant",
            content: answer,
            created_at: date,
            citations,
          });
        const payload: Schema["DirectorAgentThreadRead"] = {
          ...thread,
          messages,
          offset: 0,
          limit: 20,
          total: messages.length,
          has_more: false,
          has_previous: false,
        };
        return route.fulfill({ json: payload });
      }
      if (url.pathname === threadPath + "/requests" && verb === "GET") {
        expect(url.searchParams.get("request_key")).toBe(acceptance?.request_key);
        const receipt: Schema["AgentRequestState"] = {
          acceptance: acceptance!,
          turn: {
            turn_id: turnId,
            thread_id: thread.id,
            status: completed ? "completed" : "thinking",
            transport_status: completed ? "succeeded" : "submitting",
            assistant_message_id: completed ? assistantMessageId : null,
            retry_candidate: false,
            model_calls: completed ? 2 : 1,
            tool_calls: 1,
            version: 2,
          },
        };
        return route.fulfill({ json: receipt });
      }
      if (url.pathname === director + "/master-runs" && verb === "GET") {
        const goals: Schema["RunPage"] = { items: [], next_offset: null };
        return route.fulfill({ json: goals });
      }
      if (url.pathname === `${director}/turns/${turnId}/tools` && verb === "GET")
        return route.fulfill({ json: { turn_id: turnId, offset: 0, limit: 20, tools: [] } });
      return route.fallback();
    },
  );

  const project: Schema["ProjectRead"] = {
    id: PROJECT_ID,
    workspace_id: WORKSPACE_ID,
    name: "青石桥文化项目",
    stage: "production",
    aspect_ratio: "16:9",
    target_platform: "web",
    work_type: "single_comic",
    creative_goal: "了解青石桥的地方历史",
    audience: "本地文化展览观众",
    planned_duration_seconds: null,
    planned_episode_count: null,
    provider_dispatch_frozen: false,
    version: 1,
    creative_profile: {
      id: "profile-professional",
      project_id: PROJECT_ID,
      selected_genre: null,
      selected_style_ids: [],
      selected_skill_ids: [],
      selected_shot_language: null,
      asset_slot_requirements: {},
      strategy_snapshot: {},
      version: 1,
    },
  };
  await page.route(
    (url) => url.pathname === `/api/v1/projects/${PROJECT_ID}`,
    (route) => route.fulfill({ json: project }),
  );
  await page.goto(`/projects/${PROJECT_ID}`);
  await page.getByRole("textbox", { name: "给导演的想法", exact: true }).fill(question);
  await page.getByRole("button", { name: "发送给导演", exact: true }).click();
  await expect(page.getByText(publicFile.text, { exact: true })).toBeVisible();
  const citation = page.getByRole("button", {
    name: `《${publicFile.name}》${locator}`,
    exact: true,
  });
  await expect(citation).toHaveCount(1);
  await expect(page.getByRole("button").filter({ hasText: internalFile.name })).toHaveCount(0);
  await expect(page.getByText(internalFile.text, { exact: true })).toHaveCount(0);
  expect(streamed).toBe(1);
  await citation.click();
  await expect(dialog.locator("mark")).toHaveText(publicFile.text);
  const pin = { id: sources[0].hit.chunk_id, hash: sources[0].hit.content_hash };
  expect(opened[0]).toEqual({ ...pin, projectId: null });
  const citationReads = opened.slice(1);
  expect(citationReads.length).toBeGreaterThan(0);
  for (const read of citationReads) expect(read).toEqual({ ...pin, projectId: PROJECT_ID });
  expect(browserErrors).toEqual([]);
});
