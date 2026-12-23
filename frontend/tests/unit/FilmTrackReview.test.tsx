import { createHash, webcrypto } from "node:crypto";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { UiProvider } from "../../src/components/ui";
import {
  ProjectScreeningRoom,
  type ScreeningSelection,
} from "../../src/features/director/ProjectScreeningRoom";
import type { FinalFilmRead } from "../../src/features/editing/api";
import { setSelectedWorkspaceId } from "../../src/lib/navigationPreferences";

const sha256 = (text: string) => createHash("sha256").update(text, "utf8").digest("hex");
const drifted = "1\n00:00:01,250 --> 00:00:02,250\nBridge\n";
const aligned = "1\n00:00:01,000 --> 00:00:02,000\nBridge\n";

function delivery(version: number, srt: string | null): FinalFilmRead {
  return {
    project_id: "project",
    edit_session_id: "editing",
    timeline_version: version,
    timeline_hash: sha256("timeline-" + version),
    export_id: "export-" + version,
    artifact_id: "mp4-" + version,
    node_run_id: "run-" + version,
    provider_operation_id: "operation-" + version,
    format: "dramaforge-final-film-v1",
    status: "completed",
    duration_seconds: "2.000",
    shot_count: 2,
    timeline_clip_count: 2,
    composite_artifact_ids: [],
    source_commit: "offline-film-fixture",
    mime_type: "video/mp4",
    byte_size: 512,
    storage_state: "available",
    content_hash: sha256("mp4-" + version),
    formal_references: [
      { clip_id: "first", timeline_edit: { subtitle: "" } },
      { clip_id: "second", timeline_edit: { subtitle: srt ? "Bridge" : "" } },
    ],
    ffprobe: {
      format: { format_name: "mov,mp4", duration: "2.000" },
      streams: [
        { codec_type: "video" },
        { codec_type: "audio", codec_name: "aac", duration: "1.960" },
      ],
    },
    render_summary: {
      timeline_renderer: "ffmpeg-v2",
      subtitle_cue_count: srt ? 1 : 0,
      timeline_time_map: [
        { clip_id: "first", start_ms: 0, end_ms: 1000 },
        { clip_id: "second", start_ms: 1000, end_ms: 2000 },
      ],
    },
    subtitle_artifact_id: srt ? "srt-" + version : null,
    subtitle_content_hash: srt ? sha256(srt) : null,
    subtitle_byte_size: srt ? Buffer.byteLength(srt, "utf8") : 0,
    subtitle_cue_count: srt ? 1 : 0,
  };
}

function mount(records: FinalFilmRead[], subtitles: Record<string, string>) {
  const read = vi.fn(async (input: string, init?: RequestInit) => {
    expect(init?.method ?? "GET").toBe("GET");
    const url = new URL(input, "https://local.test");
    if (url.pathname.endsWith("/edit-sessions")) {
      return Response.json([{ id: "editing", version: 3, name: "已确认剪辑" }]);
    }
    if (url.pathname.endsWith("/final-films")) {
      return Response.json(
        records.map((film) => ({
          project_id: film.project_id,
          edit_session_id: film.edit_session_id,
          timeline_version: film.timeline_version,
          node_run_id: film.node_run_id,
          status: "completed",
          attempt_no: 1,
          result: film,
        })),
      );
    }
    const id = url.pathname.split("/").at(-2);
    if (id && Object.hasOwn(subtitles, id)) {
      expect(url.searchParams.get("workspace_id")).toBe("studio");
      expect(init?.credentials).toBe("include");
      return new Response(subtitles[id]);
    }
    throw new Error("Unexpected read: " + input);
  });
  vi.stubGlobal("fetch", read);
  function ScreeningHarness() {
    const [selection, setSelection] = useState<ScreeningSelection>({});
    return (
      <ProjectScreeningRoom
        projectId="project"
        mode="film"
        loading={false}
        failed={false}
        selection={selection}
        onSelect={setSelection}
        onOpenShot={vi.fn()}
        onOpenScene={vi.fn()}
        onEdit={vi.fn()}
        onModeChange={vi.fn()}
        onFormalChange={vi.fn(async () => undefined)}
        onSelectSession={vi.fn()}
      />
    );
  }
  render(
    <UiProvider>
      <QueryClientProvider
        client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      >
        <ScreeningHarness />
      </QueryClientProvider>
    </UiProvider>,
  );
  return {
    subtitleReads: () =>
      read.mock.calls
        .map(([path]) => new URL(path, "https://local.test").pathname)
        .filter((path) => path.includes("/artifacts/")),
  };
}

const checkTracks = async () =>
  fireEvent.click(await screen.findByRole("button", { name: "核对音轨与字幕时间" }));
const panel = () => within(screen.getByRole("region", { name: "音轨与字幕时间核对" }));

beforeEach(() => {
  setSelectedWorkspaceId("studio");
  vi.stubGlobal("crypto", webcrypto);
  vi.stubGlobal(
    "URL",
    class extends URL {
      static createObjectURL = () => "blob:official-subtitle";
      static revokeObjectURL = vi.fn();
    },
  );
});

afterEach(() => {
  setSelectedWorkspaceId(null);
  vi.unstubAllGlobals();
});

it("checks the selected export only on request and compares a fixed cue, without leaking to history", async () => {
  const state = mount([delivery(3, drifted), delivery(2, aligned)], {
    "srt-3": drifted,
    "srt-2": aligned,
  });
  await screen.findByRole("heading", { name: "成片 · v3" });
  expect(state.subtitleReads()).toEqual([]);
  await checkTracks();
  expect(await panel().findByText(/字幕越界：1 条.*2\.250/)).toBeVisible();
  expect(panel().getByText(/音轨：1 条.*1\.960 秒/)).toBeVisible();
  expect(panel().getByText(/计划 1\.000 至 2\.000 秒，实际 1\.250 至 2\.250 秒/)).toBeVisible();
  expect(panel().getByText(/未听声音、未检查字幕内容或音画同步/)).toBeVisible();
  expect(state.subtitleReads()).toEqual(["/api/v1/projects/project/artifacts/srt-3/content"]);

  fireEvent.click(screen.getByRole("button", { name: "查看成片 · v2 · 记录 2" }));
  expect(screen.getByText("历史版本")).toBeVisible();
  expect(screen.queryByRole("region", { name: "音轨与字幕时间核对" })).toBeNull();
  expect(state.subtitleReads()).toHaveLength(1);
  await checkTracks();
  expect(await panel().findByText("字幕起止时间与该版本的固定时间一致。")).toBeVisible();
  expect(panel().getByText("1 条字幕均在成片时长内。")).toBeVisible();
  expect(state.subtitleReads()).toEqual([
    "/api/v1/projects/project/artifacts/srt-3/content",
    "/api/v1/projects/project/artifacts/srt-2/content",
  ]);
});

it("separates a measured video-only MP4 and missing SRT from failures of observation", async () => {
  const film = delivery(3, null);
  film.ffprobe!.streams = [{ codec_type: "video" }];
  const state = mount([film], {});
  await checkTracks();
  expect(panel().getByText("音轨：这份 MP4 没有音轨。")).toBeVisible();
  expect(panel().getByText("未交付独立 SRT，字幕时间未核对。")).toBeVisible();
  expect(state.subtitleReads()).toEqual([]);
});

it("does not claim SRT evidence after a byte mismatch or infer audio from unavailable proof", async () => {
  const film = delivery(3, aligned);
  film.ffprobe = null;
  mount([film], { "srt-3": drifted });
  await checkTracks();
  expect(await panel().findByText("无法核对独立 SRT 的交付来源，字幕时间未检查。")).toBeVisible();
  expect(panel().getByText(/音轨：未检查/)).toBeVisible();
  expect(panel().queryByText(/字幕(越界|时间偏移)：/)).toBeNull();
});

it("keeps the stream without inventing its duration or a missing historical timing target", async () => {
  const film = delivery(3, aligned);
  film.timeline_hash = null;
  film.ffprobe!.streams = [{ codec_type: "video" }, { codec_type: "audio" }];
  mount([film], { "srt-3": aligned });
  await checkTracks();
  expect(await panel().findByText("缺少这次交付的固定字幕时间，未比较偏移。")).toBeVisible();
  expect(panel().getByText(/音轨：1 条.*时长：未记录/)).toBeVisible();
  expect(panel().getByText("1 条字幕均在成片时长内。")).toBeVisible();
});
