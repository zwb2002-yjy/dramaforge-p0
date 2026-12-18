import { expect, test, type Page } from "@playwright/test";
import { agentPanelStorageKey } from "../../src/features/director/agentPanelStorage";
import {
  EDIT_SESSION_ID,
  PROJECT_ID,
  SCENE_ID,
  SHOT_ID,
  SECOND_SHOT_ID,
  WORKSPACE_ID,
  installProfessionalMock,
} from "./professional-mocks";

const directorPath = `/api/v1/projects/${PROJECT_ID}/director`;
const projectThread = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa0";

async function installProjectConversation(page: Page, content?: string) {
  const identity = { id: projectThread, scope_type: "project", scope_entity_id: PROJECT_ID };
  await page.route(
    (url) =>
      ["/threads", `/threads/${projectThread}`].some(
        (path) => url.pathname === directorPath + path,
      ),
    (route) => {
      if (route.request().method() !== "GET") return route.fallback();
      return route.fulfill({
        json: {
          ...identity,
          messages: content ? [{ id: "project-message", role: "user", content }] : [],
        },
      });
    },
  );
}

function observeWrites(page: Page) {
  const writes: string[] = [];
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (
      path.startsWith("/api/") &&
      ["POST", "PATCH", "PUT", "DELETE"].includes(request.method()) &&
      !path.endsWith("/workspace-state") &&
      !path.endsWith("/references/resolve")
    )
      writes.push(`${request.method()} ${path}`);
  });
  return writes;
}

test("copies only the scoped legacy draft and preserves a nonempty project draft", async ({
  page,
}) => {
  await installProfessionalMock(page);
  await installProjectConversation(page);
  await page.context().grantPermissions(["clipboard-read", "clipboard-write"]);
  const user = "director-owner";
  const legacy = "原镜头草稿\n保留这一行";
  const key = agentPanelStorageKey(user, WORKSPACE_ID, PROJECT_ID, SHOT_ID);
  const scopedDrafts = {
    [key]: legacy,
    [agentPanelStorageKey(user, WORKSPACE_ID, PROJECT_ID, SECOND_SHOT_ID)]: " ",
    [agentPanelStorageKey("other-user", WORKSPACE_ID, PROJECT_ID, SHOT_ID)]: "另一个用户的草稿",
    [agentPanelStorageKey(user, "other-workspace", PROJECT_ID, SHOT_ID)]: "另一个工作区的草稿",
    [agentPanelStorageKey(user, WORKSPACE_ID, "other-project", SHOT_ID)]: "另一个项目的草稿",
  };
  const saved = "当前已有的项目草稿";
  await page.addInitScript(
    ({ scopedDrafts, saved, projectDraftKey }) => {
      for (const [key, draft] of Object.entries(scopedDrafts))
        sessionStorage.setItem(key, JSON.stringify({ draft, pending: null }));
      sessionStorage.setItem(projectDraftKey, saved);
    },
    {
      scopedDrafts,
      saved,
      projectDraftKey: `df.project.director.${PROJECT_ID}.${user}.${WORKSPACE_ID}.draft`,
    },
  );
  const writes = observeWrites(page);
  await page.goto(`/projects/${PROJECT_ID}?sceneId=${SCENE_ID}`);
  await page.getByTestId(`shot-strip-card-${SHOT_ID}`).click();
  const rail = page.getByRole("complementary", { name: "项目导演对话" });
  const draft = rail.getByRole("textbox", { name: "给导演的想法" });
  await rail.getByRole("button", { name: "过往镜头对话与提案" }).click();
  const history = rail.getByRole("region", { name: "旧镜头未发草稿" });
  const transfer = history.getByRole("button", { name: "复制到项目导演" });
  await expect(history).toContainText("原镜头草稿");
  await expect(history).not.toContainText("另一个");
  await expect(history.getByRole("textbox")).toHaveCount(0);
  await expect(draft).toHaveValue(saved);
  await expect(transfer).toBeDisabled();
  await history.getByRole("button", { name: "复制旧草稿到剪贴板" }).click();
  await expect(history).toContainText("已复制旧草稿");
  // Windows clipboard normalizes line endings; compare the text the user sees.
  const copied = await page.evaluate(() => navigator.clipboard.readText());
  expect(copied.replace(/\r\n/g, "\n")).toBe(legacy);
  await expect(draft).toHaveValue(saved);
  await draft.fill("");
  await transfer.click();
  await expect(draft).toHaveValue(legacy);
  expect(await page.evaluate((key) => JSON.parse(sessionStorage.getItem(key)!), key)).toEqual({
    draft: legacy,
    pending: null,
  });
  await page.getByTestId(`shot-strip-card-${SECOND_SHOT_ID}`).click();
  await expect(rail.getByTestId("director-current-scope")).toContainText(/第\s*2\s*镜/);
  await rail.getByRole("button", { name: "过往镜头对话与提案" }).click();
  await expect(rail.getByTestId("director-agent-panel")).toBeVisible();
  await expect(history).toHaveCount(0);
  await expect(draft).toHaveValue(legacy);
  expect(writes).toEqual([]);
});

test("shot collaboration history opens on demand beside the current project conversation", async ({
  page,
}) => {
  await installProfessionalMock(page);
  await installProjectConversation(page, "保留当前构图");
  const writes = observeWrites(page);
  const historicalThread = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1";
  let historicalReads = 0;
  await page.route(`**${directorPath}/threads/${historicalThread}*`, (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    historicalReads++;
    return route.fulfill({
      json: {
        id: historicalThread,
        scope_type: "shot",
        scope_entity_id: SHOT_ID,
        messages: [
          { id: "earlier-user", role: "user", content: "上一轮的表演调整" },
          { id: "earlier-assistant", role: "assistant", content: "让人物先看向窗外" },
        ],
      },
    });
  });
  await page.route("**/director/turns?**", (route) =>
    route.fulfill({
      json: [
        {
          id: "turn-earlier",
          turn_kind: "agent",
          thread_id: historicalThread,
          status: "completed",
          output_snapshot: {},
          revision: 3,
        },
      ],
    }),
  );
  await page.goto(`/projects/${PROJECT_ID}?sceneId=${SCENE_ID}`);
  await page.getByTestId(`shot-strip-card-${SHOT_ID}`).click();
  const rail = page.getByRole("complementary", { name: "项目导演对话" });
  const current = rail.getByLabel("项目对话记录");
  await expect(current.getByText("保留当前构图", { exact: true })).toBeVisible();
  await expect(rail.getByTestId("director-agent-panel")).toHaveCount(0);
  expect(historicalReads).toBe(0);
  await rail.getByRole("button", { name: "过往镜头对话与提案" }).click();
  const history = rail.getByTestId("director-agent-panel");
  await expect(history.getByText("上一轮的表演调整", { exact: true })).toBeVisible();
  await expect(history.getByText("让人物先看向窗外", { exact: true })).toBeVisible();
  expect(historicalReads).toBeGreaterThan(0);
  await expect(current.getByText("保留当前构图", { exact: true })).toBeVisible();
  await expect(rail.getByTestId("director-current-scope")).toContainText(/第\s*1\s*镜/);
  expect(writes).toEqual([]);
});

test("the timeline changes the project Director context and preserves its draft until an explicit send", async ({
  page,
}) => {
  await installProfessionalMock(page);
  await installProjectConversation(page);
  const writes = observeWrites(page);
  const sent: Record<string, unknown>[] = [];
  const messages = `${directorPath}/threads/${projectThread}/messages`;
  await page.route(`**${messages}`, (route) => {
    if (route.request().method() !== "POST") return route.fallback();
    sent.push(route.request().postDataJSON());
    return route.fulfill({
      status: 422,
      json: {
        title: "VALIDATION_ERROR",
        code: "VALIDATION_ERROR",
        detail: "导演暂时离线",
        details: { code: "DIRECTOR_MODEL_CONTEXT_UNKNOWN", request_accepted: false },
      },
    });
  });
  await page.goto(`/projects/${PROJECT_ID}?sceneId=${SCENE_ID}`);
  const director = page.getByRole("complementary", { name: "项目导演对话" });
  const draft = director.getByRole("textbox", { name: "给导演的想法" });
  const context = director.getByTestId("director-current-scope");
  const strip = page.getByTestId("shot-strip");
  await draft.fill("保留片段里的动作节奏");
  for (const [id, number] of [
    [SHOT_ID, 1],
    [SECOND_SHOT_ID, 2],
  ] as const) {
    const card = strip.getByTestId(`shot-strip-card-${id}`);
    await card.click();
    await expect(card).toHaveAttribute("aria-pressed", "true");
    await expect(context).toContainText(new RegExp(`第\\s*${number}\\s*镜`));
    await expect(draft).toHaveValue("保留片段里的动作节奏");
  }
  expect(writes).toEqual([]);
  await director.getByRole("button", { name: "发送给导演", exact: true }).click();
  await expect(director.getByRole("alert")).toContainText("导演暂时连不上所选模型");
  expect(sent).toHaveLength(1);
  expect(sent[0]).toMatchObject({
    content: "保留片段里的动作节奏",
    ui_context: { selected_refs: expect.arrayContaining([{ kind: "shot", id: SECOND_SHOT_ID }]) },
  });
  expect(JSON.stringify(sent[0])).not.toContain(SHOT_ID);
  await expect(draft).toHaveValue("保留片段里的动作节奏");
  expect(writes).toEqual([`POST ${messages}`]);
});

test("binds a Director message to the active cut even with stale shot links", async ({ page }) => {
  const state = await installProfessionalMock(page);
  await installProjectConversation(page);
  state.editing.created = true;
  await page.route(`**/api/v1/projects/${PROJECT_ID}/script`, (route) =>
    route.fulfill({
      json: { episodes: [{ id: "episode-2", episode_number: 2, title: "第二集" }] },
    }),
  );
  const sessionPath = "/api/v1/projects/" + PROJECT_ID + "/edit-sessions/" + EDIT_SESSION_ID;
  await page.route("**" + sessionPath, (route) =>
    route.fulfill({
      json: { ...state.editing.session, episode_id: "episode-2" },
    }),
  );
  const messages = directorPath + "/threads/" + projectThread + "/messages";
  await page.route("**" + messages, (route) => {
    if (route.request().method() !== "POST") return route.fallback();
    return route.fulfill({ status: 422, json: { code: "VALIDATION_ERROR", detail: "fixture" } });
  });
  const current = new URLSearchParams({
    sceneId: SCENE_ID,
    shotId: SHOT_ID,
    tool: "editing",
    sessionId: EDIT_SESSION_ID,
  });
  await page.goto("/projects/" + PROJECT_ID + "?" + current);
  const director = page.getByRole("complementary", { name: "项目导演对话" });
  await director.getByRole("textbox", { name: "给导演的想法" }).fill("调整当集节奏");
  const sent = page.waitForRequest(
    (request) => request.method() === "POST" && new URL(request.url()).pathname === messages,
  );
  await director.getByRole("button", { name: "发送给导演", exact: true }).click();
  expect((await sent).postDataJSON()).toMatchObject({
    ui_context: { episode_id: "episode-2", selected_refs: [] },
  });
});

test("resumes a remembered tool only from the explicit project action", async ({ page }) => {
  await installProfessionalMock(page);
  await page.goto("/projects/" + PROJECT_ID + "?tool=script");
  await expect(page.getByRole("dialog", { name: "剧本精修" })).toBeVisible();
  await page.goto("/projects/" + PROJECT_ID);
  await expect(page.getByRole("dialog", { name: "剧本精修" })).toHaveCount(0);
  await page.getByRole("button", { name: "继续上次工作" }).click();
  await expect(page.getByRole("dialog", { name: "剧本精修" })).toBeVisible();
});

test("answers only the current shot question and keeps the scoped composer separate", async ({
  page,
}) => {
  await installProfessionalMock(page);
  const ref = { id: projectThread, scope_type: "project", scope_entity_id: PROJECT_ID };
  const original = {
    episode_id: "episode-1",
    selected_refs: [
      { kind: "scene", id: SCENE_ID },
      { kind: "shot", id: SHOT_ID },
    ],
  };
  const versions = { [`scene:${SCENE_ID}`]: 1, [`shot:${SHOT_ID}`]: 1 };
  const id = "beefface-1111-4111-8111-111111111111";
  const message = {
    id,
    role: "assistant",
    turn_id: "ask",
    context: original,
    content: "开头想怎么处理？",
    question: { options: ["先听脚步声", "直接切入对白"] },
  };
  const messages = [message] as Array<Record<string, unknown>>;
  const sent: Record<string, unknown>[] = [];
  const writes = observeWrites(page);
  const thread = `${directorPath}/threads/${projectThread}`;
  await page.route(`**${directorPath}/threads?*`, (route) => route.fulfill({ json: ref }));
  await page.route(`**${thread}?*`, (route) => route.fulfill({ json: { ...ref, messages } }));
  await page.route(`**${directorPath}/turns/*`, (route) => {
    const turn = new URL(route.request().url()).pathname.split("/").at(-1)!;
    return route.fulfill({
      json: {
        id: turn,
        project_id: PROJECT_ID,
        thread_id: projectThread,
        request_key: turn === "ask" ? "asked" : sent.at(-1)?.request_key,
        status: "completed",
        input_versions: versions,
        output_snapshot: {},
      },
    });
  });
  await page.route(`**${thread}/requests?*`, (route) => {
    const key = new URL(route.request().url()).searchParams.get("request_key");
    const turn = { thread_id: projectThread, turn_id: key === "asked" ? "ask" : "reply" };
    return route.fulfill({
      json: {
        acceptance: { ...turn, request_key: key },
        turn: { ...turn, status: "completed", transport_status: "succeeded" },
      },
    });
  });
  await page.route(`**${thread}/messages`, (route) => {
    const body = route.request().postDataJSON();
    sent.push(body);
    if (sent.length > 1)
      return route.fulfill({
        status: 422,
        json: {
          code: "VALIDATION_ERROR",
          details: { request_accepted: false, code: "DIRECTOR_MODEL_CONTEXT_UNKNOWN" },
        },
      });
    messages.push({
      id: "answer",
      role: "assistant",
      turn_id: "reply",
      content: "会从脚步声开始。",
    });
    return route.fulfill({
      status: 202,
      json: { thread_id: projectThread, turn_id: "reply", request_key: body.request_key },
    });
  });
  await page.route(`**${directorPath}/turns/reply/live`, (route) =>
    route.fulfill({
      json: {
        turn_id: "reply",
        status: "completed",
        text: "会从脚步声开始。",
        proposal_ids: [],
      },
    }),
  );
  await page.goto(`/projects/${PROJECT_ID}?sceneId=${SCENE_ID}&shotId=${SHOT_ID}`);
  const rail = page.getByRole("complementary", { name: "项目导演对话" });
  const input = rail.getByRole("textbox", { name: "给导演的想法" });
  const answer = rail.getByRole("button", { name: "先听脚步声" });
  await expect(answer).toBeEnabled();
  await input.fill("只让这一镜响一次钟");
  await page.getByTestId(`shot-strip-card-${SECOND_SHOT_ID}`).click();
  await expect(rail.getByTestId("director-current-scope")).toContainText(/第\s*2\s*镜/);
  await expect(answer).toHaveCount(0);
  await expect(input).toHaveValue("只让这一镜响一次钟");
  await page.getByTestId(`shot-strip-card-${SHOT_ID}`).click();
  const scope = rail.getByRole("button", { name: "仅此镜", exact: true });
  await scope.click();
  expect(writes).toEqual([]);
  await answer.click();
  await expect(rail.getByText("会从脚步声开始。", { exact: true })).toHaveCount(1);
  await expect(answer).toHaveCount(0);
  await expect(input).toHaveValue("只让这一镜响一次钟");
  await expect(scope).toHaveAttribute("aria-pressed", "true");
  await expect(scope).toBeEnabled();
  expect(sent).toEqual([
    {
      content: "先听脚步声",
      intent: "conversation",
      question_message_id: id,
      ui_context: original,
      expected_versions: versions,
      request_key: expect.any(String),
      utc_offset_minutes: expect.any(Number),
      resume_policy: "manual",
    },
  ]);
  await input.press("Enter");
  await expect(rail.getByRole("alert")).toContainText("导演暂时连不上所选模型");
  expect(sent[1]).toMatchObject({
    content: "只让这一镜响一次钟",
    intent: "conversation",
    memory_scope: "shot",
    ui_context: original,
    expected_versions: versions,
  });
  expect(sent[1]).not.toHaveProperty("question_message_id");
  expect(writes).toEqual([`POST ${thread}/messages`, `POST ${thread}/messages`]);
});
