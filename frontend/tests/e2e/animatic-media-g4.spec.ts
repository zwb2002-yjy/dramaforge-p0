import { selectValue } from "./selectValue";
import { fileURLToPath } from "node:url";
import { expect, test, type Page } from "@playwright/test";
import {
  installProfessionalMock,
  PROJECT_ID,
  SCENE_ID,
  SHOT_ID,
  SECOND_SHOT_ID,
} from "./professional-mocks";

const videoFile = fileURLToPath(
  new URL("../../../fixtures/playback/red-tone.mp4", import.meta.url),
);
const imageFile = fileURLToPath(
  new URL("../../../fixtures/playback/blue-frame.png", import.meta.url),
);
const voiceAudio = "5ce681ba-225d-4ce1-a9ea-e7eccbab12b0";
const composite = "c07e5766-d745-4db4-81e0-67d992470004";
const voiceTrack = {
  status: "available",
  artifact_id: voiceAudio,
  content_hash: "a".repeat(64),
  composite_artifact_id: composite,
  video_artifact_id: "playback-video",
  voice_run_id: "e991b31c-2f43-405e-a8bd-c6b02d285d16",
};

async function installMedia(
  page: Page,
  withCandidates = false,
  voiceAvailable = () => true,
  beforeDialogueTrack = async () => {},
) {
  const state = await installProfessionalMock(page);
  const shots = [SHOT_ID, SECOND_SHOT_ID, "dddddddd-dddd-4ddd-8ddd-dddddddddddd"].map(
    (id, index) => ({
      id,
      project_id: PROJECT_ID,
      scene_id: SCENE_ID,
      shot_number: index + 1,
      sort_order: index,
      version: 1,
      shot_type: "wide",
      camera_move: "static",
      status: "draft",
      visual_description: `镜头 ${index + 1}`,
      // Give the decoded-image assertion an observable interval on loaded CI.
      // The video still exercises the short-source/held-frame cut boundary.
      duration_seconds: index === 0 ? "3" : index === 1 ? "2" : "0.5",
      dialogue: `对白 ${index + 1}`,
      image_prompt: "frame",
      video_prompt: "motion",
      director_state: { voice: { audio_artifact_id: "stale-voice-hint" } },
      formal_keyframe_artifact_id: index < 2 ? `playback-frame-${index}` : null,
      formal_video_artifact_id: index === 0 ? "playback-video" : null,
      formal_composite_artifact_id: index === 0 ? composite : null,
    }),
  );
  const base = `/api/v1/projects/${PROJECT_ID}`;
  const scene = {
    id: SCENE_ID,
    project_id: PROJECT_ID,
    episode_id: "episode-1",
    episode_number: 1,
    scene_number: 1,
    location_name: "真实媒体播放 fixture",
    time_of_day: "day",
    synopsis: "",
    version: 1,
    shot_count: 3,
    formal_keyframe_count: 2,
    formal_video_count: 1,
    risk_count: 0,
    pending_review_count: 0,
    generating_count: 0,
    failed_count: 0,
    unknown_count: 0,
    representative_artifact: null,
  };
  await page.route(
    (url) => url.pathname === `${base}/scenes`,
    (route) => route.fulfill({ json: [scene] }),
  );
  await page.route(
    (url) => url.pathname === `${base}/scenes/${SCENE_ID}/workspace`,
    (route) =>
      route.fulfill({
        json: {
          scene,
          shots,
          dialogue_tracks: { [SHOT_ID]: voiceAvailable() ? voiceTrack : { status: "unavailable" } },
          references: {},
          candidates: withCandidates
            ? {
                [SHOT_ID]: [
                  {
                    artifact_id: "preview-candidate-frame",
                    artifact_type: "image",
                    stage: "image_keyframe",
                    status: "completed",
                    storage_state: "available",
                  },
                  {
                    artifact_id: "preview-candidate-video",
                    artifact_type: "video",
                    stage: "video",
                    status: "completed",
                    storage_state: "available",
                    review_decision: "rejected",
                  },
                ],
              }
            : {},
          trace: {},
          overview: Object.fromEntries(
            shots.map((shot) => [
              shot.id,
              {
                pending_review: false,
                generating: false,
                generation_failed: false,
                outcome_unknown: false,
              },
            ]),
          ),
        },
      }),
  );
  await page.route(
    (url) => url.pathname === `${base}/shots/${SHOT_ID}/dialogue-track`,
    async (route) => {
      await beforeDialogueTrack();
      await route.fulfill({ json: voiceAvailable() ? voiceTrack : { status: "unavailable" } });
    },
  );
  await page.route(
    (url) => url.pathname.startsWith(`${base}/artifacts/`) && url.pathname.endsWith("/content"),
    (route) => {
      if (new URL(route.request().url()).pathname.endsWith("/" + voiceAudio + "/content")) {
        return route.fulfill({
          path: fileURLToPath(new URL("../../../fixtures/playback/tone.wav", import.meta.url)),
          contentType: "audio/wav",
        });
      }
      const isVideo = new URL(route.request().url()).pathname.includes("video");
      return route.fulfill({
        path: isVideo ? videoFile : imageFile,
        contentType: isVideo ? "video/mp4" : "image/png",
      });
    },
  );
  await page.route(
    (url) =>
      url.pathname.startsWith(`${base}/artifacts/`) &&
      /\/video-frames\/(start|end)$/.test(url.pathname),
    (route) => {
      const role = new URL(route.request().url()).pathname.split("/").at(-1);
      return route.fulfill({
        path: fileURLToPath(new URL(`../../../fixtures/playback/red-${role}.png`, import.meta.url)),
        contentType: "image/png",
      });
    },
  );
  return state;
}

test("real video, held last frame, image and missing-media playback obey planned duration without writes", async ({
  page,
}) => {
  const state = await installMedia(page);
  await page.goto(`/projects/${PROJECT_ID}?tool=production&focus=structure`);
  await page.getByRole("button", { name: "播放动态分镜", exact: true }).click();
  const animatic = page.getByTestId("scene-animatic");
  await expect(animatic).toHaveAttribute("data-shot-id", SHOT_ID);
  const video = animatic.getByLabel("动态分镜视频");
  await expect
    .poll(() => video.evaluate((element: HTMLVideoElement) => element.readyState))
    .toBeGreaterThanOrEqual(2);
  await expect
    .poll(() => video.evaluate((element: HTMLVideoElement) => element.videoWidth))
    .toBe(160);
  expect(await video.evaluate((element: HTMLVideoElement) => element.muted)).toBe(true);
  await animatic.getByTestId("animatic-play-toggle").click();
  await expect
    .poll(() => video.evaluate((element: HTMLVideoElement) => element.currentTime))
    .toBeGreaterThan(0.1);
  await animatic.getByRole("button", { name: "使用原视频声音", exact: true }).click();
  expect(await video.evaluate((element: HTMLVideoElement) => element.muted)).toBe(false);
  await expect(animatic.getByTestId("animatic-hold-frame")).toBeVisible();
  await expect(animatic).toHaveAttribute("data-shot-id", SHOT_ID);
  await expect.poll(() => video.evaluate((element: HTMLVideoElement) => element.ended)).toBe(true);
  await expect(animatic).toHaveAttribute("data-shot-id", SECOND_SHOT_ID);
  await animatic.getByTestId("animatic-play-toggle").click();
  await expect(animatic.getByTestId("animatic-play-toggle")).toHaveText("播放");
  await expect(animatic.getByRole("img", { name: /^镜头/ })).toBeVisible();
  await expect
    .poll(() =>
      animatic
        .getByRole("img", { name: /^镜头/ })
        .evaluate((element: HTMLImageElement) => element.naturalWidth),
    )
    .toBe(160);
  await animatic.getByTestId("animatic-play-toggle").click();
  await expect(animatic).toHaveAttribute("data-shot-id", "dddddddd-dddd-4ddd-8ddd-dddddddddddd");
  await expect(animatic.getByRole("status")).toContainText("尚无正式视频或正式画面");
  await expect(animatic.getByTestId("animatic-play-toggle")).toHaveText("播放");
  await expect(animatic.getByRole("progressbar")).toHaveAttribute("value", "5.5");
  await animatic.getByRole("button", { name: "#1", exact: true }).click();
  await animatic.getByTestId("animatic-play-toggle").click();
  const handle = await animatic.getByLabel("动态分镜视频").elementHandle();
  await expect
    .poll(() => handle!.evaluate((element: HTMLVideoElement) => element.currentTime))
    .toBeGreaterThan(0.1);
  await page.keyboard.press("Escape");
  await page
    .getByRole("navigation", { name: "项目工具" })
    .getByRole("button", { name: "字幕与剪辑", exact: true })
    .click();
  await expect(page).toHaveURL(
    (url) =>
      url.pathname === `/projects/${PROJECT_ID}` && url.searchParams.get("tool") === "editing",
  );
  await expect(animatic).toHaveCount(0);
  await expect
    .poll(() => handle!.evaluate((element: HTMLVideoElement) => element.paused))
    .toBe(true);
  expect(
    state.editing.requests.filter(
      (request) =>
        request.method !== "GET" &&
        /\/(executions|formal-keyframe|formal-video|export|prepare)$/.test(request.path),
    ),
  ).toEqual([]);
});

test("decoded dialogue uses the pinned audio only and stops after its source becomes unavailable", async ({
  page,
}) => {
  let allowed = true;
  let allowTrack!: () => void;
  const pendingTrack = new Promise<void>((resolve) => {
    allowTrack = resolve;
  });
  const state = await installMedia(
    page,
    true,
    () => allowed,
    () => pendingTrack,
  );
  const loaded: string[] = [];
  page.on("request", (r) => {
    if (r.url().includes("/artifacts/")) loaded.push(new URL(r.url()).pathname);
  });
  await page.goto(`/projects/${PROJECT_ID}?tool=production&focus=structure`);
  await page.getByRole("button", { name: "播放动态分镜", exact: true }).click();
  const panel = page.getByTestId("scene-animatic");
  await selectValue(panel.getByLabel("音频来源"), "dialogue_audio");
  const dialogue = panel.getByLabel("动态分镜对白音频");
  const media = await dialogue.elementHandle();
  const video = panel.getByLabel("动态分镜视频");
  await expect
    .poll(() => video.evaluate((el: HTMLVideoElement) => el.readyState))
    .toBeGreaterThanOrEqual(2);
  const trackRequest = page.waitForRequest((request) =>
    new URL(request.url()).pathname.endsWith(`/shots/${SHOT_ID}/dialogue-track`),
  );
  try {
    await panel.getByTestId("animatic-play-toggle").click();
    await trackRequest;
    expect(await video.evaluate((el: HTMLVideoElement) => el.paused && el.muted)).toBe(true);
  } finally {
    allowTrack();
  }
  await expect
    .poll(() => media!.evaluate((el: HTMLAudioElement) => el.currentTime))
    .toBeGreaterThan(0.05);
  await panel
    .getByRole("navigation", { name: "动态分镜镜头序列" })
    .getByRole("button", { name: "#1", exact: true })
    .click();
  await expect(panel).toHaveAttribute("data-shot-id", SHOT_ID);
  await expect(panel.getByTestId("animatic-play-toggle")).toHaveText("播放");
  const revokedMedia = await dialogue.elementHandle();
  allowed = false;
  await panel.getByTestId("animatic-play-toggle").click();
  await expect(panel.getByRole("alert")).toContainText("当前对白音轨无法核对");
  await expect(dialogue).toHaveCount(0);
  expect(
    await revokedMedia!.evaluate((el: HTMLAudioElement) => el.paused && !el.hasAttribute("src")),
  ).toBe(true);
  expect(loaded.some((url) => url.includes(voiceAudio))).toBe(true);
  expect(loaded.some((url) => url.includes(composite) || url.includes("stale-voice-hint"))).toBe(
    false,
  );
  expect(
    state.editing.requests.filter(
      (r) => r.method !== "GET" && /executions|formal-keyframe|formal-video|export/.test(r.path),
    ),
  ).toEqual([]);
});

test("continuity comparison reads the preceding video's sampled last frame and labels static/missing evidence", async ({
  page,
}) => {
  const state = await installMedia(page);
  await page.goto(
    `/projects/${PROJECT_ID}?tool=production&focus=structure&sceneId=${SCENE_ID}&shotId=${SECOND_SHOT_ID}`,
  );
  await page.getByRole("button", { name: "相邻镜头对照", exact: true }).click();
  const comparison = page.getByTestId("shot-continuity-grid");
  const previous = comparison.getByRole("img", { name: "前镜末帧视频采样帧" });
  await expect(previous).toHaveAttribute("src", new RegExp("/playback-video/video-frames/end"));
  await expect
    .poll(() => previous.evaluate((element: HTMLImageElement) => element.naturalWidth))
    .toBeGreaterThan(0);
  await expect(comparison.getByText("仅有静帧，尚无视频首/末帧证据")).toBeVisible();
  await expect(comparison.getByText("此镜头缺少可对照素材")).toBeVisible();
  const current = comparison.getByRole("img", { name: "当前镜头首帧 · 正式静帧" });
  await expect
    .poll(() => current.evaluate((element: HTMLImageElement) => element.naturalWidth))
    .toBe(160);
  await page.getByRole("button", { name: "相邻镜头对照", exact: true }).click();
  await expect(comparison).toHaveCount(0);
  expect(
    state.editing.requests.filter(
      (request) =>
        request.method !== "GET" &&
        /\/(executions|formal-keyframe|formal-video|export)$/.test(request.path),
    ),
  ).toEqual([]);
});

test("native candidate selection pauses Formal playback and never changes the adoption facts", async ({
  page,
}) => {
  const state = await installMedia(page, true);
  await page.goto(`/projects/${PROJECT_ID}?tool=production&focus=structure`);
  await page.getByRole("button", { name: "播放动态分镜", exact: true }).click();
  const animatic = page.getByTestId("scene-animatic");
  const oldVideo = await animatic.getByLabel("动态分镜视频").elementHandle();
  await animatic.getByTestId("animatic-play-toggle").click();
  await expect
    .poll(() => oldVideo!.evaluate((v: HTMLVideoElement) => v.currentTime))
    .toBeGreaterThan(0.1);
  await selectValue(
    animatic.getByLabel("镜头 1 预览素材"),
    "candidate/image_keyframe:preview-candidate-frame",
  );
  await expect.poll(() => oldVideo!.evaluate((v: HTMLVideoElement) => v.paused)).toBe(true);
  await expect(animatic).toHaveAttribute("data-media-source", "candidate");
  await expect(animatic.getByRole("progressbar")).toHaveAttribute("value", "0");
  await expect(animatic.getByRole("status")).toContainText("仅本地预览");
  await expect
    .poll(() =>
      animatic
        .getByRole("img", { name: /^镜头/ })
        .evaluate((img: HTMLImageElement) => img.naturalWidth),
    )
    .toBe(160);
  await selectValue(
    animatic.getByLabel("镜头 1 预览素材"),
    "candidate/video:preview-candidate-video",
  );
  const candidate = animatic.getByLabel("动态分镜视频");
  await expect(candidate).toHaveAttribute("src", /preview-candidate-video\/content/);
  await animatic.getByTestId("animatic-play-toggle").click();
  await expect
    .poll(() => candidate.evaluate((v: HTMLVideoElement) => v.currentTime))
    .toBeGreaterThan(0.1);
  expect(await candidate.evaluate((v: HTMLVideoElement) => v.muted)).toBe(true);
  await selectValue(animatic.getByLabel("镜头 1 预览素材"), "formal");
  await expect(animatic.getByLabel("动态分镜视频")).toHaveAttribute(
    "src",
    /playback-video\/content/,
  );
  const sceneHeader = page.getByTestId("scene-card").locator(":scope > header");
  await expect(sceneHeader).toContainText("画面 2/3");
  await expect(sceneHeader).toContainText("视频 1/3");
  expect(
    state.editing.requests.filter(
      (r) =>
        r.method !== "GET" &&
        /\/(executions|formal-keyframe|formal-video|review-decisions|prepare|render)$/.test(r.path),
    ),
  ).toEqual([]);
});
