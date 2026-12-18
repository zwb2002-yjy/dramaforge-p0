import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import { expect, test, type APIRequestContext, type Locator } from "@playwright/test";

import type { components } from "../../src/shared/api/generated";

type Schema = components["schemas"];
type Headers = Record<string, string>;

export async function read<T>(
  request: APIRequestContext,
  path: string,
  headers?: Headers,
): Promise<T> {
  const response = await request.get(path, { headers });
  expect(response.ok(), `${path} returned ${response.status()}`).toBe(true);
  return response.json() as Promise<T>;
}

export async function findProject(request: APIRequestContext, name: string) {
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

export async function businessSnapshot(request: APIRequestContext, root: string, headers: Headers) {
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

export function sha256(bytes: Buffer) {
  return createHash("sha256").update(bytes).digest("hex");
}

export async function openEpisode(card: Locator, number: number, title: string) {
  const disclosure = card.getByRole("button", { name: `第 ${number} 集 · ${title}`, exact: true });
  if ((await disclosure.getAttribute("aria-expanded")) !== "true") await disclosure.click();
}

export async function expectPlayback(player: Locator, duration = 2) {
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
    .toEqual({ decodable: true, duration, played: true });
}

export async function verifyDelivery(
  request: APIRequestContext,
  root: string,
  headers: Headers,
  card: Locator,
  episode: Schema["CompleteFilmEpisodePreview"],
  options: { duration?: number; subtitleCues?: number; subtitles?: string } = {},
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
      subtitle_cue_count: options.subtitleCues ?? 1,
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
    options.subtitles ?? `1\n00:00:00,000 --> 00:00:02,000\n第 ${number} 集，灯影映水。`,
  );

  const player = delivery.getByLabel(`第 ${number} 集成片播放器`);
  await expect(player).toHaveAttribute("src", (await mp4Link.getAttribute("href"))!);
  await expectPlayback(player, options.duration);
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
