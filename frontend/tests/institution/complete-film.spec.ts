import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import { expect, test, type APIRequestContext, type Locator } from "@playwright/test";

import type { components } from "../../src/shared/api/generated";

type Schema = components["schemas"];
type Headers = Record<string, string>;

const upstream = "http://institution-upstream-quality:9000";
const imageName = "N13 许可蓝色静图";
const filmCases = [
  {
    projectName: "N13 机构宣传片",
    workType: "animation_promo",
    caption: "正月十五，欢迎来古城赏灯。",
    episodeCount: 1,
    instruction: "请制作一部介绍灯会的宣传片。",
  },
  {
    projectName: "N13 机构单集漫剧",
    workType: "single_comic",
    caption: "小满：桥下的灯还亮着。",
    episodeCount: 1,
    instruction: "请制作一部关于水巷灯会的单集漫剧。",
  },
  {
    projectName: "N13 机构连续漫剧",
    workType: "serial_comic",
    caption: "第二集，桥头再会。",
    episodeCount: 2,
    instruction: "请把古城水巷灯会做成两集连续漫剧。",
  },
] as const;

async function read<T>(request: APIRequestContext, path: string, headers?: Headers): Promise<T> {
  const response = await request.get(path, { headers });
  expect(response.ok(), `${path} returned ${response.status()}`).toBe(true);
  return response.json() as Promise<T>;
}

async function findProject(request: APIRequestContext, name: string) {
  const login = await request.post("/api/v1/auth/login", {
    data: { email: "n13-institution@example.com", password: "Synthetic-N13-journey-2026" },
  });
  expect(login.status()).toBe(200);
  const spaces = await read<Schema["WorkspaceRead"][]>(request, "/api/v1/workspaces");
  for (const workspace of spaces) {
    const headers = { "X-Workspace-Id": workspace.id };
    const projects = await read<Schema["ProjectRead"][]>(
      request,
      `/api/v1/workspaces/${workspace.id}/projects`,
      headers,
    );
    const project = projects.find((entry) => entry.name === name);
    if (project) return { project, headers };
  }
  throw new Error(`Institution bootstrap did not provision ${name}`);
}

async function businessSnapshot(request: APIRequestContext, root: string, headers: Headers) {
  const [story, editing, production, artifacts] = await Promise.all([
    read<Schema["ScriptWorkspaceRead"]>(request, `${root}/script`, headers),
    read<Schema["EditSessionSummaryRead"][]>(request, `${root}/edit-sessions`, headers),
    read<Schema["ProductionRunPage"]>(request, `${root}/production-history/runs`, headers),
    read<Schema["ProductionArtifactPage"]>(
      request,
      `${root}/production-history/artifacts`,
      headers,
    ),
  ]);
  return {
    story,
    editing,
    production: production.items.map((run) => run.id).sort(),
    artifacts: artifacts.items.map((artifact) => artifact.id).sort(),
  };
}

function sha256(bytes: Buffer) {
  return createHash("sha256").update(bytes).digest("hex");
}

async function openEpisode(card: Locator, number: number, title: string) {
  const disclosure = card.getByRole("button", { name: `第 ${number} 集 · ${title}`, exact: true });
  if ((await disclosure.getAttribute("aria-expanded")) !== "true") await disclosure.click();
}

async function expectPlayback(player: Locator) {
  await player.evaluate(async (node: HTMLVideoElement) => {
    node.muted = true;
    await node.play();
  });
  await expect
    .poll(() =>
      player.evaluate((node: HTMLVideoElement) => ({
        decodable: node.readyState >= 2 && node.videoWidth > 0 && node.videoHeight > 0,
        duration: Math.round(node.duration * 10) / 10,
        played: node.currentTime > 0,
      })),
    )
    .toEqual({ decodable: true, duration: 2, played: true });
}

async function verifyDelivery(
  request: APIRequestContext,
  root: string,
  headers: Headers,
  card: Locator,
  episode: Schema["CompleteFilmEpisodePreview"],
) {
  const number = episode.episode_number;
  const delivered = episode.steps.find((step) => step.key === "deliver");
  expect(delivered?.status).toBe("succeeded");
  expect(delivered?.receipt).toMatchObject({
    artifact_id: expect.any(String),
    subtitle_artifact_id: expect.any(String),
    node_run_id: expect.any(String),
    export_id: expect.any(String),
    edit_session_id: expect.any(String),
    mp4_content_hash: expect.stringMatching(/^[0-9a-f]{64}$/),
    srt_content_hash: expect.stringMatching(/^[0-9a-f]{64}$/),
  });
  const receipt = delivered!.receipt!;
  const job = await read<Schema["FinalFilmJobRead"]>(
    request,
    `${root}/final-film/runs/${receipt.node_run_id}`,
    headers,
  );
  expect(job).toMatchObject({
    edit_session_id: receipt.edit_session_id,
    timeline_version: receipt.timeline_version,
    timeline_hash: receipt.timeline_hash,
    artifact_id: receipt.artifact_id,
    export_id: receipt.export_id,
    result: {
      mime_type: "video/mp4",
      storage_state: "available",
      content_hash: receipt.mp4_content_hash,
      subtitle_artifact_id: receipt.subtitle_artifact_id,
      subtitle_content_hash: receipt.srt_content_hash,
      subtitle_cue_count: 1,
    },
  });

  await openEpisode(card, number, episode.title);
  const delivery = card.getByRole("region", { name: `第 ${number} 集成片`, exact: true });
  await expect(delivery).toBeVisible();
  const mp4Link = delivery.getByRole("link", { name: "下载本集 MP4" });
  const srtLink = delivery.getByRole("link", { name: "下载本集字幕" });
  for (const [link, id] of [
    [mp4Link, receipt.artifact_id],
    [srtLink, receipt.subtitle_artifact_id],
  ] as const) {
    await expect(link).toHaveAttribute(
      "href",
      `${root}/artifacts/${id}/content?workspace_id=${headers["X-Workspace-Id"]}`,
    );
  }
  await expect(delivery.getByRole("link", { name: "查看本集成片与剪辑" })).toHaveAttribute(
    "href",
    `/projects/${job.project_id}?tool=editing&sessionId=${job.edit_session_id}`,
  );

  const [mp4, srt] = await Promise.all([
    request.get((await mp4Link.getAttribute("href"))!, { headers }),
    request.get((await srtLink.getAttribute("href"))!, { headers }),
  ]);
  expect(mp4.ok()).toBe(true);
  expect(srt.ok()).toBe(true);
  expect(mp4.headers()["content-type"]).toContain("video/mp4");
  expect(srt.headers()["content-type"]).toMatch(/(subrip|text\/plain)/i);
  const videoBytes = await mp4.body();
  const subtitles = await srt.body();
  expect(videoBytes.subarray(4, 8).toString("ascii")).toBe("ftyp");
  expect(videoBytes.length).toBe(job.result!.byte_size);
  expect(sha256(videoBytes)).toBe(receipt.mp4_content_hash);
  expect(subtitles.length).toBe(job.result!.subtitle_byte_size);
  expect(sha256(subtitles)).toBe(receipt.srt_content_hash);
  expect(subtitles.toString("utf8").replaceAll("\r\n", "\n").trim()).toBe(
    `1\n00:00:00,000 --> 00:00:02,000\n第 ${number} 集，灯影映水。`,
  );

  const player = delivery.getByLabel(`第 ${number} 集成片播放器`);
  await expect(player).toHaveAttribute("src", (await mp4Link.getAttribute("href"))!);
  await expectPlayback(player);
  const testInfo = test.info();
  const mp4Path = testInfo.outputPath(`episode-${number}.mp4`);
  const srtPath = testInfo.outputPath(`episode-${number}.srt`);
  for (const [link, path, format, expectedHash] of [
    [mp4Link, mp4Path, "mp4", receipt.mp4_content_hash],
    [srtLink, srtPath, "srt", receipt.srt_content_hash],
  ] as const) {
    const downloading = link.page().waitForEvent("download");
    await link.click();
    const download = await downloading;
    expect(download.suggestedFilename()).toBe(`episode-${number}.${format}`);
    expect(new URL(download.url()).pathname).toBe(
      new URL((await link.getAttribute("href"))!, link.page().url()).pathname,
    );
    await download.saveAs(path);
    expect(sha256(await readFile(path))).toBe(expectedHash);
  }
  await testInfo.attach(`episode-${number}.mp4`, {
    path: mp4Path,
    contentType: "video/mp4",
  });
  await testInfo.attach(`episode-${number}.srt`, {
    path: srtPath,
    contentType: "application/x-subrip",
  });
  return job.result!;
}

async function reviseCaption(
  card: Locator,
  root: string,
  headers: Headers,
  episodes: Schema["CompleteFilmEpisodePreview"][],
  originals: Schema["FinalFilmRead"][],
  caption: string,
  writes: string[],
  before: Awaited<ReturnType<typeof businessSnapshot>>,
) {
  const page = card.page();
  const request = page.request;
  const target = episodes.at(-1)!;
  const original = originals.at(-1)!;
  const session = `${root}/edit-sessions/${original.edit_session_id}`;
  const series = async () => {
    const deliveries = await read<Schema["EpisodeDeliveryRead"]>(
      request,
      `${root}/deliveries/episodes`,
      headers,
    );
    expect(deliveries.summary?.episodes).toHaveLength(2);
    return deliveries.summary!;
  };
  const initialSeries = originals.length > 1 ? await series() : null;
  const first = initialSeries?.episodes[0];
  if (initialSeries) {
    expect(initialSeries.ready).toBe(true);
    expect(first).toMatchObject({
      episode_number: 1,
      export_id: originals[0].export_id,
      mp4_content_hash: originals[0].content_hash,
      srt_content_hash: originals[0].subtitle_content_hash,
      blockers: [],
    });
  }
  await openEpisode(card, target.episode_number, target.title);
  await card
    .getByRole("region", { name: `第 ${target.episode_number} 集成片`, exact: true })
    .getByRole("link", { name: "查看本集成片与剪辑" })
    .click();
  const editor = page.getByTestId("clip-subtitle-0");
  await expect(editor).toHaveValue(`第 ${target.episode_number} 集，灯影映水。`);
  await editor.fill(caption);
  const exportFilm = page.getByTestId("export-final-film");
  await expect(exportFilm).toBeDisabled();
  const saving = page.waitForResponse(
    (response) =>
      response.request().method() === "PATCH" &&
      new URL(response.url()).pathname === `${session}/timeline`,
  );
  await page.getByTestId("save-edit-timeline").click();
  const saved = await saving;
  expect(saved.status()).toBe(200);
  expect(saved.request().postDataJSON().expected_session_version).toBe(original.timeline_version);
  const edit: Schema["EditSessionRead"] = await saved.json();
  expect(edit).toMatchObject({
    id: original.edit_session_id,
    episode_id: original.episode_id,
    version: original.timeline_version + 1,
    timeline: {
      clips: [
        {
          subtitle: caption,
          selection_snapshot: {
            artifact_id: target.source_facts[0].artifact_id,
            artifact_hash: target.source_facts[0].artifact_hash,
          },
        },
      ],
    },
  });
  await expect(exportFilm).toBeEnabled();
  await page.reload();
  await expect(editor).toHaveValue(caption);
  await expect(page.getByTestId("final-film-result")).toContainText("历史版本");
  expect((await businessSnapshot(request, root, headers)).production).toEqual(before.production);
  if (first) {
    const pending = await series();
    expect(pending.ready).toBe(false);
    expect(pending.episodes[0]).toEqual(first);
    expect(pending.episodes[1].blockers).toEqual(["DELIVERY_CURRENT_EXPORT_MISSING"]);
  }

  const rendering = page.waitForResponse(
    (response) =>
      response.request().method() === "POST" &&
      new URL(response.url()).pathname === `${root}/final-film/render`,
  );
  await exportFilm.click();
  const submitted = await rendering;
  expect(submitted.status()).toBe(202);
  expect(submitted.request().postDataJSON()).toMatchObject({
    edit_session_id: edit.id,
    expected_timeline_version: edit.version,
  });
  const queued: Schema["FinalFilmJobRead"] = await submitted.json();
  const result = page.getByTestId("final-film-result");
  await expect(result).toContainText("当前版本", { timeout: 45_000 });
  const history = await read<Schema["FinalFilmJobRead"][]>(
    request,
    `${session}/final-films`,
    headers,
  );
  expect(history).toHaveLength(2);
  expect(history).toContainEqual(
    expect.objectContaining({
      node_run_id: original.node_run_id,
      export_id: original.export_id,
      timeline_version: original.timeline_version,
      artifact_id: original.artifact_id,
    }),
  );
  const completed = history.find((job) => job.node_run_id === queued.node_run_id);
  expect(completed?.status).toBe("completed");
  const revised = completed!.result!;
  expect(revised).toMatchObject({
    timeline_version: edit.version,
    episode_id: original.episode_id,
    edit_session_id: edit.id,
    subtitle_cue_count: 1,
    render_summary: { subtitle_burn_applied: true },
  });
  expect(revised.export_id).not.toBe(original.export_id);
  expect(revised.artifact_id).not.toBe(original.artifact_id);
  expect(revised.subtitle_artifact_id).not.toBe(original.subtitle_artifact_id);
  expect(revised.timeline_hash).not.toBe(original.timeline_hash);
  expect(revised.content_hash).not.toBe(original.content_hash);
  expect(revised.subtitle_content_hash).not.toBe(original.subtitle_content_hash);
  const url = (id: string) =>
    `${root}/artifacts/${id}/content?workspace_id=${headers["X-Workspace-Id"]}`;
  const player = result.getByTestId("final-film-player");
  await expect(player).toHaveAttribute("src", url(revised.artifact_id));
  await expectPlayback(player);
  await expect(result.getByTestId("final-film-subtitle-download")).toHaveAttribute(
    "href",
    url(revised.subtitle_artifact_id!),
  );
  for (const film of [...originals, revised]) {
    const video = await request.get(url(film.artifact_id), { headers });
    const srt = await request.get(url(film.subtitle_artifact_id!), { headers });
    expect(video.ok()).toBe(true);
    expect(srt.ok()).toBe(true);
    expect(sha256(await video.body())).toBe(film.content_hash);
    expect(sha256(await srt.body())).toBe(film.subtitle_content_hash);
    if (film === revised) {
      expect((await srt.text()).replaceAll("\r\n", "\n").trim()).toBe(
        `1\n00:00:00,000 --> 00:00:02,000\n${caption}`,
      );
    }
  }
  await page
    .getByRole("button", { name: new RegExp(`查看成片 · v${original.timeline_version} ·`) })
    .click();
  await expect(result).toContainText("历史版本");
  await expect(player).toHaveAttribute("src", url(original.artifact_id));
  await expect(result.getByTestId("final-film-subtitle-download")).toHaveAttribute(
    "href",
    url(original.subtitle_artifact_id!),
  );
  await expect(editor).toHaveValue(caption);
  if (first) {
    const delivered = await series();
    expect(delivered.ready).toBe(true);
    expect(delivered.episodes[0]).toEqual(first);
    expect(delivered.episodes[1]).toMatchObject({
      episode_number: 2,
      export_id: revised.export_id,
      render_node_run_id: revised.node_run_id,
      mp4_content_hash: revised.content_hash,
      srt_content_hash: revised.subtitle_content_hash,
      blockers: [],
    });
  }
  const after = await businessSnapshot(request, root, headers);
  expect(after.story).toEqual(before.story);
  expect(after.production).toEqual([...before.production, revised.node_run_id].sort());
  expect(writes.filter((path) => path.endsWith("/timeline"))).toEqual([`${session}/timeline`]);
  expect(writes.filter((path) => path.startsWith(`${root}/final-film/`))).toEqual([
    `${root}/final-film/prepare-preview`,
    `${root}/final-film/prepare`,
    `${root}/final-film/render`,
  ]);
}

for (const { projectName, workType, episodeCount, instruction, caption } of filmCases) {
  test(`${projectName} 从真实导演方案一次确认到可播放成品`, async ({ page }) => {
    test.setTimeout(150_000);
    const request = page.request;
    const { project, headers } = await findProject(request, projectName);
    expect(project.work_type).toBe(workType);
    const root = `/api/v1/projects/${project.id}`;
    const goals = `${root}/director/master-runs`;
    const before = await businessSnapshot(request, root, headers);
    expect(before.story.document).toBeNull();
    expect(before.story.episodes).toEqual([]);
    expect(before.editing).toEqual([]);
    expect((await read<Schema["RunPage"]>(request, goals, headers)).items).toEqual([]);
    const upstreamBefore = await read<unknown[]>(request, `${upstream}/film-events`);

    await page.addInitScript(
      (workspace) => sessionStorage.setItem("dramaforge.selected-workspace-id", workspace),
      project.workspace_id,
    );
    await page.goto(`/projects/${project.id}`);
    const workspace = page.getByTestId("project-workspace");
    await expect(workspace).toHaveAttribute("data-layout", "initial");
    const panel = page.getByRole("complementary", { name: "项目导演对话" });
    const conversation = panel.getByRole("region", { name: "本次制作方案与进度" });
    const confirm = conversation.getByRole("button", { name: "确认方案并持续制作", exact: true });
    const writes: string[] = [];
    page.on("request", (event) => {
      const path = new URL(event.url()).pathname;
      if (event.method() !== "GET" && path.startsWith(root)) writes.push(path);
    });
    const requestSent = page.waitForResponse((response) => {
      const event = response.request();
      return (
        event.method() === "POST" &&
        new URL(response.url()).pathname.startsWith(`${root}/director/threads/`) &&
        new URL(response.url()).pathname.endsWith("/messages")
      );
    });
    await panel
      .getByRole("textbox", { name: "给导演的想法" })
      .fill(
        `${instruction}只用项目中有许可的蓝色静图，每集两秒，字幕为“第几集，灯影映水。”。不生成新素材，交付可播放成片和字幕。`,
      );
    await panel.getByRole("button", { name: "制定完整制作方案", exact: true }).click();
    const acceptance = await requestSent;
    expect(acceptance.status()).toBe(202);
    expect(acceptance.request().postDataJSON()).toMatchObject({
      intent: "create_goal",
      content: expect.stringContaining(instruction),
    });
    await expect(confirm).toBeVisible({ timeout: 60_000 });
    await expect(workspace).toHaveAttribute("data-layout", "expanded");
    await expect(page.getByRole("region", { name: "作品放映台" })).toBeVisible();
    const card = conversation.getByRole("region", { name: "完整制作方案" });
    await expect(card.getByText(`共 ${episodeCount} 集。`, { exact: false })).toBeVisible();
    await expect(card.getByText(/本次预计新增 0 次供应商操作，目标累计上限 0 次/)).toBeVisible();

    const [pendingRun] = (await read<Schema["RunPage"]>(request, goals, headers)).items;
    expect(pendingRun).toMatchObject({ project_id: project.id, current_plan_id: null });
    const runPath = `${goals}/${pendingRun.id}`;
    const [plan] = await read<Schema["PlanRead"][]>(request, `${runPath}/plans`, headers);
    expect(plan.decision_status).toBe("pending");
    expect(plan.complete_film?.episodes).toHaveLength(episodeCount);
    for (const episode of plan.complete_film!.episodes) {
      expect(episode.outputs).toEqual(["mp4", "srt"]);
      expect(episode.generations).toEqual([]);
      expect(episode.source_facts).toHaveLength(1);
      expect(episode.source_facts[0].display_name).toBe(imageName);
      expect(episode.clips[0].source.kind).toBe("asset_version");
    }
    await openEpisode(card, 1, plan.complete_film!.episodes[0].title);
    await card.getByRole("button", { name: "本集故事与片段安排", exact: true }).click();
    const firstClip = card.getByRole("listitem").filter({ hasText: "第 1 集，灯影映水。" });
    await expect(firstClip.getByText(imageName, { exact: true })).toBeVisible();
    await expect(card.getByRole("link", { name: "下载本集 MP4" })).toHaveCount(0);
    expect(await businessSnapshot(request, root, headers)).toEqual(before);
    expect(writes.filter((path) => path.endsWith("/apply"))).toEqual([]);

    const planPath = `${runPath}/plans/${plan.id}`;
    const applyPath = `${root}/director/proposals/${plan.proposal_id}/apply`;
    const applyResponse = page.waitForResponse(
      (response) =>
        response.request().method() === "POST" && new URL(response.url()).pathname === applyPath,
    );
    await confirm.click();
    await page
      .getByRole("dialog", { name: "核对制作授权" })
      .getByRole("button", { name: "确认方案并持续制作", exact: true })
      .click();
    const applied = await applyResponse;
    expect(applied.status()).toBe(200);
    expect(applied.request().postDataJSON()).toMatchObject({
      decisions: [{ item_id: plan.decision_ref, decision: "accepted" }],
    });
    expect(await applied.json()).toMatchObject({ accepted: [plan.decision_ref], failed: [] });
    await expect(confirm).toHaveCount(0);
    await expect
      .poll(async () => (await read<Schema["RunRead"]>(request, runPath, headers)).status, {
        timeout: 90_000,
      })
      .toBe("succeeded");

    const actual = await read<Schema["PlanRead"]>(request, planPath, headers);
    expect(actual.decision_status).toBe("accepted");
    expect(actual.complete_film?.story_step.status).toBe("succeeded");
    expect(actual.complete_film?.episodes).toHaveLength(episodeCount);
    await page.reload();
    await panel.getByRole("button", { name: "持续目标", exact: true }).click();
    const saved = panel.getByRole("region", { name: "项目持续目标" }).getByRole("region", {
      name: "完整制作方案",
    });
    const originals: Schema["FinalFilmRead"][] = [];
    for (const episode of actual.complete_film!.episodes) {
      originals.push(await verifyDelivery(request, root, headers, saved, episode));
    }
    const after = await businessSnapshot(request, root, headers);
    expect(after.story.episodes).toHaveLength(episodeCount);
    expect(after.editing).toHaveLength(episodeCount);
    const renderRunIds = originals.map((film) => film.node_run_id);
    expect(after.production).toEqual([...before.production, ...renderRunIds].sort());
    expect(writes.filter((path) => path.endsWith("/apply"))).toEqual([applyPath]);
    expect(writes.filter((path) => /\/(executions|render|exports?|timeline)$/.test(path))).toEqual(
      [],
    );
    await test.step("只改最后一集字幕，保存后单独导出并回看旧版", async () => {
      await reviseCaption(
        saved,
        root,
        headers,
        actual.complete_film!.episodes,
        originals,
        caption,
        writes,
        after,
      );
    });
    const events = await read<unknown[]>(request, `${upstream}/film-events`);
    expect(events.slice(upstreamBefore.length)).toEqual([
      expect.objectContaining({ kind: "text", phase: "materials", episode_count: episodeCount }),
      expect.objectContaining({ kind: "text", phase: "propose", episode_count: episodeCount }),
    ]);
    expect(await read(request, `${upstream}/events`)).toEqual([]);
  });
}
