import { expect, test } from "@playwright/test";

import {
  EDITING_PROPOSAL_ID,
  EDITING_PROPOSAL_ITEM_ID,
  EDIT_SESSION_ID,
  PROJECT_ID,
  SECOND_SHOT_ID,
  installProfessionalMock,
} from "./professional-mocks";

const EDIT_SESSIONS_PATH = `/api/v1/projects/${PROJECT_ID}/edit-sessions`;
const EDIT_SESSION_PATH = `${EDIT_SESSIONS_PATH}/${EDIT_SESSION_ID}`;
const MANIFEST_PATH = `/api/v1/projects/${PROJECT_ID}/opencut-manifest`;

test("export voices are previewed and confirmed per operation after selecting a connection", async ({
  page,
}) => {
  const materialFingerprint = "b".repeat(64);
  const state = await installProfessionalMock(page, {
    preparedFilmFingerprint: materialFingerprint,
  });
  const binding = "88888888-8888-4888-8888-888888888888";
  const requests: string[] = [];
  const story = "河灯沿着水面慢慢漂远。";
  await page.route("**/api/v1/workspaces/*/model-bindings", (route) =>
    route.fulfill({
      json: [
        {
          id: binding,
          connection_name: "工作室语音",
          model_id: "narrator",
          enabled: true,
          media_type: "voice",
          purpose: "voice",
          voice_ids: ["soft", "clear"],
        },
      ],
    }),
  );
  await page.route("**/final-film/prepare*", async (route) => {
    const body = route.request().postDataJSON();
    const action = new URL(route.request().url()).pathname.split("/").pop()!;
    requests.push(action);
    expect(body.voice_selection.binding_id).toBe(binding);
    const voice = body.voice_selection.voice_id;
    const fingerprint = (voice === "soft" ? "a" : "c").repeat(64);
    if (action === "prepare-preview")
      return route.fulfill({
        json: {
          project_id: PROJECT_ID,
          edit_session_id: EDIT_SESSION_ID,
          timeline_version: 1,
          preparation_fingerprint: fingerprint,
          operations: [
            {
              operation_key: voice,
              shot_number: 1,
              kind: "voice",
              dialogue: story,
              requires_provider: true,
              model_identity: { model_id: "narrator" },
            },
          ],
          reuse: [],
          blockers: [],
          max_external_model_operations: 1,
        },
      });
    expect(voice).toBe("clear");
    expect(body.preparation_fingerprint).toBe(fingerprint);
    if (action === "prepare-authorizations") {
      expect(body.operation_keys).toEqual(["clear"]);
      return route.fulfill({ json: ["grant-for-clear"] });
    }
    expect(body.command_authorization_ids).toEqual(["grant-for-clear"]);
    return route.fulfill({
      status: 202,
      json: { node_run_ids: [], preparation_fingerprint: materialFingerprint },
    });
  });
  await page.goto(`/projects/${PROJECT_ID}?tool=editing`);
  await page.getByTestId("create-edit-session").click();
  await page.getByText("本次导出配音", { exact: true }).click();
  const model = page.getByRole("combobox", { name: "本次语音模型" });
  // The input is rendered while the disclosure still clips and scrolls its contents.
  // Choose the model after that motion settles, not at an intermediate click position.
  await expect(
    page
      .locator('.ant-collapse-panel-active:not([class*="ant-motion-collapse"])')
      .filter({ has: model }),
  ).toBeVisible();
  await model.click();
  await expect(model).toHaveAttribute("aria-expanded", "true");
  await page.getByRole("option", { name: "narrator · 工作室语音", exact: true }).click();
  const voice = page.getByRole("combobox", { name: "本次音色" });
  await voice.click();
  await page.getByRole("option", { name: "soft", exact: true }).click();
  await page.getByTestId("export-final-film").click();
  const confirm = page.getByRole("button", { name: "确认所选操作并导出" });
  await expect(confirm).toBeDisabled();
  await expect(page.getByText("「" + story + "」")).toBeVisible();
  await page.getByRole("checkbox", { name: /配音.*narrator/ }).check();
  await voice.click();
  await page.getByRole("option", { name: "clear", exact: true }).click();
  await expect(confirm).toHaveCount(0);
  await page.getByTestId("export-final-film").click();
  await expect(confirm).toBeDisabled();
  expect(requests).toEqual(["prepare-preview", "prepare-preview"]);
  await page.getByRole("checkbox", { name: /配音.*narrator/ }).check();
  const rendering = page.waitForResponse(
    (response) =>
      response.request().method() === "POST" &&
      new URL(response.url()).pathname === `/api/v1/projects/${PROJECT_ID}/final-film/render`,
  );
  await confirm.click();
  const render = await rendering;
  expect(render.ok()).toBe(true);
  expect(await render.request().headerValue("Idempotency-Key")).toBe(
    `final-${EDIT_SESSION_ID}-1-${materialFingerprint}`,
  );
  await expect(page.getByTestId("final-film-result")).toContainText(
    "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
  );
  expect(requests).toEqual([
    "prepare-preview",
    "prepare-preview",
    "prepare-authorizations",
    "prepare",
  ]);
  expect(
    state.editing.requests.filter(({ path }) => path.endsWith("/final-film/render")),
  ).toHaveLength(1);
});

function clone<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T;
}

test("Final Film export prepares and renders the exact persisted timeline", async ({ page }) => {
  const state = await installProfessionalMock(page);
  await page.goto(`/projects/${PROJECT_ID}?tool=editing`);
  await page.getByTestId("create-edit-session").click();
  await expect(page.getByTestId("edit-session-editor")).toBeVisible();

  await page.getByTestId("export-final-film").click();

  const result = page.getByTestId("final-film-result");
  await expect(result).toContainText("cccccccc-cccc-4ccc-8ccc-cccccccccccc");
  await expect(page.getByTestId("final-film-player")).toHaveAttribute(
    "src",
    `/api/v1/projects/${PROJECT_ID}/artifacts/cccccccc-cccc-4ccc-8ccc-cccccccccccc/content?workspace_id=workspace-professional`,
  );
  const finalFilmWrites = state.editing.requests.filter((request) =>
    request.path.includes("/final-film/"),
  );
  expect(finalFilmWrites).toEqual([
    {
      method: "POST",
      path: `/api/v1/projects/${PROJECT_ID}/final-film/prepare-preview`,
      body: { edit_session_id: EDIT_SESSION_ID, expected_timeline_version: 1 },
    },
    {
      method: "POST",
      path: `/api/v1/projects/${PROJECT_ID}/final-film/prepare`,
      body: {
        edit_session_id: EDIT_SESSION_ID,
        expected_timeline_version: 1,
        preparation_fingerprint: "a".repeat(64),
        command_authorization_ids: [],
      },
    },
    {
      method: "POST",
      path: `/api/v1/projects/${PROJECT_ID}/final-film/render`,
      body: {
        edit_session_id: EDIT_SESSION_ID,
        expected_timeline_version: 1,
        name: "V1 Final Film",
      },
    },
  ]);
});

test("professional edit: formal manifest → persisted session → proposal-only suggestion", async ({
  page,
}) => {
  const state = await installProfessionalMock(page);
  await page.route(`**${EDIT_SESSIONS_PATH}`, (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    const session = state.editing.session;
    return route.fulfill({
      json: state.editing.created
        ? [{ ...session, clip_count: session.timeline.clips.length }]
        : [],
    });
  });
  const initialProductionFacts = {
    shotVersion: state.shotVersion,
    visual: state.visual,
    assets: clone(state.assets),
    annotations: clone(state.annotations),
    revisions: clone(state.revisions),
  };

  // The production monitor consumes the current formal OpenCut v2 contract.
  await page.goto(`/projects/${PROJECT_ID}?tool=production`);
  await expect(page.getByTestId("production-monitor")).toBeVisible();
  await expect(page.getByRole("heading", { name: "剪辑成片" })).toHaveCount(0);

  // No session yet: the edit page is a read-only formal manifest preview.
  await page.goto(`/projects/${PROJECT_ID}?tool=editing`);
  await expect(page.getByTestId("editing-workspace")).toBeVisible();
  await expect(page.getByRole("heading", { name: "剪辑成片" })).toBeVisible();
  await expect(page.getByTestId("editing-read-only")).toBeVisible();
  const inventory = page.getByTestId("editing-source-inventory");
  await expect(inventory.getByRole("table")).toBeHidden();
  await inventory.getByRole("button", { name: /^正式素材清单/ }).click();
  await expect(inventory.getByRole("table")).toBeVisible();
  await expect(page.getByRole("region", { name: "已有剪辑会话" })).toContainText("暂无剪辑会话");
  const formalPreviewClip = page.getByTestId("editing-clip").first();
  await expect(formalPreviewClip.getByRole("cell")).toHaveText([
    "正式视频",
    "片段 1 · 镜头 #1",
    "0–5 秒",
    "正式素材已交付",
  ]);
  await expect(formalPreviewClip).toContainText("正式素材已交付");
  await expect(formalPreviewClip).not.toContainText(/[0-9a-f]{8}-[0-9a-f-]{27,}/i);
  await expect(formalPreviewClip).not.toContainText("artifact-video");
  await expect(page.getByTestId("create-edit-session")).toBeEnabled();

  // Creation is explicit and unique: one CSRF fetch followed by one POST.
  await page.getByTestId("create-edit-session").click();
  await expect(page).toHaveURL(`/projects/${PROJECT_ID}?tool=editing&sessionId=${EDIT_SESSION_ID}`);
  await expect(page.getByTestId("edit-session-editor")).toBeVisible();
  await expect(page.getByTestId("edit-session-version")).toHaveText("v1");
  await expect(page.getByTestId("edit-session-lineage")).toContainText("lineage_readonly");
  await expect(page.getByTestId("edit-session-clip")).toHaveCount(2);

  const createRequests = state.editing.requests.filter(
    (request) => request.path === EDIT_SESSIONS_PATH && request.method === "POST",
  );
  expect(createRequests).toHaveLength(1);
  expect(createRequests[0]).toEqual({ method: "POST", path: EDIT_SESSIONS_PATH, body: {} });
  const createIndex = state.editing.requests.indexOf(createRequests[0]);
  expect(state.editing.requests[createIndex - 1]).toEqual({
    method: "GET",
    path: "/api/v1/auth/csrf",
    body: {},
  });
  expect(state.editing.requests.filter((request) => request.path === MANIFEST_PATH)).toHaveLength(
    1,
  );

  // Reorder and duration edits stay local until the explicit save.
  const timelineBeforeManualEdit = clone(state.editing.session.timeline);
  await page.getByLabel("镜头 1 时长").fill("2.5");
  await page.getByTestId("move-clip-down-0").click();
  await expect(page.getByTestId("edit-session-dirty")).toHaveText("有未保存修改");
  await expect(page.getByLabel("镜头 1 时长")).toHaveValue("4");
  await expect(page.getByLabel("镜头 2 时长")).toHaveValue("2.5");
  expect(state.editing.session.timeline).toEqual(timelineBeforeManualEdit);

  const initialClips = timelineBeforeManualEdit.clips;
  const savedTimeline = {
    clips: [
      { ...initialClips[1], order: 1 },
      { ...initialClips[0], duration_seconds: 2.5, order: 2 },
    ],
    metadata: { ...timelineBeforeManualEdit.metadata },
  };
  const lineageBeforeSave = clone(state.editing.session.production_lineage);

  // Save only the editable timeline and let the server response become v2.
  await page.getByTestId("save-edit-timeline").click();
  await expect(page.getByText(/时间线已保存/)).toBeVisible();
  const saveRequests = state.editing.requests.filter(
    (request) => request.path === `${EDIT_SESSION_PATH}/timeline` && request.method === "PATCH",
  );
  expect(saveRequests).toHaveLength(1);
  expect(saveRequests[0]).toEqual({
    method: "PATCH",
    path: `${EDIT_SESSION_PATH}/timeline`,
    body: { timeline: savedTimeline, expected_session_version: 1 },
  });
  expect(saveRequests[0].body).not.toHaveProperty("production_lineage");
  expect(JSON.stringify(saveRequests[0].body)).not.toContain("production_lineage");
  expect(state.editing.session.version).toBe(2);
  expect(state.editing.session.timeline).toEqual(savedTimeline);
  expect(state.editing.session.production_lineage).toEqual(lineageBeforeSave);

  // Reopen the exact URL and prove the saved server state, not a fresh manifest,
  // is the editor baseline.
  await page.reload();
  await expect(page.getByTestId("edit-session-editor")).toBeVisible();
  await expect(page.getByTestId("edit-session-version")).toHaveText("v2");
  await expect(page.getByLabel("镜头 1 时长")).toHaveValue("4");
  await expect(page.getByLabel("镜头 2 时长")).toHaveValue("2.5");
  await expect(page.getByTestId("edit-session-clip").nth(0)).toContainText(SECOND_SHOT_ID);
  const sessionGets = state.editing.requests.filter(
    (request) => request.path === EDIT_SESSION_PATH && request.method === "GET",
  );
  expect(sessionGets).toHaveLength(2);
  expect(sessionGets).toEqual([
    { method: "GET", path: EDIT_SESSION_PATH, body: {} },
    { method: "GET", path: EDIT_SESSION_PATH, body: {} },
  ]);

  // Export is read-only and uses the same exact persisted session identity.
  await page.getByText("更多操作", { exact: true }).click();
  await page.getByTestId("export-edit-session").click();
  const exportPanel = page.getByTestId("edit-session-export");
  await expect(exportPanel).toContainText("dramaforge-edit-v1");
  await expect(exportPanel).toContainText("6.5");
  await expect(exportPanel).toContainText("2");
  const exportRequests = state.editing.requests.filter(
    (request) => request.path === `${EDIT_SESSION_PATH}/export` && request.method === "GET",
  );
  expect(exportRequests).toEqual([
    { method: "GET", path: `${EDIT_SESSION_PATH}/export`, body: {} },
  ]);
  expect(state.editing.session.timeline).toEqual(savedTimeline);
  expect(state.editing.session.production_lineage).toEqual(lineageBeforeSave);

  // The suggestion request uses the actual reopened v2 and remains pending;
  // it is not an implicit timeline apply or save.
  const timelineBeforeSuggestion = clone(state.editing.session.timeline);
  const lineageBeforeSuggestion = clone(state.editing.session.production_lineage);
  await page.getByRole("button", { name: "导演剪辑建议", exact: true }).click();
  const directorDraft = page.getByRole("textbox", { name: "给导演的想法" });
  await directorDraft.fill("让开场更快进入冲突");
  await expect(page.getByRole("textbox", { name: "剪辑导演要求" })).toHaveCount(0);
  // The suggestion trigger now lives in the editing workspace itself.
  await page.getByTestId("request-editing-director-suggestion").click();
  const preview = page.getByTestId("editing-suggestion-preview");
  await expect(preview).toBeVisible();
  await expect(preview).toHaveAttribute("data-proposal-id", EDITING_PROPOSAL_ID);
  await expect(preview).toHaveAttribute("data-item-id", EDITING_PROPOSAL_ITEM_ID);
  await expect(page.getByTestId("editing-suggestion-base-version")).toHaveText("v2");
  await expect(page.getByTestId("editing-suggestion-model-evidence")).toContainText(
    "upstream/editor-e2e",
  );
  await expect(page.getByTestId("editing-suggestion-model-evidence")).toContainText("99999999");
  await expect(page.getByTestId("editing-suggestion-pending-status")).toHaveText("待确认");
  await expect(preview).toContainText("待确认建议预览，不是已应用的时间线事件");
  await expect(page.getByTestId("editing-suggestion-operation")).toHaveCount(3);
  await expect(page.getByTestId("editing-suggestion-operation").nth(0)).toHaveAttribute(
    "data-operation",
    "reorder_clips",
  );
  await expect(page.getByTestId("editing-suggestion-operation").nth(0)).toContainText(
    "edit-clip-1 → edit-clip-2",
  );
  await expect(page.getByTestId("editing-suggestion-operation").nth(1)).toHaveAttribute(
    "data-operation",
    "set_clip_duration",
  );
  await expect(page.getByTestId("editing-suggestion-operation").nth(1)).toContainText(
    "片段 edit-clip-2 · 时长 4s",
  );
  await expect(page.getByTestId("editing-suggestion-operation").nth(2)).toHaveAttribute(
    "data-operation",
    "set_clip_subtitle",
  );
  await expect(page.getByTestId("editing-suggestion-operation").nth(2)).toContainText("停一下。");
  await expect(page.getByTestId("editing-suggestion-rationale")).toContainText(
    "让开场更快进入冲突",
  );
  await expect(page.getByTestId("editing-suggestion-benefit")).toHaveText(
    "只形成待审核建议，不改变正式生产产物。",
  );
  await expect(page.getByTestId("editing-suggestion-cost")).toHaveText(
    "需要人工确认并保存时间线版本。",
  );
  await expect(page.getByTestId("editing-suggestion-risk")).toHaveText(
    "顺序或时长变化会影响剪辑节奏。",
  );
  await expect(page.getByTestId("editing-suggestion-impact")).toHaveText(
    "仅影响当前 EditSession；production lineage 保持只读。",
  );

  const suggestionRequests = state.editing.requests.filter(
    (request) =>
      request.path === `${EDIT_SESSION_PATH}/director-suggestion` && request.method === "POST",
  );
  expect(suggestionRequests).toHaveLength(1);
  await expect(directorDraft).toHaveValue("让开场更快进入冲突");
  expect(suggestionRequests[0]).toEqual({
    method: "POST",
    path: `${EDIT_SESSION_PATH}/director-suggestion`,
    body: {
      expected_session_version: state.editing.session.version,
      user_instruction: "让开场更快进入冲突",
      request_key: expect.stringMatching(/^editing-suggestion:[0-9a-f-]{36}$/),
    },
  });
  expect(suggestionRequests[0].body).not.toHaveProperty("project_id");
  expect(suggestionRequests[0].body).not.toHaveProperty("session_id");
  expect(suggestionRequests[0].body).not.toHaveProperty("production_lineage");
  expect(state.editing.suggestionResponses).toHaveLength(1);
  expect(state.editing.suggestionResponses[0]).toMatchObject({
    proposal_id: EDITING_PROPOSAL_ID,
    item_id: EDITING_PROPOSAL_ITEM_ID,
  });
  expect(state.editing.session.timeline).toEqual(timelineBeforeSuggestion);
  expect(state.editing.session.production_lineage).toEqual(lineageBeforeSuggestion);
  expect(saveRequests).toHaveLength(1);
  await expect(page.getByTestId("save-edit-timeline")).toBeDisabled();

  // Suggestion generation must not dispatch provider/runtime/worker/generation work
  // or mutate any formal production fact.
  expect(
    state.editing.requests.filter((request) =>
      /provider|runtime|worker|generation|node-runs|\/professional\/shots\//i.test(request.path),
    ),
  ).toEqual([]);
  expect({
    shotVersion: state.shotVersion,
    visual: state.visual,
    assets: state.assets,
    annotations: state.annotations,
    revisions: state.revisions,
  }).toEqual(initialProductionFacts);
});
