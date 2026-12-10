import { selectValue } from "./selectValue";
import { expect, test } from "@playwright/test";

import {
  PROJECT_ID,
  SCENE_ID,
  SECOND_SHOT_ID,
  SHOT_ID,
  installProfessionalMock,
} from "./professional-mocks";

async function confirmPreviewedGeneration(
  page: import("@playwright/test").Page,
  state: Awaited<ReturnType<typeof installProfessionalMock>>,
) {
  const executions = () =>
    state.editing.requests.filter(
      (request) => request.method === "POST" && request.path.endsWith("/executions"),
    );
  const before = executions().length;
  const drawer = page.getByTestId("shot-preflight-drawer");
  await expect(drawer).toBeVisible();
  await expect(drawer.getByTestId("preflight-wire-fingerprint")).toHaveText(/^[0-9a-f]{64}$/);
  expect(executions()).toHaveLength(before);
  const confirm = drawer.getByTestId("confirm-generate-button");
  await expect(confirm).toBeEnabled();
  await confirm.click();
  await expect.poll(() => executions().length).toBe(before + 1);
  expect(executions().at(-1)?.body).toMatchObject({
    compiler_wire_fingerprint: "b".repeat(64),
  });
}

for (const viewport of [
  { width: 1440, height: 900 },
  { width: 390, height: 844 },
]) {
  test(`H3 input modes preserve production gates at ${viewport.width}px`, async ({ page }) => {
    const state = await installProfessionalMock(page);
    const errors: string[] = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await page.setViewportSize(viewport);
    await page.goto(`/projects/${PROJECT_ID}?tool=production&focus=structure&sceneId=${SCENE_ID}`);
    const inspector = page.getByTestId("shot-inspector");
    // Without a formal frame the one primary step is the frame itself.
    await expect(inspector.getByTestId("generate-keyframe")).toBeVisible();
    await expect(inspector.getByTestId("generate-video")).toHaveCount(0);
    await inspector.getByTestId("shot-generate-more").getByRole("button").first().click();
    const mode = inspector.getByLabel("视频方式");
    await expect(mode).toBeVisible();
    await mode.click();
    const modePopup = page.locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden)");
    await expect(modePopup.locator("[data-option-value]")).toHaveText([
      "正式画面作为首帧",
      "正式画面 + 尾帧",
      "尾帧生成",
      "仅用文字",
      "参考素材生成",
    ]);
    await mode.press("Escape");
    const selectSavedMode = async (value: string) => {
      await selectValue(mode, value);
      const save = inspector.getByTestId("shot-primary-save");
      await expect(save).toBeEnabled();
      await expect(inspector.getByTestId("inspect-shot-plan")).toBeDisabled();
      expect(
        state.editing.requests.filter(
          (request) => request.method === "POST" && request.path.endsWith("/executions"),
        ),
      ).toHaveLength(0);
      await save.click();
      await expect(save).toHaveCount(0);
      expect(
        state.editing.requests
          .filter((request) => request.method === "PATCH" && request.path.endsWith("/design"))
          .at(-1)?.body,
      ).toMatchObject({ director_state: { generation_settings: { video: { mode_id: value } } } });
    };
    for (const value of ["last_frame", "omni_reference"]) {
      await selectSavedMode(value);
      await expect(inspector.getByTestId("shot-primary-blocked")).toBeVisible();
      await expect(inspector.getByTestId("generate-video")).toBeDisabled();
    }
    // First + last frame still starts from the formal frame.
    await selectSavedMode("first_last_frame");
    await expect(inspector.getByTestId("generate-keyframe")).toBeVisible();
    await expect(inspector.getByTestId("generate-video")).toHaveCount(0);
    await selectSavedMode("text_to_video");
    await expect(inspector.getByTestId("generate-video")).toBeEnabled();
    await inspector.getByTestId("generate-video").click();
    await confirmPreviewedGeneration(page, state);
    const execution = state.editing.requests.find(
      (request) => request.method === "POST" && request.path.endsWith("/executions"),
    );
    expect(execution?.body).toMatchObject({
      stage: "video",
      mode_id: "text_to_video",
      references: [],
    });
    await expect
      .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
      .toBe(true);
    expect(errors).toEqual([]);
  });
}

test("Shot preflight returns focus to its exact opener and respects shot changes", async ({
  page,
}) => {
  const state = await installProfessionalMock(page);
  const sceneUrl = `/projects/${PROJECT_ID}?tool=production&focus=structure&sceneId=${SCENE_ID}`;
  const planUrl = `**/shots/${SHOT_ID}/execution-plan`;
  let releasePlan!: () => void;
  let planReady = new Promise<void>((resolve) => (releasePlan = resolve));
  const holdPlan = () => {
    planReady = new Promise<void>((resolve) => (releasePlan = resolve));
  };
  await page.route(planUrl, async (route) => {
    await planReady;
    await route.fallback();
  });

  await page.goto(sceneUrl);
  const actions = page.getByTestId("shot-production-actions");
  const generate = actions.getByTestId("generate-keyframe");
  const inspect = actions.getByTestId("inspect-shot-plan");
  const drawer = page.getByTestId("shot-preflight-drawer");
  const navigation = page.getByRole("navigation", { name: "项目工具" });
  await expect(navigation).toBeVisible();
  await expect(generate).toBeEnabled();
  await generate.focus();
  await page.keyboard.press("Enter");
  await expect(generate).toBeDisabled();
  await expect(drawer).toBeHidden();
  releasePlan();
  await expect(drawer).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();
  await expect(navigation).toBeVisible();
  await expect(generate).toBeFocused();

  holdPlan();
  await inspect.click();
  await expect(drawer).toBeVisible();
  await drawer.getByRole("button", { name: "取消", exact: true }).click();
  await expect(drawer).toBeHidden();
  await expect(inspect).toBeDisabled();
  releasePlan();
  await expect(inspect).toBeFocused();

  holdPlan();
  const originalOpener = await inspect.elementHandle();
  await inspect.click();
  await expect(drawer).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();
  const secondShot = page.getByTestId(`shot-strip-card-${SECOND_SHOT_ID}`);
  await secondShot.click();
  await expect(actions).toHaveAttribute("data-shot-id", SECOND_SHOT_ID);
  await expect(secondShot).toBeFocused();
  expect(await originalOpener?.evaluate((button) => button.isConnected)).toBe(false);
  const oldPlan = page.waitForResponse((response) =>
    response.url().includes(`/shots/${SHOT_ID}/execution-plan`),
  );
  releasePlan();
  expect((await oldPlan).ok()).toBe(true);
  await expect(secondShot).toBeFocused();
  await expect(drawer).toBeHidden();

  state.formalKeyframeArtifactId = "55555555-5555-4555-8555-555555555555";
  await page.goto(`${sceneUrl}&shotId=${SHOT_ID}`);
  const secondary = actions.getByTestId("secondary-generate-keyframe");
  holdPlan();
  await secondary.click();
  await expect(secondary).toHaveCount(0);
  releasePlan();
  await expect(drawer).toBeVisible();
  await drawer.getByRole("button", { name: "取消", exact: true }).click();
  await expect(drawer).toBeHidden();
  await expect(secondary).toBeFocused();
  await page.keyboard.press("Escape");
  // Escape closes the tool drawer; focus returns to the tool trigger that opened it.
  await expect(page.locator('[data-project-tool="production"]')).toBeFocused();
  expect(state.editing.requests.filter((request) => request.path.endsWith("/executions"))).toEqual(
    [],
  );
});

test("delegates one frozen Shot plan only after explicit confirmation", async ({ page }) => {
  const state = await installProfessionalMock(page);
  await page.goto(`/projects/${PROJECT_ID}?tool=production&focus=structure&sceneId=${SCENE_ID}`);
  const inspector = page.getByTestId("shot-inspector");
  await inspector.getByTestId("shot-generate-more").getByRole("button").first().click();
  await inspector.getByTestId("delegate-keyframe-to-director").click();
  const drawer = page.getByTestId("shot-preflight-drawer");
  await expect(drawer.getByTestId("preflight-wire-fingerprint")).toHaveText("b".repeat(64));
  expect(state.editing.requests.filter((request) => request.path.endsWith("/executions"))).toEqual(
    [],
  );
  await drawer.getByRole("button", { name: "确认委托导演" }).click();

  // Wait for the delegation request before asserting the panel state: under a
  // loaded host the request can outlive the default attribute-retry window.
  await expect
    .poll(() =>
      state.editing.requests.some(
        (request) =>
          request.method === "POST" &&
          request.path ===
            `/api/v1/projects/${PROJECT_ID}/director/runtime/shots/${SHOT_ID}/executions`,
      ),
    )
    .toBe(true);
  // Delegation reveals the local AI director for this shot.
  await expect(
    inspector.getByTestId("shot-inspector-director").getByRole("button").first(),
  ).toHaveAttribute("aria-expanded", "true");
  const delegation = state.editing.requests.find(
    (request) =>
      request.method === "POST" &&
      request.path ===
        `/api/v1/projects/${PROJECT_ID}/director/runtime/shots/${SHOT_ID}/executions`,
  );
  expect(delegation?.body).toEqual({
    decision_id: expect.stringMatching(/^[0-9a-f-]{36}$/),
    authorization_expires_at: expect.any(String),
    max_steps: 6,
    execution: expect.objectContaining({
      stage: "image_keyframe",
      expected_shot_version: 1,
      plan_fingerprint: "a".repeat(64),
      compiler_wire_fingerprint: "b".repeat(64),
      accepted_approximations: [],
    }),
  });
  expect(state.candidates).toHaveLength(0);
  expect(
    state.editing.requests.some(
      (request) =>
        request.method === "POST" &&
        request.path === `/api/v1/projects/${PROJECT_ID}/shots/${SHOT_ID}/executions`,
    ),
  ).toBe(false);
});

test("manual professional production: Scene Workbench design → candidate preview → formal", async ({
  page,
}) => {
  const state = await installProfessionalMock(page);
  await page.setViewportSize({ width: 1440, height: 900 });

  // Scene Workbench is the authoring surface: read scene, edit shot design,
  // generate the selected Shot, preview a candidate locally, then explicitly
  // confirm it on the formal line. One inspector holds the selected Shot.
  await page.goto(`/projects/${PROJECT_ID}?tool=production&focus=structure&sceneId=${SCENE_ID}`);
  await expect(page.getByTestId("scene-workspace")).toBeVisible();
  await expect(page.getByTestId("shot-strip")).toBeVisible();
  const inspector = page.getByTestId("shot-inspector");
  await expect(inspector).toBeVisible();
  await expect(page.getByTestId("context-dock")).toHaveCount(0);
  await expect(inspector.getByRole("tab")).toHaveCount(0);
  await expect(inspector.getByLabel("画面描述")).toBeVisible();
  await expect(inspector.getByLabel("镜头类型")).toBeHidden();
  await inspector.getByTestId("shot-camera-parameters").getByRole("button").first().click();
  await expect(inspector.getByLabel("镜头类型")).toBeVisible();
  await inspector.getByTestId("shot-camera-parameters").getByRole("button").first().click();
  await expect(page.getByTestId("shot-details-sheet")).toHaveCount(0);
  await expect(page.getByTestId("shot-candidate-tray")).toHaveCount(0);
  await expect(page.getByTestId("project-evidence-inspector")).toHaveCount(0);
  await expect(page.locator("[data-testid='cinematic-canvas'] textarea")).toHaveCount(0);
  await expect(inspector.getByLabel("导演状态")).toHaveCount(0);
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
    .toBe(true);

  // Canvas keeps visual weight next to one inspector column.
  const canvasBox = await page.getByTestId("cinematic-canvas").boundingBox();
  const inspectorBox = await inspector.boundingBox();
  expect(canvasBox).not.toBeNull();
  expect(inspectorBox).not.toBeNull();
  expect(canvasBox!.width).toBeGreaterThan(inspectorBox!.width);
  expect(canvasBox!.x + canvasBox!.width).toBeLessThanOrEqual(inspectorBox!.x);
  await expect(inspector.getByRole("button", { name: "生成画面" })).toBeVisible();

  await inspector.getByTestId("shot-design-prompts").getByRole("button").first().click();
  await inspector.getByLabel("视频提示词").fill("slow push-in, locked frame");
  await expect(inspector.getByTestId("shot-design-dirty")).toBeVisible();
  await inspector.getByTestId("shot-primary-save").click();
  await expect(inspector.getByTestId("shot-design-message")).toHaveText("已保存。");
  const designRequest = state.editing.requests.find(
    (request) => request.path.endsWith("/design") && request.method === "PATCH",
  );
  expect(designRequest?.body).toMatchObject({ expected_version: 1 });
  expect(state.shotVersion).toBe(2);
  await inspector.getByTestId("shot-inspector-details").getByRole("button").first().click();
  await expect(page.getByTestId("shot-details-sheet")).toContainText("v2");
  await inspector.getByTestId("shot-inspector-details").getByRole("button").first().click();

  await expect(inspector.getByTestId("shot-production-actions")).toBeVisible();
  await expect(inspector).not.toContainText("NodeRun");
  await inspector.getByRole("button", { name: "生成画面" }).click();
  await confirmPreviewedGeneration(page, state);
  await expect(page.getByTestId("shot-production-status")).toContainText("已排队");
  await expect.poll(() => state.candidates.length).toBe(1);
  await expect(page.getByTestId("shot-candidate-tray")).toHaveAttribute("data-expanded", "true");

  const executionPlanRequest = state.editing.requests.find(
    (request) => request.path.endsWith("/execution-plan") && request.method === "POST",
  );
  expect(executionPlanRequest?.body).toMatchObject({ expected_shot_version: 2 });
  const executionRequest = state.editing.requests.find(
    (request) => request.path.endsWith("/executions") && request.method === "POST",
  );
  expect(executionRequest?.body).toMatchObject({ expected_shot_version: 2 });

  const writesBeforePreview = state.editing.requests.filter(
    (request) => request.method === "POST",
  ).length;
  await page.getByTestId("shot-candidate-select-candidate-keyframe-1").click();
  await expect(page.getByTestId("shot-candidate-preview-candidate-keyframe-1")).toBeVisible();
  expect(state.editing.requests.filter((request) => request.method === "POST").length).toBe(
    writesBeforePreview,
  );

  await page.getByTestId("shot-candidate-confirm-candidate-keyframe-1").click();
  await expect(page.getByTestId("shot-candidate-success")).toContainText("已设为正式画面");
  await expect.poll(() => state.formalKeyframeArtifactId).toBe("candidate-keyframe-1");
  // The real backend keeps the successful Artifact in the candidate
  // projection after formal selection. The Scene refetch clears only the
  // local preview, so Canvas must return to the newly formal keyframe.
  await expect.poll(() => state.candidates.length).toBe(1);
  await expect(page.getByTestId("shot-keyframe")).toBeVisible();
  await expect(page.getByTestId("shot-formal-output")).toBeVisible();
  await expect(page.getByTestId("shot-candidate")).toHaveCount(0);
  expect(state.shotVersion).toBe(3);
  await inspector.getByTestId("shot-inspector-details").getByRole("button").first().click();
  await expect(page.getByTestId("shot-details-sheet")).toContainText("v3");
  await expect(page.getByTestId("shot-production-trace")).toBeVisible();
  await inspector.getByTestId("shot-inspector-details").getByRole("button").first().click();

  // The same Artifact can still be selected for a temporary comparison while
  // formal remains authoritative after the preview is cleared.
  const writesBeforeTemporaryPreview = state.editing.requests.filter(
    (request) => request.method === "POST",
  ).length;
  await page.getByTestId("shot-candidate-select-candidate-keyframe-1").click();
  await expect(page.getByTestId("shot-candidate-preview-candidate-keyframe-1")).toBeVisible();
  await expect(page.getByTestId("shot-formal-output")).toHaveCount(0);
  expect(state.editing.requests.filter((request) => request.method === "POST").length).toBe(
    writesBeforeTemporaryPreview,
  );

  const formalRequest = state.editing.requests.find(
    (request) => request.path.endsWith("/formal-keyframe") && request.method === "POST",
  );
  expect(formalRequest).toEqual({
    method: "POST",
    path: `/api/v1/projects/${PROJECT_ID}/shots/${SHOT_ID}/formal-keyframe`,
    body: { artifact_id: "candidate-keyframe-1", expected_shot_version: 2 },
  });

  // Clearing the local preview restores the formal keyframe without a write.
  await page.reload();
  await expect(page.getByTestId("scene-workspace")).toBeVisible();
  await expect(page.getByTestId("shot-formal-output")).toBeVisible();
  await expect(page.getByTestId("shot-keyframe")).toBeVisible();

  // Video has the same explicit candidate → review → formal gate. It may use
  // only the already confirmed keyframe and must persist the exact candidate.
  await expect(page.getByTestId("generate-video")).toBeEnabled();
  await page.getByRole("button", { name: "生成视频", exact: true }).click();
  await confirmPreviewedGeneration(page, state);
  await expect.poll(() => state.candidates[0]?.artifact_id).toBe("candidate-video-1");
  await expect(page.getByTestId("shot-candidate-tray")).toHaveAttribute("data-expanded", "true");
  await page.getByTestId("shot-candidate-select-candidate-video-1").click();
  await expect(page.getByTestId("shot-candidate-preview-candidate-video-1")).toBeVisible();
  await page.getByTestId("shot-candidate-confirm-candidate-video-1").click();
  await expect(page.getByTestId("shot-candidate-success")).toContainText("已设为正式视频");
  await expect.poll(() => state.formalVideoArtifactId).toBe("candidate-video-1");
  expect(state.shotVersion).toBe(4);
  const formalVideoRequest = state.editing.requests.find(
    (request) => request.path.endsWith("/formal-video") && request.method === "POST",
  );
  expect(formalVideoRequest).toEqual({
    method: "POST",
    path: `/api/v1/projects/${PROJECT_ID}/shots/${SHOT_ID}/formal-video`,
    body: { artifact_id: "candidate-video-1", expected_shot_version: 3 },
  });

  // Production monitor: cross-scene stats + scene row.
  await page.goto(`/projects/${PROJECT_ID}?tool=production`);
  await expect(page.getByTestId("production-monitor")).toBeVisible();
  await expect(page.getByTestId("stat-scenes")).toHaveText("1");
  await expect(page.getByTestId("monitor-scene-table")).toBeVisible();

  // Candidate comparison stays with the shot being authored.
  await expect(page.getByRole("tab", { name: "版本尝试", exact: true })).toHaveCount(0);
  await expect(page.getByTestId("production-monitor")).toBeVisible();
  expect(state.shotVersion).toBeGreaterThanOrEqual(1);
});

test("Scene Workbench and other Project views stay focused at 910px", async ({ page }) => {
  await installProfessionalMock(page);
  await page.setViewportSize({ width: 910, height: 838 });

  await page.goto(`/projects/${PROJECT_ID}?tool=production&focus=structure&sceneId=${SCENE_ID}`);
  await expect(page.getByTestId("scene-workspace")).toBeVisible();
  // Focus is carried by the active project tool plus the expanded workbench
  // layout; the retired project-workspace-shell / data-workspace-view pair is gone.
  await expect(page.locator('[data-project-tool="production"]')).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await expect(page.getByTestId("project-workspace")).toHaveAttribute("data-layout", "expanded");
  await expect(page.getByTestId("scene-stage")).toBeVisible();
  await expect(page.getByTestId("cinematic-canvas")).toBeVisible();
  await expect(page.getByTestId("shot-strip")).toBeVisible();
  const inspector = page.getByTestId("shot-inspector");
  await expect(inspector).toBeVisible();
  // Below the inspector breakpoint the inspector stacks under the canvas.
  const sceneLayout = await page.locator(".df-scene-layout").evaluate((element) => {
    const style = getComputedStyle(element);
    return {
      columns: style.gridTemplateColumns.trim().split(/\s+/).length,
      documentFits: document.documentElement.scrollWidth <= window.innerWidth,
    };
  });
  expect(sceneLayout.columns).toBe(1);
  expect(sceneLayout.documentFits).toBe(true);
  await inspector.getByTestId("shot-design-prompts").getByRole("button").first().click();
  await expect(inspector.getByLabel("图片提示词")).toBeVisible();
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
    .toBe(true);

  await page.goto(`/projects/${PROJECT_ID}?tool=production`);
  await expect(page.getByTestId("project-evidence-inspector")).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "制作进度" })).toBeVisible();
  await expect(page.getByTestId("production-monitor")).toBeVisible();
  await expect(page.getByTestId("shot-inspector")).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(910);

  // Keep the Asset page's own data requests isolated while asserting that the
  // shared project shell stays focused on the active workspace at narrow width.
  await page.route(`**/api/v1/projects/${PROJECT_ID}/assets**`, async (route) => {
    await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
  });
  await page.route(`**/api/v1/projects/${PROJECT_ID}/asset-tags`, async (route) => {
    await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
  });
  await page.goto(`/projects/${PROJECT_ID}?tool=assets`);
  await expect(page.getByTestId("asset-cards-panel")).toBeVisible();
  // The project tool nav marks the active tool with aria-pressed, not aria-current.
  await expect(page.locator('[data-project-tool="assets"]')).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
    .toBe(true);
});

test("Scene draft survives collapsing its section and guards route departure", async ({ page }) => {
  const state = await installProfessionalMock(page);
  await page.goto(`/projects/${PROJECT_ID}?tool=production&focus=structure&sceneId=${SCENE_ID}`);
  await expect(page.getByTestId("scene-workspace")).toBeVisible();

  const prompts = page.getByTestId("shot-design-prompts");
  await prompts.getByRole("button").first().click();
  await page.getByLabel("图片提示词").fill("unsaved guarded keyframe");
  await expect(page.getByTestId("shot-design-dirty")).toBeVisible();
  await prompts.getByRole("button").first().click();
  await prompts.getByRole("button").first().click();
  await expect(page.getByLabel("图片提示词")).toHaveValue("unsaved guarded keyframe");
  await page.getByTestId(`shot-strip-card-${SECOND_SHOT_ID}`).click();
  await expect(page.getByTestId("unsaved-changes-guard")).toBeVisible();
  await expect(page.getByTestId("cinematic-canvas")).toHaveAttribute("data-shot-id", SHOT_ID);
  await page.getByRole("button", { name: "返回保存" }).click();
  await expect(page.getByLabel("图片提示词")).toHaveValue("unsaved guarded keyframe");

  await page.getByTestId("scene-edit-entry").click();
  await expect(page.getByTestId("unsaved-changes-guard")).toBeVisible();
  await expect(page).toHaveURL(
    `/projects/${PROJECT_ID}?tool=production&focus=structure&sceneId=${SCENE_ID}`,
  );

  await page.getByRole("button", { name: "返回保存" }).click();
  await expect(page.getByTestId("unsaved-changes-guard")).toHaveCount(0);
  await expect(page.getByLabel("图片提示词")).toHaveValue("unsaved guarded keyframe");
  await page.getByTestId("scene-edit-entry").click();
  await page.getByRole("button", { name: "放弃并离开" }).click();
  await expect(page).toHaveURL(`/projects/${PROJECT_ID}?tool=editing&sceneId=${SCENE_ID}`);
  expect(
    state.editing.requests.filter(
      (request) => request.method === "PATCH" && request.path.endsWith("/design"),
    ),
  ).toHaveLength(0);
});

test("Scene departure resolves with a stalled dialog animation and discards only its Shot draft", async ({
  page,
}) => {
  const state = await installProfessionalMock(page);
  const sceneUrl = `/projects/${PROJECT_ID}?tool=production&focus=structure&sceneId=${SCENE_ID}`;
  const draft = "keep editing this prompt";
  const currentKey = `df:shot-draft:${PROJECT_ID}:${SHOT_ID}`;
  const otherKey = `df:shot-draft:${PROJECT_ID}:${SECOND_SHOT_ID}`;
  const storedDraft = (key: string) => page.evaluate((item) => sessionStorage.getItem(item), key);

  await page.goto(sceneUrl);
  await page.getByTestId("shot-design-prompts").getByRole("button").first().click();
  await page.getByLabel("图片提示词").fill(draft);
  await expect(page.getByTestId("shot-design-dirty")).toBeVisible();
  const currentDraft = await storedDraft(currentKey);
  expect(currentDraft).toContain(draft);
  const otherDraft = JSON.stringify({
    ...JSON.parse(currentDraft ?? "{}"),
    shotId: SECOND_SHOT_ID,
  });
  await page.evaluate(([key, value]) => sessionStorage.setItem(key, value), [otherKey, otherDraft]);

  // The user's decision must resolve even when the modal never emits an animation end.
  await page.addStyleTag({
    content: `.ant-modal[class*="-leave"]:has([data-testid="unsaved-changes-guard"]) {
      animation-play-state: paused !important;
    }`,
  });
  const leave = page.getByTestId("scene-edit-entry");
  const guard = page.getByTestId("unsaved-changes-guard");

  await leave.focus();
  await leave.press("Enter");
  await expect(guard.getByRole("heading", { name: "离开场景前先处理当前草稿" })).toBeVisible();
  await guard.getByRole("button", { name: "返回保存" }).click();
  await expect(guard).toHaveCount(0);
  await expect(page).toHaveURL(sceneUrl);
  await expect(leave).toBeFocused();
  await expect(page.getByLabel("图片提示词")).toHaveValue(draft);
  expect(await storedDraft(currentKey)).toBe(currentDraft);

  await leave.click();
  await guard.getByRole("button", { name: "放弃并离开" }).click();
  await expect(page).toHaveURL(`/projects/${PROJECT_ID}?tool=editing&sceneId=${SCENE_ID}`);
  expect(await storedDraft(currentKey)).toBeNull();
  expect(await storedDraft(otherKey)).toBe(otherDraft);
  expect(
    state.editing.requests.filter(
      (request) =>
        request.method === "PATCH" && /\/shots\/[^/]+\/(canvas|design)$/.test(request.path),
    ),
  ).toHaveLength(0);
});

test("production monitor never surfaces legacy budget UI", async ({ page }) => {
  await installProfessionalMock(page);
  await page.goto(`/projects/${PROJECT_ID}?tool=production`);
  await expect(page.getByRole("tab", { name: "版本尝试", exact: true })).toHaveCount(0);
  await expect(page.getByTestId("production-monitor")).toBeVisible();
  await expect(page.getByTestId("production-monitor").getByText(/预算|计费|费用/)).toHaveCount(0);
});
