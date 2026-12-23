import { writeFile } from "node:fs/promises";
import { expect, test } from "@playwright/test";

import type { components } from "../../src/shared/api/generated";
import {
  businessSnapshot,
  findProject,
  openEpisode,
  read,
  sha256,
  verifyDelivery,
} from "./complete-film-helpers";

type Schema = components["schemas"];
type FixtureEvents = { speech: Record<string, unknown>[]; text: { phase: string }[] };

const upstream = "http://institution-upstream-quality:9000";
const title = "机构旁白技术样片 · 古城灯会";
const model = "institution-narration-fixture";
const paragraphs = [
  {
    key: "stone-bridge",
    name: "古城灯会试验通知",
    marker: "资料依据",
    text: "请从石桥边进入灯会。",
  },
  { key: "water-light", name: "古城灯会创作说明", marker: "创作标记", text: "灯影像在水里写信。" },
] as const;
const subtitles = [
  "1\n00:00:00,000 --> 00:00:02,000\n请从石桥边进入灯会。",
  "2\n00:00:02,000 --> 00:00:04,000\n灯影像在水里写信。",
].join("\n\n");

test("古城灯会 · 合成资料、独立中文旁白和可播放交付", async ({ page }, testInfo) => {
  test.setTimeout(150_000);
  const request = page.request;
  const { project, headers } = await findProject(request, title);
  expect(project.work_type).toBe("animation_promo");
  const root = `/api/v1/projects/${project.id}`;
  const cloudAccess = () =>
    read<Schema["ProjectCloudAccess"]>(request, `${root}/library/cloud-access`, headers);
  expect((await cloudAccess()).allow_external_cloud).toBe(false);
  const goals = `${root}/director/master-runs`;
  const assets = (kind: string) =>
    read<Schema["AssetRead"][]>(request, `${root}/assets?kind=${kind}`, headers);
  const events = () => read<FixtureEvents>(request, `${upstream}/n13-narration/events`);
  const snapshot = () => businessSnapshot(request, root, headers);
  const before = await snapshot();
  expect(await events()).toEqual({ speech: [], text: [] });
  expect(before.story.document).toBeNull();
  expect(before.story.episodes).toEqual([]);
  expect(before.production).toEqual([]);
  expect(before.editing).toEqual([]);
  expect(await assets("character")).toEqual([]);
  expect((await assets("image")).map((asset) => asset.name).sort()).toEqual(
    paragraphs.map((item) => item.name).sort(),
  );

  await page.addInitScript(
    (workspace) => sessionStorage.setItem("dramaforge.selected-workspace-id", workspace),
    project.workspace_id,
  );
  await page.goto(`/projects/${project.id}`);
  await expect(page.getByTestId("project-workspace")).toHaveAttribute("data-layout", "initial");
  const panel = page.getByRole("complementary", { name: "项目导演对话" });
  const conversation = panel.getByRole("region", { name: "本次制作方案与进度" });
  const confirm = conversation.getByRole("button", { name: "确认方案并持续制作", exact: true });
  await panel
    .getByRole("textbox", { name: "给导演的想法" })
    .fill(
      "请按古城灯会合成旁白技术案例制作中文旁白和字幕。只用两张已获准的合成图，保留出处和创作标记，没有出镜角色。",
    );
  await panel.getByRole("button", { name: "制定完整制作方案", exact: true }).click();
  await expect(confirm).toBeVisible({ timeout: 60_000 });
  const card = conversation.getByRole("region", { name: "完整制作方案" });
  await expect(card.getByText("含 2 段中文旁白，不绑定角色。")).toBeVisible();
  await expect(card.getByText(/本次预计新增 2 次供应商操作，目标累计上限 2 次/)).toBeVisible();
  const [pending] = (await read<Schema["RunPage"]>(request, goals, headers)).items;
  expect(pending).toMatchObject({ current_plan_id: null, project_id: project.id });
  const runPath = `${goals}/${pending.id}`;
  const [plan] = await read<Schema["PlanRead"][]>(request, `${runPath}/plans`, headers);
  expect(plan.decision_status).toBe("pending");
  const [episode] = plan.complete_film!.episodes;
  expect(episode.outputs).toEqual(["mp4", "srt"]);
  expect(episode.clips.map((clip) => clip.subtitle)).toEqual(paragraphs.map(({ text }) => text));
  expect(episode.source_facts.map((fact) => fact.display_name).sort()).toEqual(
    paragraphs.map((item) => item.name).sort(),
  );
  expect(new Set(episode.source_facts.map((fact) => fact.artifact_id)).size).toBe(2);
  paragraphs.forEach((item, index) => {
    expect(episode.story_markdown).toContain(`${item.marker}：${item.name}（合成资料）`);
    expect(episode.clips[index].audio_source).toEqual({
      kind: "generated_media",
      generation_key: item.key,
    });
    expect(episode.generations?.[index]).not.toHaveProperty("draft_shot");
    expect(episode.generation_facts[item.key]).toMatchObject({
      model_id: model,
      effective_prompt: item.text,
      narration_scope: {
        episode_number: 1,
        segment_key: item.key,
        clip_ordinal: index + 1,
        clip_duration_seconds: 2,
        language: "zh-CN",
        duration_policy: "fit_fixed_clip",
        text_hash: sha256(Buffer.from(item.text)),
      },
      egress: { purpose: "voice_generation", actual_processing_location: "local", blockers: [] },
    });
  });
  await openEpisode(card, 1, episode.title);
  await card.getByRole("button", { name: "本集故事与片段安排", exact: true }).click();
  for (const item of paragraphs) {
    await expect(
      card
        .getByRole("listitem")
        .filter({ hasText: item.text })
        .getByText(item.name, { exact: true }),
    ).toBeVisible();
  }
  await expect(card.getByRole("link", { name: "下载本集 MP4" })).toHaveCount(0);
  expect(await snapshot()).toEqual(before);
  const previewEvents = await events();
  expect(previewEvents.speech).toEqual([]);
  expect(previewEvents.text.map(({ phase }) => phase)).toEqual([
    "materials",
    "voice_binding",
    "propose",
  ]);

  const apply = `${root}/director/proposals/${plan.proposal_id}/apply`;
  let applyPosts = 0;
  page.on("request", (sent) => {
    if (sent.method() === "POST" && new URL(sent.url()).pathname === apply) applyPosts += 1;
  });
  await confirm.click();
  const authorization = page.getByRole("dialog", { name: "核对制作授权" });
  await expect(authorization).toBeVisible();
  await expect(
    authorization.getByText("本次预计新增 2 次供应商操作，目标累计上限 2 次。", { exact: true }),
  ).toBeVisible();
  expect(await snapshot()).toEqual(before);
  expect((await events()).speech).toEqual([]);
  expect(applyPosts).toBe(0);

  const posted = page.waitForResponse(
    (response) =>
      response.request().method() === "POST" && new URL(response.url()).pathname === apply,
  );
  await authorization.getByRole("button", { name: "确认方案并持续制作", exact: true }).click();
  const accepted = await posted;
  expect(applyPosts).toBe(1);
  expect(accepted.status()).toBe(200);
  const body = accepted.request().postDataJSON();
  const acceptedReceipt = await accepted.json();
  expect(body).toMatchObject({ decisions: [{ item_id: plan.decision_ref, decision: "accepted" }] });
  expect(acceptedReceipt).toMatchObject({ accepted: [plan.decision_ref], failed: [] });
  const csrf = (await accepted.request().allHeaders())["x-csrf-token"];
  expect(csrf).toBeTruthy();
  const replay = () =>
    request.post(apply, { headers: { ...headers, "X-CSRF-Token": csrf }, data: body });
  const duplicate = await replay();
  expect(duplicate.status()).toBe(200);
  expect(await duplicate.json()).toEqual(acceptedReceipt);

  await expect
    .poll(async () => (await read<Schema["RunRead"]>(request, runPath, headers)).status, {
      timeout: 90_000,
    })
    .toBe("succeeded");
  const actual = await read<Schema["PlanRead"]>(request, `${runPath}/plans/${plan.id}`, headers);
  expect(actual.decision_status).toBe("accepted");
  const story = actual.complete_film!.story_step.receipt;
  expect(story).toMatchObject({
    episodes: {
      "1": {
        narration_segments: Object.fromEntries(
          paragraphs.map((item) => [item.key, sha256(Buffer.from(item.text))]),
        ),
      },
    },
  });
  const [finished] = actual.complete_film!.episodes;
  const ids = paragraphs.map((item) => {
    const step = finished.steps.find(
      (entry) => entry.key === "adopt_media" && entry.generation_key === item.key,
    );
    expect(step?.status).toBe("succeeded");
    expect(step!.receipt).not.toHaveProperty("shot_id");
    expect(step!.receipt).toMatchObject({
      node_run_id: expect.any(String),
      artifact_id: expect.any(String),
      voice_selection: {
        narration_target: {
          episode_id: expect.any(String),
          script_document_id: expect.any(String),
          approval: { segment_key: item.key, text_hash: sha256(Buffer.from(item.text)) },
        },
      },
    });
    return String(step!.receipt!.node_run_id);
  });
  expect(new Set(ids).size).toBe(2);
  const actualEvents = await events();
  expect(actualEvents.speech).toHaveLength(2);
  for (const item of paragraphs) {
    expect(actualEvents.speech).toContainEqual(
      expect.objectContaining({
        kind: "voice",
        segment_key: item.key,
        model,
        voice: "alloy",
        path: "/n13-narration/v1/audio/speech",
        speed: 1,
        input_hash: sha256(Buffer.from(item.text)),
        wav_hash: expect.stringMatching(/^[0-9a-f]{64}$/),
      }),
    );
  }
  expect((await replay()).status()).toBe(200);
  expect(await assets("character")).toEqual([]);
  expect((await events()).speech).toEqual(actualEvents.speech);

  await page.reload();
  await panel.getByRole("button", { name: "持续目标", exact: true }).click();
  const saved = panel
    .getByRole("region", { name: "项目持续目标" })
    .getByRole("region", { name: "完整制作方案" });
  const result = await verifyDelivery(request, root, headers, saved, finished, {
    duration: 4,
    subtitleCues: 2,
    subtitles,
  });
  expect((await cloudAccess()).allow_external_cloud).toBe(false);
  const after = await snapshot();
  expect(after.story.episodes).toHaveLength(1);
  expect(after.editing).toHaveLength(1);
  expect(after.production).toEqual([...ids, result.node_run_id].sort());
  const manifest = testInfo.outputPath("synthetic-narration-delivery.json");
  await writeFile(
    manifest,
    JSON.stringify({
      kind: "synthetic-institution-narration",
      project_id: project.id,
      plan_id: actual.id,
      plan_hash: actual.plan_hash,
      edit_session_id: result.edit_session_id,
      export_id: result.export_id,
      render_node_run_id: result.node_run_id,
      mp4_content_hash: result.content_hash,
      srt_content_hash: result.subtitle_content_hash,
      voice_run_ids: ids,
      voice_requests: actualEvents.speech,
    }) + "\n",
  );
  await testInfo.attach("synthetic-narration-delivery", {
    path: manifest,
    contentType: "application/json",
  });
});
