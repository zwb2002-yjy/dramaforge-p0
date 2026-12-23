import { expect, test, type Page } from "@playwright/test";
import type {
  EditSessionSummaryRead,
  FinalFilmJobRead,
  FinalFilmRead,
} from "../../src/features/editing/api";
import {
  EDIT_SESSION_ID,
  PROJECT_ID,
  SCENE_ID,
  SHOT_ID,
  installProfessionalMock,
} from "./professional-mocks";

const projectPath = "/projects/" + PROJECT_ID + "?sceneId=" + SCENE_ID + "&shotId=" + SHOT_ID;

function surfaces(page: Page) {
  const tools = page.getByRole("navigation", { name: "项目工具" });
  const preview = page.getByRole("region", { name: "作品放映台" });
  const rail = page.getByRole("complementary", { name: "项目导演对话" });
  const draft = rail.getByRole("textbox", { name: "给导演的想法" });
  return { tools, preview, rail, draft };
}

function observeProjectWrites(page: Page) {
  const writes: string[] = [];
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (
      path.startsWith("/api/v1/projects/" + PROJECT_ID + "/") &&
      !["GET", "HEAD", "OPTIONS"].includes(request.method()) &&
      !path.endsWith("/workspace-state") &&
      !path.endsWith("/references/resolve")
    )
      writes.push(path);
  });
  return writes;
}

test("three desktop columns keep the exact same Director input beside the active tool", async ({
  page,
}) => {
  await installProfessionalMock(page);
  const writes = observeProjectWrites(page);
  await page.goto(projectPath);
  const { tools, preview, rail, draft } = surfaces(page);
  await draft.fill("这段草稿未发送");
  await draft.evaluate((element) => element.setAttribute("data-same-input", "true"));

  for (const width of [1440, 1280, 1024]) {
    await page.setViewportSize({ width, height: 900 });
    await expect(preview).toBeVisible();
    const left = (await tools.boundingBox())!;
    const center = (await preview.boundingBox())!;
    const right = (await rail.boundingBox())!;
    expect(left.x + left.width).toBeLessThan(center.x);
    expect(center.x + center.width).toBeLessThan(right.x);
    const script = tools.getByRole("button", { name: "剧本精修", exact: true });
    const assets = tools.getByRole("button", { name: "素材", exact: true });
    expect((await script.boundingBox())!.y).toBeLessThan((await assets.boundingBox())!.y);

    await script.press("Enter");
    const tool = page.getByRole("dialog", { name: "剧本精修", exact: true });
    await expect(tool).toHaveAttribute("aria-modal", "false");
    await expect(preview).toHaveCount(0);
    const panel = (await tool.boundingBox())!;
    expect(panel.x).toBeCloseTo(center.x, 0);
    expect(panel.x + panel.width).toBeLessThan(right.x);
    await expect(page.locator("#project-director-message")).toHaveCount(1);
    await expect(draft).toHaveAttribute("data-same-input", "true");
    await draft.click(); // Hit testing must pass while the center tool is open.
    await expect(draft).toHaveValue("这段草稿未发送");
    await assets.press("Enter");
    await expect(page.getByRole("dialog", { name: "素材", exact: true })).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(assets).toBeFocused();
    await expect(preview).toBeVisible();
    expect(new URL(page.url()).searchParams.get("shotId")).toBe(SHOT_ID);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(
      width,
    );
  }
  expect(writes).toEqual([]);
});

test("narrow tools stack without covering the composer and Escape restores the preview opener", async ({
  page,
}) => {
  await installProfessionalMock(page);
  const writes = observeProjectWrites(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(projectPath);
  const { preview, rail, draft } = surfaces(page);
  const scene = preview.getByRole("button", { name: "场景编排", exact: true });
  await draft.fill("手机上留下的草稿");
  await scene.press("Enter");
  const tool = page.getByRole("dialog", { name: "制作进度", exact: true });
  await expect(
    tool.getByRole("heading", { name: "雨夜街口", exact: true, level: 1 }),
  ).toBeVisible();
  await expect(page.getByRole("heading", { level: 1 })).toHaveCount(1);
  expect((await tool.boundingBox())!.y + (await tool.boundingBox())!.height).toBeLessThan(
    (await rail.boundingBox())!.y,
  );
  await draft.click();
  await page.keyboard.press("Escape");
  await expect(scene).toBeFocused();

  await scene.press("Enter");
  await expect(tool).toBeVisible();
  await page.reload();
  await expect(tool).toBeVisible();
  await expect(draft).toHaveValue("手机上留下的草稿");
  await draft.click();
  await page.keyboard.press("Escape");
  await expect(
    surfaces(page).tools.getByRole("button", { name: "制作进度", exact: true }),
  ).toBeFocused();
  expect(new URL(page.url()).searchParams.get("shotId")).toBe(SHOT_ID);
  for (const { width, height } of [
    { width: 390, height: 844 },
    { width: 720, height: 450 },
  ]) {
    await page.setViewportSize({ width, height });
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(
      width,
    );
  }
  expect(writes).toEqual([]);
});

function exportedFilm(version: number): FinalFilmJobRead {
  const result: FinalFilmRead = {
    project_id: PROJECT_ID,
    edit_session_id: EDIT_SESSION_ID,
    timeline_version: version,
    export_id: "export-" + version,
    artifact_id: "film-layout-" + version,
    node_run_id: "run-" + version,
    provider_operation_id: "op-" + version,
    format: "dramaforge-final-film-v1",
    status: "completed",
    duration_seconds: "5",
    shot_count: 1,
    timeline_clip_count: 1,
    composite_artifact_ids: [],
    source_commit: "layout-fixture",
    mime_type: "video/mp4",
    byte_size: 1000,
    storage_state: "available",
    content_hash: String(version).repeat(64),
    formal_references: [],
    subtitle_byte_size: 0,
    subtitle_cue_count: 0,
  };
  return {
    project_id: PROJECT_ID,
    edit_session_id: EDIT_SESSION_ID,
    timeline_version: version,
    node_run_id: result.node_run_id,
    attempt_no: 1,
    status: "completed",
    result,
  };
}

test("the selected historical film and unsent draft survive refresh, tools and a same-account sign-in", async ({
  page,
}) => {
  const state = await installProfessionalMock(page);
  state.editing.created = true;
  state.editing.session.version = 2;
  const owner = {
    id: "layout-owner",
    email: "layout-owner@example.test",
    display_name: "测试创作者",
  };
  let loggedIn = true;
  await page.route("**/api/v1/auth/me", (route) =>
    route.fulfill(
      loggedIn ? { json: owner } : { status: 401, json: { detail: "authentication required" } },
    ),
  );
  await page.route("**/api/v1/auth/bootstrap-status", (route) =>
    route.fulfill({ json: { owner_initialized: true, registration_available: false } }),
  );
  await page.route("**/api/v1/auth/logout", (route) => {
    expect(route.request().method()).toBe("POST");
    loggedIn = false;
    return route.fulfill({ json: {} });
  });
  await page.route("**/api/v1/auth/login", (route) => {
    expect(route.request().postDataJSON().email).toBe(owner.email);
    loggedIn = true;
    return route.fulfill({ json: owner });
  });

  const records = [exportedFilm(2), exportedFilm(1)];
  await page.route(`**/api/v1/projects/${PROJECT_ID}/edit-sessions`, (route) => {
    expect(route.request().method()).toBe("GET");
    const { id, project_id, name, status, version, timeline, created_at, updated_at } =
      state.editing.session;
    const session: EditSessionSummaryRead = {
      id,
      project_id,
      name,
      status,
      version,
      clip_count: timeline.clips.length,
      created_at,
      updated_at,
    };
    return route.fulfill({ json: [session] });
  });
  await page.route(
    `**/api/v1/projects/${PROJECT_ID}/edit-sessions/${EDIT_SESSION_ID}/final-films`,
    (route) => {
      expect(route.request().method()).toBe("GET");
      return route.fulfill({ json: records });
    },
  );
  await page.route("**/artifacts/film-layout-*/content", (route) => route.fulfill({ status: 204 }));

  const writes = observeProjectWrites(page);
  await page.goto(projectPath);
  const { tools, preview, draft } = surfaces(page);
  await draft.fill("这次继续看第一版");
  await preview.getByRole("button", { name: "成片", exact: true }).click();
  const player = preview.getByTestId("final-film-player");
  await expect(player).toHaveAttribute("src", /film-layout-2/);
  await preview.getByRole("button", { name: "查看成片 · v1 · 记录 2", exact: true }).click();
  await expect(player).toHaveAttribute("src", /film-layout-1/);
  state.editing.session.version = 3;
  records.unshift(exportedFilm(3));
  await preview.getByRole("button", { name: "刷新成片历史", exact: true }).click();
  await expect(
    preview.getByRole("button", { name: "查看成片 · v3 · 记录 1", exact: true }),
  ).toBeVisible();
  await expect(player).toHaveAttribute("src", /film-layout-1/);

  const script = tools.getByRole("button", { name: "剧本精修", exact: true });
  await script.press("Enter");
  await expect(preview).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(player).toHaveAttribute("src", /film-layout-1/);
  await page.reload();
  await expect(player).toHaveAttribute("src", /film-layout-1/);
  await expect(draft).toHaveValue("这次继续看第一版");

  await page.getByRole("button", { name: "设置", exact: true }).click();
  await page.getByRole("button", { name: "退出登录", exact: true }).click();
  await page.getByLabel("邮箱", { exact: true }).fill(owner.email);
  await page.getByLabel("密码", { exact: true }).fill("layout-fixture-only");
  await page.getByRole("button", { name: "登录", exact: true }).click();
  await expect(page.getByRole("button", { name: "登录", exact: true })).toHaveCount(0);
  await page.goto(projectPath);
  await expect(player).toHaveAttribute("src", /film-layout-1/);
  await expect(draft).toHaveValue("这次继续看第一版");

  records.pop();
  await preview.getByRole("button", { name: "刷新成片历史", exact: true }).click();
  await expect(preview.getByText("所选成片版本暂不可用，请从成片历史另选一个版本。")).toBeVisible();
  await expect(player).toHaveCount(0);
  expect(writes).toEqual([]);
});
