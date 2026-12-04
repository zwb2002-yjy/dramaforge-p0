import { expect, test, type Page } from "@playwright/test";
import { agentPanelStorageKey } from "../../src/features/director/agentPanelStorage";
import { openSceneWithWorkspace } from "./contextual-director";
import {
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
  await openSceneWithWorkspace(page, `/projects/${PROJECT_ID}/scenes/${SCENE_ID}`);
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
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(legacy);
  await expect(draft).toHaveValue(saved);
  await draft.fill("");
  await transfer.click();
  await expect(draft).toHaveValue(legacy);
  expect(await page.evaluate((key) => JSON.parse(sessionStorage.getItem(key)!), key)).toEqual({
    draft: legacy,
    pending: null,
  });
  await page.getByRole("button", { name: "展开镜头关系图" }).click();
  await page.getByRole("button", { name: "聚焦镜头 2", exact: true }).click();
  await expect(rail.getByTestId("director-current-scope")).toContainText("镜头 2");
  await rail.getByRole("button", { name: "过往镜头对话与提案" }).click();
  await expect(rail.getByTestId("director-agent-panel")).toBeVisible();
  await expect(history).toHaveCount(0);
  await expect(draft).toHaveValue(legacy);
  expect(writes).toEqual([]);
});

test("spatial focus and group intent preserve the canonical write gates", async ({ page }) => {
  const state = await installProfessionalMock(page);
  await installProjectConversation(page);
  const writes = observeWrites(page);
  await page.route(`**${directorPath}/threads/${projectThread}/messages`, (route) =>
    route.fulfill({ status: 202, json: { thread_id: projectThread, turn_id: "turn-focus" } }),
  );
  await page.goto(`/projects/${PROJECT_ID}/scenes/${SCENE_ID}`);
  await page.getByRole("button", { name: "展开镜头关系图" }).click();
  await page.getByRole("button", { name: "聚焦镜头 2", exact: true }).click();
  await expect(page.getByTestId("cinematic-canvas")).toHaveAttribute(
    "data-shot-id",
    SECOND_SHOT_ID,
  );
  await page.getByRole("button", { name: "展开镜头关系图" }).click();
  await page.getByRole("button", { name: "共同关注", exact: true }).click();
  await page.getByRole("button", { name: "共同关注镜头 1", exact: true }).click();
  await page.getByRole("button", { name: "共同关注镜头 2", exact: true }).click();
  await page.getByRole("button", { name: "与导演讨论所选" }).click();
  const rail = page.getByRole("complementary", { name: "项目导演对话" });
  const question = rail.getByRole("textbox", { name: "给导演的想法" });
  await expect(question).toBeFocused();
  await expect(rail.getByTestId("director-current-scope")).toContainText("关注镜头 1、2");
  await expect(page.getByTestId("resonance-stage").getByRole("textbox")).toHaveCount(0);
  await expect(page.getByRole("textbox", { name: "给导演的想法" })).toHaveCount(1);
  await question.fill("让沉默更有力量");
  expect(writes).toEqual([]);
  expect(
    state.editing.requests.filter(
      (request) =>
        ["POST", "PATCH", "DELETE"].includes(request.method) &&
        !request.path.endsWith("/workspace-state") &&
        !request.path.endsWith("/references/resolve"),
    ),
  ).toEqual([]);
  const sending = page.waitForRequest(
    (request) =>
      request.method() === "POST" && new URL(request.url()).pathname.endsWith("/messages"),
  );
  await rail.getByTestId("director-agent-send").click();
  expect((await sending).postDataJSON()).toMatchObject({
    content: "让沉默更有力量",
    intent: "conversation",
    ui_context: {
      selected_refs: [
        { kind: "scene", id: SCENE_ID },
        { kind: "shot", id: SECOND_SHOT_ID },
        { kind: "shot", id: SHOT_ID },
      ],
    },
  });
  expect(writes).toEqual([`POST ${directorPath}/threads/${projectThread}/messages`]);
});

test("tether carries both shots to the same director without leaving the world", async ({
  page,
}) => {
  await installProfessionalMock(page);
  await installProjectConversation(page);
  const writes = observeWrites(page);
  await page.goto(`/projects/${PROJECT_ID}/scenes/${SCENE_ID}`);
  await page.getByRole("button", { name: "展开镜头关系图" }).click();
  const first = await page.locator(`[data-world-shot="${SHOT_ID}"]`).boundingBox();
  const second = await page.locator(`[data-world-shot="${SECOND_SHOT_ID}"]`).boundingBox();
  expect(first).not.toBeNull();
  expect(second).not.toBeNull();
  await page.mouse.move(first!.x + first!.width / 2, first!.y + first!.height / 2);
  await page.mouse.down();
  await page.mouse.move(second!.x + second!.width / 2, second!.y + second!.height / 2, {
    steps: 10,
  });
  await page.mouse.up();
  const rail = page.getByRole("complementary", { name: "项目导演对话" });
  await expect(rail.getByTestId("director-current-scope")).toContainText("关注镜头 1、2");
  await expect(rail.getByRole("textbox", { name: "给导演的想法" })).toHaveValue("");
  expect(writes).toEqual([]);
  await expect(page.getByTestId("resonance-world")).toBeVisible();
  await page.getByRole("button", { name: "清除共同关注" }).click();
  await expect(page.locator(".rs-attention")).toHaveCount(0);
  await expect(rail.getByTestId("director-current-scope")).not.toContainText("关注镜头");
});

test("touch-size controls, keyboard focus and reduced motion at 390px", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.emulateMedia({ reducedMotion: "reduce" });
  await installProfessionalMock(page);
  await page.goto(`/projects/${PROJECT_ID}/scenes/${SCENE_ID}`);
  await expect(page.getByTestId("resonance-stage").getByRole("textbox")).toHaveCount(0);
  await page.getByRole("button", { name: "展开镜头关系图" }).focus();
  await page.keyboard.press("Enter");
  await page.getByRole("button", { name: "聚焦镜头 2", exact: true }).focus();
  await page.keyboard.press("Enter");
  await expect(page.getByTestId("cinematic-canvas")).toHaveAttribute(
    "data-shot-id",
    SECOND_SHOT_ID,
  );
  const layout = await page.evaluate(() => ({
    width: innerWidth,
    scroll: document.documentElement.scrollWidth,
    director: document
      .querySelector('[data-testid="director-companion"]')!
      .getBoundingClientRect()
      .toJSON(),
    stage: document.querySelector(".rs-stage")!.getBoundingClientRect().toJSON(),
  }));
  expect(layout.scroll).toBeLessThanOrEqual(layout.width);
  expect(layout.director.bottom).toBeLessThanOrEqual(layout.stage.bottom);
  expect(layout.director.right).toBeLessThanOrEqual(layout.width);
  const trigger = await page.getByRole("button", { name: "查看镜头建议和回执" }).boundingBox();
  expect(trigger!.width).toBeGreaterThanOrEqual(44);
  expect(trigger!.height).toBeGreaterThanOrEqual(44);
});

test("portrait footage keeps director access within the mobile first screen", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const state = await installProfessionalMock(page);
  state.formalKeyframeArtifactId = "portrait";
  await page.route("**/artifacts/portrait/content?**", (route) =>
    route.fulfill({
      contentType: "image/svg+xml",
      body: '<svg xmlns="http://www.w3.org/2000/svg" width="900" height="1600"><rect width="900" height="1600" fill="#28333c"/></svg>',
    }),
  );
  await openSceneWithWorkspace(page, `/projects/${PROJECT_ID}/scenes/${SCENE_ID}`);
  await expect(page.getByTestId("shot-keyframe")).toBeVisible();
  await expect
    .poll(() =>
      page
        .getByTestId("shot-keyframe")
        .evaluate((node) => (node as HTMLImageElement).naturalHeight),
    )
    .toBe(1600);
  const layout = await page.evaluate(() => ({
    viewport: innerHeight,
    image: document.querySelector('[data-testid="shot-keyframe"]')!.getBoundingClientRect().height,
    director: document.querySelector('[data-testid="director-companion"]')!.getBoundingClientRect()
      .bottom,
    sections: Array.from(
      document.querySelectorAll(
        ".institution-brandbar, .qc-scene-focus-header, .rs-stage, .qc-cinematic-canvas",
      ),
    ).map((element) => ({
      name: element.className,
      box: element.getBoundingClientRect().toJSON(),
    })),
  }));
  expect(layout.image).toBeLessThanOrEqual(layout.viewport * 0.38 + 1);
  expect(layout.director, JSON.stringify(layout)).toBeLessThanOrEqual(layout.viewport);
});

test("contextual intent reaches the existing director endpoint once and errors stay truthful", async ({
  page,
}) => {
  const state = await installProfessionalMock(page);
  await installProjectConversation(page);
  const writes = observeWrites(page);
  const requests: Record<string, unknown>[] = [];
  await page.route(`**/director/shots/${SHOT_ID}/suggestion`, async (route) => {
    requests.push(route.request().postDataJSON());
    await route.fulfill({
      status: 503,
      contentType: "application/json",
      body: JSON.stringify({ detail: "导演暂时离线" }),
    });
  });
  await page.goto(`/projects/${PROJECT_ID}/scenes/${SCENE_ID}`);
  await page.getByRole("button", { name: "查看镜头建议和回执" }).click();
  const question = page.getByRole("textbox", { name: "给导演的想法" });
  await question.fill("先让她犹豫，再抬起头");
  await page.getByTestId("shot-inspector-director").getByRole("button").first().click();
  await expect(page.getByRole("textbox", { name: "导演要求", exact: true })).toHaveCount(0);
  expect(writes).toEqual([]);
  await page
    .getByRole("complementary", { name: "项目导演对话" })
    .getByTestId("request-shot-director-suggestion")
    .click();
  await expect(page.getByTestId("shot-director-suggestion-panel")).toContainText("建议生成失败");
  await expect(page.locator(".rs-presence")).toHaveAttribute("data-status", "failed");
  expect(requests).toHaveLength(1);
  expect(requests[0]).toMatchObject({
    scene_id: SCENE_ID,
    shot_id: SHOT_ID,
    expected_shot_version: 1,
    user_instruction: "先让她犹豫，再抬起头",
  });
  expect(state.candidates).toHaveLength(0);
  expect(state.shotVersion).toBe(1);
  await expect(question).toHaveValue("先让她犹豫，再抬起头");
  await page.getByTestId("shot-inspector-director").getByRole("button").first().click();
  await expect(page.getByTestId("director-companion")).toHaveAttribute("data-state", "failed");
});

test("enclosure selects spatial targets and Escape cancels a pending gesture", async ({ page }) => {
  await installProfessionalMock(page);
  await page.goto(`/projects/${PROJECT_ID}/scenes/${SCENE_ID}`);
  await page.getByRole("button", { name: "展开镜头关系图" }).click();
  const map = await page.locator(".rs-map").boundingBox();
  const start = { x: map!.x + 2, y: map!.y + 5 };
  const end = { x: map!.x + map!.width * 0.68, y: map!.y + 145 };
  await page.mouse.move(start.x, start.y);
  await page.mouse.down();
  await page.mouse.move(end.x, end.y, { steps: 8 });
  await page.mouse.up();
  await expect(page.locator(".rs-attention")).toHaveText("共同关注 · 镜 1 / 镜 2");
  await page.mouse.move(start.x, start.y);
  await page.mouse.down();
  await page.mouse.move(end.x, end.y, { steps: 8 });
  await page.keyboard.press("Escape");
  await page.mouse.up();
  await expect(page.locator(".rs-enclosure")).toHaveCount(0);
  await expect(page.locator(".rs-attention")).toHaveCount(0);
  await expect(page.getByTestId("resonance-world")).toBeVisible();
});

test("keyboard can connect two moments without dragging or writing", async ({ page }) => {
  const state = await installProfessionalMock(page);
  await openSceneWithWorkspace(page, `/projects/${PROJECT_ID}/scenes/${SCENE_ID}`);
  // The loading canvas has no Shot identity and is replaced when the first
  // Shot arrives. Exercise keyboard actions on the actual selected Shot.
  await expect(page.getByTestId("cinematic-canvas")).toHaveAttribute("data-shot-id", SHOT_ID);
  await page.getByRole("button", { name: "展开镜头关系图" }).press("Enter");
  await page.getByRole("button", { name: "共同关注", exact: true }).press("Enter");
  await page.getByRole("button", { name: "共同关注镜头 2", exact: true }).press("Space");
  await page.getByRole("button", { name: "共同关注镜头 1", exact: true }).press("Space");
  await page.getByRole("button", { name: "衔接这两刻" }).press("Enter");
  const rail = page.getByRole("complementary", { name: "项目导演对话" });
  await expect(rail.getByRole("textbox", { name: "给导演的想法" })).toBeFocused();
  await expect(rail.getByTestId("director-current-scope")).toContainText("关注镜头 1、2");
  expect(
    state.editing.requests.filter(
      (request) =>
        ["POST", "PATCH", "DELETE"].includes(request.method) &&
        !request.path.endsWith("/workspace-state") &&
        !request.path.endsWith("/references/resolve"),
    ),
  ).toEqual([]);
});

test("opening the project director from the canvas preserves the design draft", async ({
  page,
}) => {
  await installProfessionalMock(page);
  await installProjectConversation(page);
  const writes = observeWrites(page);
  await page.goto(`/projects/${PROJECT_ID}/scenes/${SCENE_ID}`);
  const prompts = page.getByTestId("shot-design-prompts");
  await prompts.getByRole("button").first().click();
  await page.getByLabel("图片提示词").fill("保留她的沉默");
  await page.getByRole("button", { name: "查看镜头建议和回执" }).click();
  const rail = page.getByRole("complementary", { name: "项目导演对话" });
  await expect(rail.getByRole("textbox", { name: "给导演的想法" })).toBeFocused();
  await expect(rail.getByTestId("director-agent-dirty-guard")).toBeVisible();
  await expect(rail.getByTestId("director-agent-send")).toBeDisabled();
  await expect(page.getByLabel("图片提示词")).toHaveValue("保留她的沉默");
  await expect(page.getByTestId("shot-primary-save")).toBeEnabled();
  expect(writes).toEqual([]);
});

test("changing shots switches the canvas and Director scope while retaining the project draft", async ({
  page,
}) => {
  await installProfessionalMock(page);
  await installProjectConversation(page);
  const writes = observeWrites(page);
  await page.goto(`/projects/${PROJECT_ID}/scenes/${SCENE_ID}`);
  const rail = page.getByRole("complementary", { name: "项目导演对话" });
  const draft = rail.getByRole("textbox", { name: "给导演的想法" });
  const visual = await page.getByLabel("画面描述").elementHandle();
  if (!visual) throw new Error("Missing mounted shot form");
  await page.getByRole("button", { name: "查看镜头建议和回执" }).click();
  await expect(rail.getByTestId("director-current-scope")).toContainText("镜头 1");
  const projectDraft = "讨论整部作品的动作节奏";
  await draft.fill(projectDraft);
  await page.getByRole("button", { name: "展开镜头关系图" }).click();
  await page.getByRole("button", { name: "聚焦镜头 2", exact: true }).click();
  await expect(page.getByTestId("resonance-stage").getByRole("textbox")).toHaveCount(0);
  await page.getByRole("button", { name: "查看镜头建议和回执" }).click();
  await expect(page.getByTestId("shot-inspector")).toHaveAttribute("data-shot-id", SECOND_SHOT_ID);
  expect(await visual.evaluate((input) => input.isConnected)).toBe(true);
  await expect(rail.getByTestId("director-current-scope")).toContainText("镜头 2");
  await expect(draft).toHaveValue(projectDraft);
  await page.getByTestId(`shot-strip-card-${SHOT_ID}`).click();
  await page.getByRole("button", { name: "查看镜头建议和回执" }).click();
  await expect(page.getByTestId("shot-inspector")).toHaveAttribute("data-shot-id", SHOT_ID);
  expect(await visual.evaluate((input) => input.isConnected)).toBe(true);
  await expect(rail.getByTestId("director-current-scope")).toContainText("镜头 1");
  await expect(draft).toHaveValue(projectDraft);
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
  await page.goto(`/projects/${PROJECT_ID}/scenes/${SCENE_ID}`);
  await page.getByRole("button", { name: "查看镜头建议和回执" }).click();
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
  await expect(rail.getByTestId("director-current-scope")).toContainText("镜头 1");
  expect(writes).toEqual([]);
});

test("the inspector sits beside the canvas without covering it", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await installProfessionalMock(page);
  await page.goto(`/projects/${PROJECT_ID}/scenes/${SCENE_ID}`);
  await expect(page.getByTestId("shot-inspector")).toBeVisible();
  const geometry = await page.evaluate(() =>
    [".rs-stage", "[data-testid='shot-inspector']"].map((selector) =>
      document.querySelector(selector)!.getBoundingClientRect().toJSON(),
    ),
  );
  await test.info().attach("inspector-layout", {
    body: JSON.stringify(geometry, null, 2),
    contentType: "application/json",
  });
  expect(geometry[1].left).toBeGreaterThanOrEqual(geometry[0].right);
  await page.getByTestId("shot-inspector-details").getByRole("button").first().click();
  await expect(page.getByTestId("shot-details-sheet")).toBeVisible();
});

for (const width of [390, 768]) {
  test(`compact inspector stays inside the viewport and preserves drafts across preview jumps at ${width}px`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 844 });
    const state = await installProfessionalMock(page);
    await page.goto(`/projects/${PROJECT_ID}/scenes/${SCENE_ID}`);
    const inspector = page.getByTestId("shot-inspector");
    await expect(inspector).toBeVisible();

    const expectUnclipped = async () => {
      const geometry = await page.evaluate(() => {
        const viewportRight = document.documentElement.clientWidth;
        const selectors = [
          ".qc-scene-header-actions",
          '[data-testid="shot-inspector"]',
          '[data-testid="shot-inspector"] textarea',
          '[data-testid="shot-inspector"] input',
          '[data-testid="shot-inspector"] button',
        ];
        return [...document.querySelectorAll(selectors.join(","))]
          .map((element) => ({
            element: element.getAttribute("aria-label") || element.className,
            box: element.getBoundingClientRect().toJSON(),
            viewportRight,
          }))
          .filter(({ box }) => box.width > 0 && box.height > 0);
      });
      for (const item of geometry) {
        expect(item.box.left, JSON.stringify(item)).toBeGreaterThanOrEqual(0);
        expect(item.box.right, JSON.stringify(item)).toBeLessThanOrEqual(item.viewportRight + 1);
      }
    };
    await expectUnclipped();
    const edit = page.getByRole("button", { name: "编辑镜头", exact: true });
    await expect(edit).toBeInViewport();
    await edit.press("Enter");
    const visual = page.getByRole("textbox", { name: "画面描述", exact: true });
    await expect(visual).toBeFocused();
    await expect(visual).toBeInViewport();
    const dialogue = page.getByRole("textbox", { name: "对白／旁白文本", exact: true });
    await dialogue.fill("窄屏未保存草稿");
    await inspector.getByRole("button", { name: /^镜头参数/ }).click();
    await expect(page.getByRole("spinbutton", { name: "时长（秒）", exact: true })).toBeVisible();
    await expectUnclipped();
    await page.getByRole("button", { name: "返回预览", exact: true }).click();
    await expect(edit).toBeFocused();
    await expect(edit).toBeInViewport();
    await edit.press("Enter");
    await expect(visual).toBeFocused();
    await expect(dialogue).toHaveValue("窄屏未保存草稿");
    await expect(inspector).toHaveAttribute("data-shot-id", SHOT_ID);
    expect(
      state.editing.requests.filter(
        (request) =>
          ["POST", "PATCH", "PUT", "DELETE"].includes(request.method) &&
          !request.path.endsWith("/workspace-state") &&
          !request.path.endsWith("/references/resolve"),
      ),
    ).toEqual([]);
  });
}

test.describe("touch and silent feedback", () => {
  test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });
  test("tap equivalents select attention and status remains legible without animation or sound", async ({
    page,
  }) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await installProfessionalMock(page);
    await installProjectConversation(page);
    const writes = observeWrites(page);
    await page.addInitScript(() => {
      const createOscillator = AudioContext.prototype.createOscillator;
      AudioContext.prototype.createOscillator = function () {
        document.documentElement.setAttribute("data-media-played", "true");
        return createOscillator.call(this);
      };
      document.addEventListener(
        "play",
        () => document.documentElement.setAttribute("data-media-played", "true"),
        true,
      );
    });
    await page.route("**/director/turns?**", async (route) =>
      route.fulfill({
        json: [
          {
            id: "turn-current",
            status: "thinking",
            intent_snapshot: { user_instruction: "让她先倾听" },
            request_summary: {},
            output_snapshot: {},
            response_summary: {},
            step_count: 1,
            revision: 1,
          },
        ],
      }),
    );
    await page.goto(`/projects/${PROJECT_ID}/scenes/${SCENE_ID}`);
    await page.getByRole("button", { name: "展开镜头关系图" }).tap();
    await page.getByRole("button", { name: "共同关注", exact: true }).tap();
    await page.getByRole("button", { name: "共同关注镜头 1", exact: true }).tap();
    await expect(page.locator(".rs-attention")).toHaveText("共同关注 · 镜 1");
    const companion = page.getByRole("button", { name: "查看镜头建议和回执" });
    await expect(companion.getByRole("status")).toHaveText("正在构思");
    expect(await page.evaluate(() => matchMedia("(prefers-reduced-motion: reduce)").matches)).toBe(
      true,
    );
    expect(
      await companion.evaluate(
        (node) =>
          node
            .getAnimations({ subtree: true })
            .filter(
              (animation) => animation.effect?.getComputedTiming().activeDuration === Infinity,
            ).length,
      ),
    ).toBe(0);
    await companion.tap();
    const rail = page.getByRole("complementary", { name: "项目导演对话" });
    await expect(rail.getByTestId("director-current-scope")).toContainText("镜头 1");
    await expect(rail.getByRole("textbox", { name: "给导演的想法" })).toBeVisible();
    await expect(page.locator("html")).not.toHaveAttribute("data-media-played", "true");
    expect(writes).toEqual([]);
  });
});
