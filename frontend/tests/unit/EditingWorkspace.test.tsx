import { getSelectOption, expectSelectValue, selectValue } from "./selectValue";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render as renderDOM, screen, waitFor, within } from "@testing-library/react";
import type { ReactElement } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { EditingWorkspace } from "../../src/features/editing/EditingWorkspace";
import { queryKeys } from "../../src/lib/queryKeys";
import type { OpenCutManifestRead } from "../../src/features/editing/api";
import { ProjectDirectorDraft } from "../fixtures/ProjectDirectorDraft";

const PROJECT_ID = "project-1";
const SCENE_ID = "scene-1";
const SHOT_ID = "shot-1";
const SESSION_ID = "edit-session-1";

function render(ui: ReactElement) {
  return renderDOM(ui, {
    wrapper: ({ children }) => (
      <ProjectDirectorDraft projectId={PROJECT_ID}>{children}</ProjectDirectorDraft>
    ),
  });
}

function fillDirectorDraft(text: string) {
  const toggle = screen.getByRole("button", { name: /^导演剪辑建议$/ });
  if (toggle.getAttribute("aria-expanded") !== "true") fireEvent.click(toggle);
  fireEvent.change(screen.getByLabelText("给导演的想法"), { target: { value: text } });
}

function json(body: unknown, status = 200): Promise<Response> {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    }),
  );
}

// Discovery is exercised end-to-end by EditingRecovery.test.tsx. Keep these
// pre-existing lifecycle fixtures focused on their exact session/manifest calls;
// only the two new read-only GET endpoints are answered here, never a POST.
function mockEditingFetch(implementation: typeof fetch) {
  return vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
    const url = String(input);
    if ((init?.method ?? "GET") === "GET" && url.endsWith("/assets")) return json([]);
    if (
      (init?.method ?? "GET") === "GET" &&
      (url.endsWith("/edit-sessions") || url.endsWith("/final-films"))
    )
      return json([]);
    return implementation(input, init);
  });
}

function manifest(
  clips: Array<Record<string, unknown>>,
  shots: Array<Record<string, unknown>>,
): OpenCutManifestRead {
  return {
    schema_version: "opencut-manifest-v2",
    adapter: "dramaforge-opencut-adapter-v1",
    project_id: PROJECT_ID,
    official_line: "formal",
    timeline: {
      duration_seconds: String(clips.length * 3),
      frame_rate: 24,
      timebase: "1/24",
      aspect_ratio: "16:9",
    },
    tracks: [
      {
        id: "video-main",
        kind: "video",
        name: "正式视频",
        locked: false,
        muted: false,
        clips: clips as never,
      },
      {
        id: "audio-dialogue",
        kind: "audio",
        name: "对白与声音",
        locked: false,
        muted: false,
        clips: [],
      },
      {
        id: "subtitle-main",
        kind: "subtitle",
        name: "字幕",
        locked: false,
        muted: false,
        clips: [],
      },
    ],
    shots: shots as never,
  };
}

function formalClip(artifactId: string, shotId = SHOT_ID): Record<string, unknown> {
  return {
    id: `video-${artifactId}`,
    shot_id: shotId,
    scene_id: SCENE_ID,
    track_kind: "video",
    timeline_start_seconds: "0",
    timeline_end_seconds: "3",
    source_in_seconds: "0",
    duration_seconds: "3",
    artifact_id: artifactId,
    source_url: `/api/v1/projects/${PROJECT_ID}/artifacts/${artifactId}/content`,
    mime_type: "video/mp4",
    text: null,
    trace: {
      artifact_id: artifactId,
      source_kind: "formal_run",
      node_run_id: "run-1",
      reference_artifact_ids: [],
      parameters: {},
      effective_request: {},
    },
  };
}

const DEFAULT_SESSION_TIMELINE = {
  clips: [
    {
      id: "clip-1",
      episode_id: "episode-1",
      scene_id: SCENE_ID,
      shot_id: SHOT_ID,
      artifact_id: "artifact-formal",
      order: 1,
      duration_seconds: 3,
      subtitle: "Hello",
      audio_id: null,
      transition: null,
    },
    {
      id: "clip-2",
      episode_id: "episode-1",
      scene_id: SCENE_ID,
      shot_id: "shot-2",
      artifact_id: "artifact-formal-2",
      order: 2,
      duration_seconds: 4,
      subtitle: "World",
      audio_id: "audio-2",
      transition: { kind: "cut" },
    },
  ],
  metadata: { auto_built: true },
};

function shot(shotId = SHOT_ID, artifactId?: string): Record<string, unknown> {
  return {
    shot_id: shotId,
    shot_number: Number(shotId.endsWith("2") ? 2 : 1),
    scene_id: SCENE_ID,
    timeline_start_seconds: "0",
    duration_seconds: "3",
    dialogue: "Hello",
    status: "complete",
    artifact_ids: artifactId ? [artifactId] : [],
    formal_artifacts: artifactId ? { video: artifactId } : {},
  };
}

function renderWorkspace() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <EditingWorkspace projectId={PROJECT_ID} />
    </QueryClientProvider>,
  );
  return queryClient;
}

function persistedSession(
  timeline: Record<string, unknown> = DEFAULT_SESSION_TIMELINE,
  version = 1,
) {
  return {
    id: SESSION_ID,
    project_id: PROJECT_ID,
    name: "Director Cut",
    status: "draft",
    version,
    timeline,
    production_lineage: {
      lineage_readonly: true,
      clips: [{ shot_id: SHOT_ID, artifact_id: "artifact-formal" }],
    },
    created_at: "2026-08-31T00:00:00Z",
    updated_at: "2026-08-31T00:00:00Z",
  };
}

function editingSuggestion(version = 1, withSubtitle = false) {
  return {
    proposal_id: "proposal-1",
    item_id: "proposal-item-1",
    suggestion: {
      base_session_version: version,
      plan: {
        operations: [
          { operation: "reorder_clips", clip_ids: ["clip-2", "clip-1"] },
          { operation: "set_clip_duration", clip_id: "clip-1", duration_seconds: 2.5 },
          ...(withSubtitle
            ? [
                {
                  operation: "set_clip_subtitle",
                  clip_id: "clip-1",
                  subtitle: "停一下。\n再回答。",
                },
              ]
            : []),
        ],
      },
      rationale: "让开场更快进入冲突。",
      benefit: "节奏更紧凑。",
      cost: "需要重新确认停顿。",
      risk: "对白衔接可能更紧。",
      impact: "仅影响当前 EditSession 时间线。",
    },
    director_evidence: {
      turn_id: "88888888-8888-4888-8888-888888888888",
      request_key: "editing-suggestion:test",
      context_hash: "a".repeat(64),
      output_hash: "b".repeat(64),
      slot: "planning.storyboard",
      model_id: "litellm/script-quality",
      model_binding_ref: "production-model-profile:test@3:planning.storyboard",
      actual_model: "upstream/editor-v1",
      transport_status: "succeeded",
      token_usage: { total_tokens: 60 },
      reported_cost: "0.004",
      cost_status: "reported",
      currency: "USD",
      schema_repair_count: 0,
    },
  };
}

function repairRouting(canFix = false) {
  return {
    project_id: PROJECT_ID,
    session_id: SESSION_ID,
    session_version: 1,
    can_fix_in_timeline: canFix,
    proposal_id: canFix ? null : "repair-proposal-1",
    item_id: canFix ? null : "repair-item-1",
    shot_ids: canFix ? [] : [SHOT_ID],
    reason: canFix
      ? "该问题可以在当前 EditSession 时间线内处理，无需生产 Repair。"
      : "这段表演需要补拍，时间线无法解决。",
  };
}

function finalFilmRead() {
  return {
    project_id: PROJECT_ID,
    edit_session_id: SESSION_ID,
    timeline_version: 1,
    export_id: "export-final-1",
    artifact_id: "artifact-final-1",
    node_run_id: "node-run-final-1",
    provider_operation_id: "op-final-1",
    format: "dramaforge-final-film-v1",
    status: "completed",
    duration_seconds: "15.233",
    shot_count: 3,
    timeline_clip_count: 3,
    composite_artifact_ids: ["composite-1", "composite-2", "composite-3"],
    source_commit: "720bde4",
    mime_type: "video/mp4",
    byte_size: 1024,
    storage_state: "available",
    content_hash: "c".repeat(64),
    idempotency_key: "final-project-1-edit-session-1-1",
  };
}

function renderPersistedSession(onSessionCreated?: (sessionId: string) => void) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <EditingWorkspace
        projectId={PROJECT_ID}
        sessionId={SESSION_ID}
        onSessionCreated={onSessionCreated}
      />
    </QueryClientProvider>,
  );
  return queryClient;
}

afterEach(() => {
  vi.restoreAllMocks();
  window.sessionStorage.clear();
});

describe("EditingWorkspace", () => {
  it("selects exact adopted project members in the draft before a single explicit Save", async () => {
    const assetRows = [
      { id: "still-a", media: "image", caption: "红底" },
      { id: "still-b", media: "image", caption: "绿底" },
      { id: "voice", media: "audio", caption: "音轨" },
    ].map(({ id, media, caption }) => ({
      asset_id: `asset-${media}`,
      asset_name: "本项目素材",
      asset_version_id: `version-${media}`,
      version_number: 4,
      asset_version_reference_id: id,
      artifact_id: `artifact-${id}`,
      label: caption,
      media_kind: media,
      duration_seconds: media === "audio" ? 1.5 : null,
      preview_url: `/api/v1/projects/${PROJECT_ID}/artifacts/artifact-${id}/content?edit_content_hash=${"a".repeat(64)}`,
    }));
    const writes: unknown[] = [];
    mockEditingFetch((input, init) => {
      const url = String(input);
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) {
        return json(persistedSession({ clips: [], metadata: {} }));
      }
      if (url.includes("/editing/asset-sources?")) {
        const params = new URL(url, "http://test").searchParams;
        expect(params.get("limit")).toBe("30");
        return params.get("cursor") === "after-filtered-page"
          ? json({ items: assetRows, next_cursor: null })
          : json({ items: [], next_cursor: "after-filtered-page" });
      }
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "test" });
      if (init?.method === "PATCH") {
        const patch = JSON.parse(String(init.body));
        writes.push(patch);
        return json(persistedSession(patch.timeline, 2));
      }
      return json({});
    });
    renderPersistedSession();
    const choose = async (id: string) => {
      fireEvent.click(await screen.findByRole("button", { name: "选用本项目素材" }));
      await selectValue(await screen.findByLabelText("选择已采用素材成员"), id);
    };
    fireEvent.click(await screen.findByRole("button", { name: "选用本项目素材" }));
    fireEvent.click(await screen.findByRole("button", { name: "加载更多素材" }));
    await selectValue(await screen.findByLabelText("选择已采用素材成员"), "still-a");
    const add = screen.getByRole("button", { name: "添加为新片段" });
    const pictured = screen.getByAltText("已采用图片预览");
    fireEvent.load(pictured);
    expect(add).toBeDisabled();
    fireEvent.change(screen.getByLabelText("图片停留时长（秒）"), { target: { value: "1.25" } });
    fireEvent.click(add);
    expect(screen.getByAltText("片段 1 原始图片预览")).toHaveAttribute(
      "src",
      pictured.getAttribute("src"),
    );

    await choose("still-b");
    fireEvent.load(screen.getByAltText("已采用图片预览"));
    fireEvent.change(screen.getByLabelText("图片停留时长（秒）"), { target: { value: "2" } });
    fireEvent.click(screen.getByRole("button", { name: "替换当前片段画面" }));
    expect(screen.getAllByTestId("edit-session-clip")).toHaveLength(1);
    expect(screen.queryByLabelText("片段 1 入点")).not.toBeInTheDocument();
    expect(screen.getByLabelText("片段 1 时长")).toHaveValue(2);

    await choose("voice");
    const decoded = screen.getByLabelText("已采用音频试听");
    Object.defineProperty(decoded, "duration", { value: 1.5 });
    fireEvent.loadedMetadata(decoded);
    fireEvent.click(screen.getByRole("button", { name: "用作当前片段音轨" }));
    expect(screen.getByLabelText("片段 1 配音试听")).toHaveAttribute(
      "src",
      decoded.getAttribute("src"),
    );
    expect(writes).toHaveLength(0);
    fireEvent.click(screen.getByTestId("save-edit-timeline"));
    const source = (media: string, reference: string) => ({
      kind: "asset_version",
      asset_id: `asset-${media}`,
      asset_version_id: `version-${media}`,
      asset_version_reference_id: reference,
    });
    await waitFor(() =>
      expect(writes).toEqual([
        {
          expected_session_version: 1,
          timeline: {
            schema_version: 2,
            metadata: {},
            clips: [
              {
                id: expect.any(String),
                order: 1,
                duration_seconds: 2,
                source_in_seconds: 0,
                source_out_seconds: null,
                source: source("image", "still-b"),
                audio_source: source("audio", "voice"),
                audio_id: null,
                muted: false,
              },
            ],
          },
        },
      ]),
    );
    // Heaviest interaction chain in this file (three picker rounds); on a
    // loaded verification host it legitimately needs more than the 15s
    // default, and a mid-test kill also poisons the following tests.
  }, 90_000);

  it.each(["append", "replace", "audio", "image"] as const)(
    "selects linked public media in the draft before Save (%s)",
    async (action) => {
      const image = action === "image";
      const video = action !== "audio" && !image;
      const old = {
        ...DEFAULT_SESSION_TIMELINE.clips[1],
        order: 1,
        source_in_seconds: 1,
        source_out_seconds: 5,
        audio_volume: 0.6,
      };
      const initial = {
        metadata: { music_artifact_id: "bgm", music_volume: 0.7 },
        clips: action === "append" || image ? [] : [old],
      };
      const writes: unknown[] = [];
      mockEditingFetch((input, init) => {
        const url = String(input);
        if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(persistedSession(initial));
        if (url.endsWith("/auth/csrf")) return json({ csrf_token: "test" });
        if (url.includes("/public-asset-links?"))
          return json({
            items: [{ id: "link", publication_id: "pub", availability: "available", version: 2 }],
            next_offset: null,
          });
        if (url.endsWith("/public-assets/pub"))
          return json({
            id: "pub",
            safe_name: "灯会素材",
            usable: true,
            items: [
              {
                id: "media",
                media_kind: image ? "image" : video ? "video" : "audio",
                preview_available: true,
              },
            ],
          });
        if (init?.method === "PATCH") {
          const patch = JSON.parse(String(init.body));
          writes.push(patch);
          return json(persistedSession(patch.timeline, 2));
        }
        return json({});
      });
      renderPersistedSession();
      fireEvent.click(await screen.findByText("选用公共素材"));
      // The linked publication is fetched after the picker opens; on a loaded
      // verification host that second round trip can exceed the default margin.
      fireEvent.click(
        await screen.findByRole(
          "button",
          { name: image ? "预览图片" : video ? "预览视频" : "试听音频" },
          { timeout: 20_000 },
        ),
      );
      const media = image
        ? screen.getByAltText("公共图片预览")
        : screen.getByLabelText(video ? "公共视频预览" : "公共音频试听");
      expect(media.getAttribute("src")).toContain(
        `/projects/${PROJECT_ID}/public-asset-links/link/items/media/content`,
      );
      const apply = screen.getByRole("button", {
        name:
          action === "audio"
            ? "用作当前片段音轨"
            : action === "replace"
              ? "替换当前片段画面"
              : "添加为新片段",
      });
      expect(apply).toBeDisabled();
      if (image) {
        fireEvent.load(media);
        expect(apply).toBeDisabled();
        fireEvent.change(screen.getByLabelText("图片停留时长（秒）"), {
          target: { value: "2.5" },
        });
      } else {
        Object.defineProperty(media, "duration", { value: 2.5 });
        fireEvent.loadedMetadata(media);
      }
      if (action === "replace") {
        expect(apply).toBeDisabled();
        fireEvent.click(screen.getByRole("checkbox", { name: /原裁切超出/ }));
      }
      expect(screen.getByTestId("save-edit-timeline")).toBeDisabled();
      fireEvent.click(apply);
      expect(writes).toHaveLength(0);
      if (action === "audio")
        expect(screen.getByLabelText("镜头 1 配音试听")).toHaveAttribute(
          "src",
          media.getAttribute("src"),
        );
      if (image) {
        expect(screen.getByAltText("片段 1 原始图片预览")).toHaveAttribute(
          "src",
          media.getAttribute("src"),
        );
        expect(screen.queryByLabelText("片段 1 入点")).not.toBeInTheDocument();
      }
      fireEvent.click(screen.getByTestId("save-edit-timeline"));
      const source = {
        kind: "public_material",
        publication_id: "pub",
        publication_item_id: "media",
        public_asset_link_id: "link",
      };
      const clip =
        action === "append" || image
          ? { id: expect.any(String), order: 1, duration_seconds: 2.5, source }
          : action === "replace"
            ? { ...old, source, source_in_seconds: 0, source_out_seconds: 2.5 }
            : { ...old, audio_id: null, muted: false, audio_source: source };
      await waitFor(() =>
        expect(writes).toEqual([
          {
            expected_session_version: 1,
            timeline: { schema_version: 2, metadata: initial.metadata, clips: [clip] },
          },
        ]),
      );
    },
    60_000,
  );

  it("loads the real manifest GET and renders project, scene, shot, and storage lineage", async () => {
    const calls: Array<{ method: string; url: string }> = [];
    mockEditingFetch((input, init) => {
      calls.push({ method: init?.method ?? "GET", url: String(input) });
      return json(manifest([formalClip("artifact-formal")], [shot(SHOT_ID, "artifact-formal")]));
    });

    renderWorkspace();

    const clip = await screen.findByTestId("editing-clip");
    expect(
      within(clip)
        .getAllByRole("cell", { hidden: true })
        .map((cell) => cell.textContent),
    ).toEqual(["正式视频", "片段 1 · 镜头 #1", "0–3 秒", "正式素材已交付"]);
    expect(clip).toHaveTextContent("正式素材已交付");
    expect(clip).not.toHaveTextContent(SCENE_ID);
    expect(clip).not.toHaveTextContent(SHOT_ID);
    expect(clip).not.toHaveTextContent("artifact-formal");
    expect(
      screen.getByText("选择已有剪辑，或用正式镜头和已采用的素材创建时间线。"),
    ).toBeInTheDocument();
    expect(calls).toEqual([{ method: "GET", url: "/api/v1/projects/project-1/opencut-manifest" }]);
    expect(screen.getByTestId("editing-read-only")).toHaveTextContent("只读");
    expect(screen.getByTestId("create-edit-session")).toBeEnabled();
  });

  it("creates a persisted session only after an explicit click and sends no production input", async () => {
    const calls: Array<{ method: string; url: string; body?: Record<string, unknown> }> = [];
    mockEditingFetch((input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      const body = init?.body
        ? (JSON.parse(String(init.body)) as Record<string, unknown>)
        : undefined;
      calls.push({ method, url, body });
      if (url.endsWith("/opencut-manifest")) {
        return json(manifest([formalClip("artifact-formal")], [shot(SHOT_ID, "artifact-formal")]));
      }
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-create" });
      if (url.endsWith("/edit-sessions")) return json(persistedSession(), 201);
      return json({});
    });
    const onSessionCreated = vi.fn();
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    render(
      <QueryClientProvider client={queryClient}>
        <EditingWorkspace projectId={PROJECT_ID} onSessionCreated={onSessionCreated} />
      </QueryClientProvider>,
    );
    await waitFor(() => expect(screen.getByTestId("create-edit-session")).toBeEnabled());
    fireEvent.click(screen.getByTestId("create-edit-session"));

    await waitFor(() => expect(onSessionCreated).toHaveBeenCalledWith(SESSION_ID));
    const createRequest = calls.find((call) => call.url.endsWith("/edit-sessions"));
    expect(createRequest?.method).toBe("POST");
    expect(createRequest?.body).toEqual({});
    expect(calls.filter((call) => call.url.includes("/shots/")).length).toBe(0);
    expect(
      calls.some(
        (call) => call.url.includes("/artifacts/") || call.url.includes("production_lineage"),
      ),
    ).toBe(false);
  });

  it("loads the exact persisted session and keeps lineage visibly read-only", async () => {
    const calls: string[] = [];
    mockEditingFetch((input) => {
      const url = String(input);
      calls.push(url);
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(persistedSession());
      return json({});
    });
    renderPersistedSession();

    expect(await screen.findByTestId("edit-session-facts")).toHaveTextContent("Director Cut");
    expect(screen.getByTestId("editing-workspace")).toHaveAttribute("data-session-id", SESSION_ID);
    expect(screen.getByTestId("edit-session-lineage")).toHaveTextContent("lineage_readonly");
    expect(screen.getAllByTestId("edit-session-clip")).toHaveLength(2);
    expect(calls).toEqual([
      `/api/v1/projects/${PROJECT_ID}/edit-sessions/${SESSION_ID}`,
      `/api/v1/projects/${PROJECT_ID}/opencut-manifest`,
    ]);
  });

  it("keeps raw identifiers out of the creative surface", async () => {
    // The plan forbids ordinary creative UI from showing interface/database
    // fields, hashes or internal ids; they belong in a marked read-only
    // diagnostics block that is collapsed by default.
    mockEditingFetch((input) => {
      const url = String(input);
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(persistedSession());
      if (url.endsWith("/assets")) return json([]);
      return json({});
    });
    renderPersistedSession();
    await screen.findByTestId("edit-session-facts");

    const facts = screen.getByTestId("edit-session-facts");
    // Raw lineage fields stay inside the collapsed diagnostics block: the
    // default-visible part of the panel carries no interface/database names.
    const diagnostics = screen.getByTestId("edit-session-diagnostics");
    const visible = (facts.textContent ?? "").replace(diagnostics.textContent ?? "", "");
    expect(visible).not.toMatch(/\b(artifact_id|shot_id|scene_id|episode_id)\b/);
    expect(visible).not.toContain("artifact-formal");
    // The identifiers are still available, just inside the diagnostics block.
    expect(
      within(screen.getByTestId("edit-session-diagnostics")).getByText(SESSION_ID),
    ).toBeInTheDocument();

    // Clip audio is chosen by name, not by pasting an Artifact id.
    const audioControl = screen.getByTestId("clip-audio-0");
    expect(audioControl).toHaveClass("ant-select");
    expect(within(audioControl as HTMLElement).getByText("沿用镜头对白")).toBeInTheDocument();
    expect(screen.getByTestId("clip-diagnostics-0")).not.toHaveAttribute("open");
  });

  it("edits only local clip order/duration until an explicit save", async () => {
    const calls: Array<{ method: string; url: string; body?: Record<string, unknown> }> = [];
    mockEditingFetch((input, init) => {
      const url = String(input);
      calls.push({ method: init?.method ?? "GET", url });
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(persistedSession());
      return json({});
    });
    renderPersistedSession();
    await screen.findByTestId("edit-session-editor");

    fireEvent.change(screen.getByLabelText("镜头 1 时长"), { target: { value: "2.25" } });
    fireEvent.click(screen.getByTestId("move-clip-down-0"));
    expect(screen.getByTestId("edit-session-dirty")).toHaveTextContent("未保存");
    expect(screen.getByDisplayValue("2.25")).toBeInTheDocument();
    expect(calls).toHaveLength(2);
    expect(calls[0].url).toContain(`/edit-sessions/${SESSION_ID}`);
    expect(calls.every((call) => call.method === "GET")).toBe(true);
    expect(screen.getByTestId("save-edit-timeline")).toBeEnabled();
  });

  it("shows the existing voice fit in the ordinary editor and writes only on its normal Save", async () => {
    const mutations: Array<{ method: string; url: string; body: Record<string, unknown> }> = [];
    const first = {
      ...DEFAULT_SESSION_TIMELINE.clips[0],
      audio_id: "existing-narration",
    };
    const timeline = {
      ...DEFAULT_SESSION_TIMELINE,
      clips: [first, DEFAULT_SESSION_TIMELINE.clips[1]],
    };
    const session = persistedSession(timeline);
    mockEditingFetch((input, init) => {
      const url = String(input);
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(session);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-voice-fit" });
      if (init?.method === "POST" || init?.method === "PATCH")
        mutations.push({ method: init.method, url, body: JSON.parse(String(init.body)) });
      if (url.endsWith("/preview-plan?voice_fit_clip_id=clip-1")) {
        return json({
          edit_session_id: SESSION_ID,
          baseline_version: 1,
          draft_fingerprint: "exact-existing-voice-and-video",
          duration_ms: 7000,
          unsupported: [],
          clips: timeline.clips.map((clip, i) => ({
            clip_id: clip.id,
            video_artifact_id: clip.artifact_id,
            visual_media_kind: "video",
            start_ms: i ? 3000 : 0,
            end_ms: i ? 7000 : 3000,
            source_in_ms: 0,
            source_out_ms: clip.duration_seconds * 1000,
            duration_ms: clip.duration_seconds * 1000,
            subtitle_text: clip.subtitle,
            audio_artifact_id: clip.audio_id,
            audio_state: "available",
            audio_volume: 1,
          })),
          voice_fit: {
            clip_id: "clip-1",
            status: "extend",
            current_duration_ms: 3000,
            voice_duration_ms: 3800,
            picture_duration_ms: 5000,
            visual_media_kind: "video",
            later_clips: 1,
          },
        });
      }
      if (url.endsWith("/timeline")) {
        const saved = {
          ...timeline,
          clips: [{ ...first, duration_seconds: 3.8, source_out_seconds: 3.8 }, timeline.clips[1]],
        };
        return json(persistedSession(saved, 2));
      }
      return json({});
    });
    renderPersistedSession();

    fireEvent.click(await screen.findByRole("button", { name: "核对本段配音与画面时长" }));
    expect(await screen.findByText(/当前画面 3 秒，已选音轨 3.8 秒/)).toBeInTheDocument();
    expect(screen.getByTestId("save-edit-timeline")).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "仅调整到剪辑草稿" }));
    expect(screen.getByTestId("edit-session-dirty")).toHaveTextContent("未保存");
    expect(mutations).toHaveLength(1);
    expect(mutations[0]).toMatchObject({
      method: "POST",
      url: expect.stringContaining("/preview-plan?voice_fit_clip_id=clip-1"),
    });
    fireEvent.click(screen.getByTestId("save-edit-timeline"));
    await waitFor(() => expect(mutations).toHaveLength(2));
    await waitFor(() => expect(screen.getByTestId("save-edit-timeline")).toBeDisabled());
    expect(mutations[1]).toMatchObject({
      method: "PATCH",
      url: expect.stringContaining("/timeline"),
      body: {
        expected_session_version: 1,
        timeline: {
          clips: [{ ...first, duration_seconds: 3.8, source_out_seconds: 3.8 }, timeline.clips[1]],
        },
      },
    });
  });

  it("explicitly keeps the selected private video's own audio, not a second voice", async () => {
    const calls: Array<{ method: string; url: string; body?: unknown }> = [];
    const source = {
      kind: "asset_version",
      asset_id: "local-video",
      asset_version_id: "saved-version",
      asset_version_reference_id: "adopted-member",
    };
    const clip = {
      id: "clip-1",
      order: 1,
      duration_seconds: 3,
      subtitle: "Hello",
      source,
      audio_id: "existing-voice",
      selection_snapshot: {
        media_kind: "video",
        artifact_id: "saved-picture-id",
        artifact_hash: "a".repeat(64),
        identity: source,
      },
    };
    const initial = { schema_version: 2, clips: [clip], metadata: {} };
    const withOriginal = { ...clip, audio_id: null, muted: false, retain_source_audio: true };
    mockEditingFetch((input, init) => {
      const url = String(input);
      calls.push({
        method: init?.method ?? "GET",
        url,
        body: init?.body ? JSON.parse(String(init.body)) : undefined,
      });
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(persistedSession(initial));
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-save-source-audio" });
      if (url.endsWith("/timeline"))
        return json(persistedSession({ ...initial, clips: [withOriginal] }, 2));
      return json({});
    });
    renderPersistedSession();
    const audio = await screen.findByTestId("clip-audio-0");
    await selectValue(audio, "__source_audio__");
    expectSelectValue(audio, "__source_audio__");
    expect(screen.getByTestId("edit-session-dirty")).toHaveTextContent("未保存");
    expect(calls.every((call) => call.method === "GET")).toBe(true);
    fireEvent.click(screen.getByTestId("save-edit-timeline"));
    await waitFor(() =>
      expect(calls.find((call) => call.method === "PATCH")?.body).toEqual({
        expected_session_version: 1,
        timeline: { ...initial, clips: [withOriginal] },
      }),
    );
    await waitFor(() => expect(screen.getByTestId("save-edit-timeline")).toBeDisabled());
    fireEvent.click(screen.getByRole("checkbox", { name: "静音原声" }));
    expectSelectValue(audio, "__muted__");
    expect(screen.getByTestId("edit-session-dirty")).toHaveTextContent("未保存");
    expect(calls.filter((call) => call.method === "PATCH")).toHaveLength(1);
  });

  it("saves only clips and metadata, then resets clean baseline from server response", async () => {
    const calls: Array<{ method: string; url: string; body?: Record<string, unknown> }> = [];
    const serverResponse = persistedSession({
      clips: [
        {
          ...DEFAULT_SESSION_TIMELINE.clips[0],
          duration_seconds: 2.25,
          order: 2,
        },
        {
          ...DEFAULT_SESSION_TIMELINE.clips[1],
          order: 1,
        },
      ],
      metadata: { auto_built: true, edited: true },
    });
    mockEditingFetch((input, init) => {
      const url = String(input);
      const body = init?.body
        ? (JSON.parse(String(init.body)) as Record<string, unknown>)
        : undefined;
      calls.push({ method: init?.method ?? "GET", url, body });
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(persistedSession());
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-save" });
      if (url.endsWith(`/edit-sessions/${SESSION_ID}/timeline`)) return json(serverResponse);
      return json({});
    });
    renderPersistedSession();
    await screen.findByTestId("edit-session-editor");
    fireEvent.change(screen.getByLabelText("镜头 1 时长"), { target: { value: "2.25" } });
    fireEvent.click(screen.getByTestId("save-edit-timeline"));

    await waitFor(() => expect(screen.getByTestId("save-edit-timeline")).toBeDisabled());
    const patch = calls.find((call) => call.url.endsWith("/timeline"));
    expect(patch?.method).toBe("PATCH");
    expect(patch?.body).toEqual({
      expected_session_version: 1,
      timeline: {
        clips: [
          {
            id: "clip-1",
            episode_id: "episode-1",
            scene_id: SCENE_ID,
            shot_id: SHOT_ID,
            artifact_id: "artifact-formal",
            order: 1,
            duration_seconds: 2.25,
            subtitle: "Hello",
            audio_id: null,
            transition: null,
          },
          {
            id: "clip-2",
            episode_id: "episode-1",
            scene_id: SCENE_ID,
            shot_id: "shot-2",
            artifact_id: "artifact-formal-2",
            order: 2,
            duration_seconds: 4,
            subtitle: "World",
            audio_id: "audio-2",
            transition: { kind: "cut" },
          },
        ],
        metadata: { auto_built: true },
      },
    });
    expect(patch?.body).not.toHaveProperty("production_lineage");
    expect(screen.queryByTestId("edit-session-dirty")).not.toBeInTheDocument();
    expect(screen.getByText(/时间线已保存/)).toBeInTheDocument();
  });

  it("reopens the exact session from the server instead of merging a fresh manifest", async () => {
    const calls: string[] = [];
    mockEditingFetch((input) => {
      const url = String(input);
      calls.push(url);
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) {
        return json(
          persistedSession({
            clips: [{ ...DEFAULT_SESSION_TIMELINE.clips[1], duration_seconds: 1.75 }],
            metadata: { edited: true },
          }),
        );
      }
      if (url.endsWith("/opencut-manifest")) {
        return json(
          manifest([formalClip("new-manifest-artifact")], [shot(SHOT_ID, "new-manifest-artifact")]),
        );
      }
      return json({});
    });
    renderPersistedSession();
    expect(await screen.findByDisplayValue("1.75")).toBeInTheDocument();
    expect(calls.some((url) => url.endsWith("/opencut-manifest"))).toBe(true);
    expect(screen.getByLabelText("片段 1 原始视频预览")).toHaveAttribute(
      "src",
      `/api/v1/projects/${PROJECT_ID}/artifacts/artifact-formal-2/content`,
    );
    expect(screen.getByTestId("save-edit-timeline")).toBeDisabled();
    expect(screen.getByTestId("edit-session-lineage")).toHaveTextContent("lineage_readonly");
  });

  it("exports the persisted session by exact id and displays only manifest summary", async () => {
    const calls: Array<{ method: string; url: string }> = [];
    mockEditingFetch((input, init) => {
      const url = String(input);
      calls.push({ method: init?.method ?? "GET", url });
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(persistedSession());
      if (url.endsWith(`/edit-sessions/${SESSION_ID}/export`)) {
        return json({
          session_id: SESSION_ID,
          format: "dramaforge-edit-v1",
          clip_count: 2,
          duration_seconds: 7.5,
          clips: DEFAULT_SESSION_TIMELINE.clips,
          production_lineage: persistedSession().production_lineage,
        });
      }
      return json({});
    });
    renderPersistedSession();
    await screen.findByTestId("edit-session-editor");
    fireEvent.click(screen.getByTestId("export-edit-session"));
    const exportPanel = await screen.findByTestId("edit-session-export");
    expect(exportPanel).toHaveTextContent("dramaforge-edit-v1");
    expect(exportPanel).toHaveTextContent("7.5");
    expect(exportPanel).toHaveTextContent("2");
    expect(within(exportPanel).queryByText("artifact-formal")).not.toBeInTheDocument();
    expect(calls).toEqual([
      { method: "GET", url: `/api/v1/projects/${PROJECT_ID}/edit-sessions/${SESSION_ID}` },
      { method: "GET", url: `/api/v1/projects/${PROJECT_ID}/opencut-manifest` },
      { method: "GET", url: `/api/v1/projects/${PROJECT_ID}/edit-sessions/${SESSION_ID}/export` },
    ]);
  });

  it("keeps a dirty draft after save failure and shows the real server error", async () => {
    mockEditingFetch((input) => {
      const url = String(input);
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(persistedSession());
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-save" });
      if (url.endsWith(`/edit-sessions/${SESSION_ID}/timeline`)) {
        return json(
          { detail: "timeline save rejected by server", code: "EDIT_TIMELINE_INVALID" },
          422,
        );
      }
      return json({});
    });
    renderPersistedSession();
    await screen.findByTestId("edit-session-editor");
    fireEvent.change(screen.getByLabelText("镜头 1 时长"), { target: { value: "2.25" } });
    fireEvent.click(screen.getByTestId("save-edit-timeline"));
    expect(await screen.findByRole("alert")).toHaveTextContent("timeline save rejected by server");
    expect(screen.getByTestId("edit-session-dirty")).toBeInTheDocument();
    expect(screen.getByDisplayValue("2.25")).toBeInTheDocument();
  });

  it("keeps the local draft and explains how to recover from a stale save conflict", async () => {
    mockEditingFetch((input) => {
      const url = String(input);
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(persistedSession());
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-stale" });
      if (url.endsWith(`/edit-sessions/${SESSION_ID}/timeline`)) {
        return json(
          {
            detail: "edit session version conflict",
            code: "CONFLICT",
            details: { expected_session_version: 1, actual_session_version: 2 },
          },
          409,
        );
      }
      return json({});
    });
    renderPersistedSession();
    await screen.findByTestId("edit-session-editor");
    fireEvent.change(screen.getByLabelText("镜头 1 时长"), { target: { value: "2.25" } });
    fireEvent.click(screen.getByTestId("save-edit-timeline"));

    expect(await screen.findByRole("alert")).toHaveTextContent("本地未保存草稿已保留");
    expect(screen.getByRole("alert")).toHaveTextContent("重新加载后手动合并");
    expect(screen.getByTestId("edit-session-dirty")).toBeInTheDocument();
    expect(screen.getByDisplayValue("2.25")).toBeInTheDocument();
  });

  it("requests a proposal with the current session version and keeps it separate from timeline save", async () => {
    const calls: Array<{ method: string; url: string; body?: Record<string, unknown> }> = [];
    mockEditingFetch((input, init) => {
      const url = String(input);
      const body = init?.body
        ? (JSON.parse(String(init.body)) as Record<string, unknown>)
        : undefined;
      calls.push({ method: init?.method ?? "GET", url, body });
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(persistedSession());
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-suggestion" });
      if (url.endsWith("/director-suggestion")) return json(editingSuggestion());
      return json({});
    });
    renderPersistedSession();
    await screen.findByTestId("edit-session-editor");
    fillDirectorDraft("让开场更快进入冲突");
    fireEvent.click(screen.getByTestId("request-editing-director-suggestion"));

    const preview = await screen.findByTestId("editing-suggestion-preview");
    expect(preview).toHaveAttribute("data-proposal-id", "proposal-1");
    expect(preview).toHaveAttribute("data-item-id", "proposal-item-1");
    expect(screen.getByTestId("editing-suggestion-proposal-id")).toHaveTextContent("proposal-1");
    expect(screen.getByTestId("editing-suggestion-item-id")).toHaveTextContent("proposal-item-1");
    expect(screen.getByTestId("editing-suggestion-base-version")).toHaveTextContent("v1");
    expect(screen.getByTestId("editing-suggestion-model-evidence")).toHaveTextContent(
      "upstream/editor-v1",
    );
    expect(screen.getByTestId("editing-suggestion-model-evidence")).toHaveTextContent("88888888");
    expect(screen.getAllByTestId("editing-suggestion-operation")).toHaveLength(2);
    expect(screen.getByTestId("editing-suggestion-operations")).toHaveTextContent("调整片段顺序");
    expect(screen.getByTestId("editing-suggestion-operations")).toHaveTextContent("调整片段时长");
    expect(screen.getByTestId("editing-suggestion-rationale")).toHaveTextContent(
      "让开场更快进入冲突",
    );
    expect(screen.getByTestId("editing-suggestion-benefit")).toHaveTextContent("节奏更紧凑");
    expect(screen.getByTestId("editing-suggestion-cost")).toHaveTextContent("重新确认停顿");
    expect(screen.getByTestId("editing-suggestion-risk")).toHaveTextContent("对白衔接");
    expect(screen.getByTestId("editing-suggestion-impact")).toHaveTextContent("当前 EditSession");
    expect(screen.getByTestId("editing-suggestion-pending-status")).toHaveTextContent("待确认");
    expect(screen.getAllByTestId("edit-session-clip")).toHaveLength(2);
    expect(screen.getByTestId("save-edit-timeline")).toBeDisabled();

    const request = calls.find((call) => call.url.endsWith("/director-suggestion"));
    expect(request?.method).toBe("POST");
    expect(request?.url).toBe(
      `/api/v1/projects/${PROJECT_ID}/edit-sessions/${SESSION_ID}/director-suggestion`,
    );
    expect(request?.body).toEqual({
      expected_session_version: 1,
      user_instruction: "让开场更快进入冲突",
      request_key: expect.stringMatching(/^editing-suggestion:[0-9a-f-]{36}$/),
    });
    expect(request?.body).not.toHaveProperty("project_id");
    expect(request?.body).not.toHaveProperty("session_id");
    expect(calls.some((call) => call.url.endsWith("/timeline"))).toBe(false);
  });

  it("applies the whole editing suggestion to the local draft and saves it explicitly", async () => {
    let patchBody: Record<string, unknown> | undefined;
    const appliedTimeline = {
      clips: [
        { ...DEFAULT_SESSION_TIMELINE.clips[1], order: 1 },
        { ...DEFAULT_SESSION_TIMELINE.clips[0], order: 2, duration_seconds: 2.5 },
      ],
      metadata: { auto_built: true, director_suggestion_applied: 1 },
    };
    mockEditingFetch((input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`) && method === "GET") {
        return json(persistedSession());
      }
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-apply" });
      if (url.endsWith("/director-suggestion")) return json(editingSuggestion());
      if (url.endsWith(`/edit-sessions/${SESSION_ID}/timeline`) && method === "PATCH") {
        patchBody = JSON.parse(String(init?.body)) as Record<string, unknown>;
        return json(persistedSession(appliedTimeline, 2));
      }
      return json({});
    });

    renderPersistedSession();
    await screen.findByTestId("edit-session-editor");
    fillDirectorDraft("让开场更快进入冲突");
    fireEvent.click(screen.getByTestId("request-editing-director-suggestion"));
    await screen.findByTestId("editing-suggestion-preview");
    fireEvent.click(screen.getByTestId("editing-suggestion-apply-all"));

    expect(await screen.findByTestId("edit-session-dirty")).toBeInTheDocument();
    expect(screen.getByTestId("save-edit-timeline")).toBeEnabled();
    fireEvent.click(screen.getByTestId("save-edit-timeline"));
    expect(await screen.findByText(/时间线已保存。/)).toBeInTheDocument();
    expect(screen.queryByTestId("editing-suggestion-preview")).not.toBeInTheDocument();

    const clips = (patchBody?.timeline as { clips: Array<Record<string, unknown>> })?.clips;
    expect(clips?.map((clip) => clip.id)).toEqual(["clip-2", "clip-1"]);
    expect(clips?.[1]).toMatchObject({ id: "clip-1", duration_seconds: 2.5 });
    expect(patchBody?.expected_session_version).toBe(1);
    expect(patchBody).not.toHaveProperty("production_lineage");
  });

  it("applies a subtitle suggestion only to the draft and persists it without media generation", async () => {
    let patchBody: Record<string, unknown> | undefined;
    const calls: string[] = [];
    mockEditingFetch((input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      calls.push(`${method} ${url}`);
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`) && method === "GET") {
        return json(persistedSession());
      }
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-subtitle" });
      if (url.endsWith("/director-suggestion")) return json(editingSuggestion(1, true));
      if (url.endsWith("/timeline") && method === "PATCH") {
        patchBody = init?.body
          ? (JSON.parse(String(init.body)) as Record<string, unknown>)
          : undefined;
        const timeline = (patchBody?.timeline ?? {}) as Record<string, unknown>;
        return json(persistedSession(timeline, 2));
      }
      return json({});
    });
    renderPersistedSession();
    await screen.findByTestId("edit-session-editor");
    fillDirectorDraft("把第一段字幕拆成两个节拍");
    fireEvent.click(screen.getByTestId("request-editing-director-suggestion"));
    await screen.findByTestId("editing-suggestion-preview");
    expect(screen.getAllByTestId("editing-suggestion-operation")).toHaveLength(3);
    expect(screen.getByTestId("editing-suggestion-operations")).toHaveTextContent("修改字幕");
    fireEvent.click(screen.getByTestId("editing-suggestion-apply-all"));
    expect(screen.getByTestId("clip-subtitle-1")).toHaveValue("停一下。\n再回答。");
    expect(screen.getByTestId("edit-session-dirty")).toBeInTheDocument();
    expect(calls.some((call) => /executions|generations|repair/.test(call))).toBe(false);
    fireEvent.click(screen.getByTestId("save-edit-timeline"));
    await waitFor(() => expect(patchBody).toBeDefined());
    const timeline = patchBody?.timeline as { clips: Array<Record<string, unknown>> };
    expect(timeline.clips[1].subtitle).toBe("停一下。\n再回答。");
    expect(calls.some((call) => /executions|generations|repair/.test(call))).toBe(false);
  });

  it("partially applies only selected operations and rejects the rest", async () => {
    let patchBody: Record<string, unknown> | undefined;
    mockEditingFetch((input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`) && method === "GET") {
        return json(persistedSession());
      }
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-partial" });
      if (url.endsWith("/director-suggestion")) return json(editingSuggestion());
      if (url.endsWith(`/edit-sessions/${SESSION_ID}/timeline`) && method === "PATCH") {
        patchBody = JSON.parse(String(init?.body)) as Record<string, unknown>;
        return json(persistedSession({ clips: DEFAULT_SESSION_TIMELINE.clips, metadata: {} }, 2));
      }
      return json({});
    });

    renderPersistedSession();
    await screen.findByTestId("edit-session-editor");
    fillDirectorDraft("只调整第一段停顿");
    fireEvent.click(screen.getByTestId("request-editing-director-suggestion"));
    await screen.findByTestId("editing-suggestion-preview");

    fireEvent.click(screen.getByTestId("editing-suggestion-op-select-1"));
    fireEvent.click(screen.getByTestId("editing-suggestion-apply-selected"));
    expect(await screen.findByTestId("edit-session-dirty")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("save-edit-timeline"));
    await screen.findByText(/时间线已保存。/);

    const clips = (patchBody?.timeline as { clips: Array<Record<string, unknown>> })?.clips;
    expect(clips?.map((clip) => clip.id)).toEqual(["clip-1", "clip-2"]);
    expect(clips?.[0]).toMatchObject({ id: "clip-1", duration_seconds: 2.5 });
    expect(clips?.[1]).toMatchObject({ id: "clip-2", duration_seconds: 4 });
  });

  it("rejects the editing suggestion preview without a timeline mutation", async () => {
    const calls: string[] = [];
    mockEditingFetch((input) => {
      const url = String(input);
      calls.push(url);
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(persistedSession());
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-reject" });
      if (url.endsWith("/director-suggestion")) return json(editingSuggestion());
      if (url.endsWith("/reject"))
        return json({ proposal_id: editingSuggestion().proposal_id, status: "rejected" });
      return json({});
    });

    renderPersistedSession();
    await screen.findByTestId("edit-session-editor");
    fillDirectorDraft("调整节奏");
    fireEvent.click(screen.getByTestId("request-editing-director-suggestion"));
    await screen.findByTestId("editing-suggestion-preview");
    fireEvent.click(screen.getByTestId("editing-suggestion-reject"));

    await waitFor(() =>
      expect(screen.queryByTestId("editing-suggestion-preview")).not.toBeInTheDocument(),
    );
    expect(screen.queryByTestId("edit-session-dirty")).not.toBeInTheDocument();
    expect(
      screen.getByText("已持久拒绝当前剪辑建议，刷新后不会重新提交该分支。"),
    ).toBeInTheDocument();
    expect(calls.some((url) => url.endsWith("/reject"))).toBe(true);
    expect(calls.some((url) => url.endsWith("/timeline"))).toBe(false);
  });

  it("retains the editing preview when durable rejection fails", async () => {
    mockEditingFetch((input) => {
      const url = String(input);
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(persistedSession());
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-reject" });
      if (url.endsWith("/director-suggestion")) return json(editingSuggestion());
      if (url.endsWith("/reject")) return json({ detail: "rejection unavailable" }, 503);
      return json({});
    });
    renderPersistedSession();
    await screen.findByTestId("edit-session-editor");
    fillDirectorDraft("调整节奏");
    fireEvent.click(screen.getByTestId("request-editing-director-suggestion"));
    await screen.findByTestId("editing-suggestion-preview");
    fireEvent.click(screen.getByTestId("editing-suggestion-reject"));
    expect(await screen.findByTestId("editing-suggestion-error")).toHaveTextContent(
      "rejection unavailable",
    );
    expect(screen.getByTestId("editing-suggestion-preview")).toBeInTheDocument();
    expect(screen.queryByTestId("edit-session-dirty")).not.toBeInTheDocument();
  });

  it("ignores a late rejection acknowledgement after the session version changes", async () => {
    let resolveReject!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => {
      resolveReject = resolve;
    });
    mockEditingFetch((input) => {
      const url = String(input);
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(persistedSession());
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-reject" });
      if (url.endsWith("/director-suggestion")) return json(editingSuggestion());
      if (url.endsWith("/reject")) return pending;
      return json({});
    });
    const client = renderPersistedSession();
    await screen.findByTestId("edit-session-editor");
    fillDirectorDraft("调整节奏");
    fireEvent.click(screen.getByTestId("request-editing-director-suggestion"));
    await screen.findByTestId("editing-suggestion-preview");
    fireEvent.click(screen.getByTestId("editing-suggestion-reject"));
    await waitFor(() => expect(screen.getByTestId("editing-suggestion-reject")).toBeDisabled());
    expect(screen.getByTestId("editing-suggestion-apply-all")).toBeDisabled();
    client.setQueryData(
      queryKeys.editing.session(PROJECT_ID, SESSION_ID),
      persistedSession(DEFAULT_SESSION_TIMELINE, 2),
    );
    await screen.findByTestId("editing-suggestion-stale");
    resolveReject(await json({ proposal_id: editingSuggestion().proposal_id, status: "rejected" }));
    await waitFor(() =>
      expect(screen.getByTestId("editing-suggestion-preview")).toBeInTheDocument(),
    );
    expect(
      screen.queryByText("已持久拒绝当前剪辑建议，刷新后不会重新提交该分支。"),
    ).not.toBeInTheDocument();
  });

  it("exports Final Film from the persisted EditSession timeline with idempotency", async () => {
    const calls: Array<{
      method: string;
      url: string;
      headers: Record<string, string>;
      body?: unknown;
    }> = [];
    mockEditingFetch((input, init) => {
      const url = String(input);
      const headers = (init?.headers ?? {}) as Record<string, string>;
      calls.push({
        method: init?.method ?? "GET",
        url,
        headers,
        body: init?.body ? JSON.parse(String(init.body)) : undefined,
      });
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`) && (init?.method ?? "GET") === "GET") {
        return json(persistedSession());
      }
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-final" });
      if (url.endsWith("/final-film/prepare-preview"))
        return json({
          project_id: PROJECT_ID,
          edit_session_id: SESSION_ID,
          timeline_version: 1,
          preparation_fingerprint: "a".repeat(64),
          blockers: [],
          reuse: [],
          max_external_model_operations: 1,
          operations: [
            {
              operation_key: "voice-1",
              kind: "voice",
              shot_id: "shot-1",
              requires_provider: true,
              model_identity: { model_id: "fixture-voice" },
            },
          ],
        });
      if (url.endsWith("/final-film/prepare-authorizations")) return json(["grant-1"]);
      if (url.endsWith("/final-film/prepare")) {
        return json({
          project_id: PROJECT_ID,
          edit_session_id: SESSION_ID,
          timeline_version: 1,
          shot_ids: ["shot-1", "shot-2"],
          node_run_ids: [],
          preparation_fingerprint: "a".repeat(64),
          status: "queued",
        });
      }
      if (url.endsWith("/final-film/render")) {
        return json({
          project_id: PROJECT_ID,
          edit_session_id: SESSION_ID,
          timeline_version: 1,
          node_run_id: "node-run-final-1",
          attempt_no: 1,
          status: "completed",
          result: {
            ...finalFilmRead(),
            subtitle_artifact_id: "subtitle-final-1",
            subtitle_content_hash: "b".repeat(64),
            subtitle_byte_size: 100,
            subtitle_cue_count: 2,
          },
        });
      }
      return json({});
    });

    const client = renderPersistedSession();
    const invalidation = vi.spyOn(client, "invalidateQueries");
    await screen.findByTestId("edit-session-editor");
    fireEvent.click(screen.getByTestId("export-final-film"));

    const confirm = await screen.findByRole("button", { name: "确认所选操作并导出" });
    expect(confirm).toBeDisabled();
    expect(calls.some((call) => call.url.endsWith("/final-film/prepare"))).toBe(false);
    fireEvent.click(screen.getByRole("checkbox", { name: /fixture-voice/ }));
    fireEvent.click(confirm);
    const result = await screen.findByTestId("final-film-result");
    expect(result).toHaveTextContent("artifact-final-1");
    expect(result).toHaveTextContent("15.233");
    const renderCall = calls.find((call) => call.url.endsWith("/final-film/render"));
    expect(renderCall?.method).toBe("POST");
    expect(renderCall?.body).toEqual({
      edit_session_id: SESSION_ID,
      expected_timeline_version: 1,
      name: "V1 Final Film",
    });
    expect(renderCall?.headers?.["Idempotency-Key"]).toBe(
      `final-${SESSION_ID}-1-${"a".repeat(64)}`,
    );
    expect(screen.getByTestId("final-film-player")).toHaveAttribute(
      "src",
      `/api/v1/projects/${PROJECT_ID}/artifacts/artifact-final-1/content`,
    );
    expect(screen.getByTestId("final-film-download")).toHaveAttribute("download");
    expect(screen.getByTestId("final-film-subtitle-download")).toHaveAttribute(
      "href",
      `/api/v1/projects/${PROJECT_ID}/artifacts/subtitle-final-1/content`,
    );
    expect(screen.getByTestId("final-film-subtitle-download")).toHaveTextContent("2 条");
    expect(invalidation).toHaveBeenCalledWith({
      queryKey: ["edit-final-films", PROJECT_ID, SESSION_ID, 1],
    });
  });

  it("blocks Final Film export while the timeline draft is dirty", async () => {
    const calls: string[] = [];
    mockEditingFetch((input) => {
      const url = String(input);
      calls.push(url);
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(persistedSession());
      return json({});
    });

    renderPersistedSession();
    await screen.findByTestId("edit-session-editor");
    fireEvent.change(screen.getByLabelText("镜头 1 时长"), { target: { value: "2" } });
    expect(screen.getByTestId("final-film-dirty-gate")).toBeInTheDocument();
    expect(screen.getByTestId("export-final-film")).toBeDisabled();
    expect(calls.some((url) => url.endsWith("/final-film/prepare"))).toBe(false);
  });

  it("marks a pending preview stale when the loaded session version changes", async () => {
    mockEditingFetch((input) => {
      const url = String(input);
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(persistedSession());
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-suggestion" });
      if (url.endsWith("/director-suggestion")) return json(editingSuggestion());
      return json({});
    });
    const queryClient = renderPersistedSession();
    await screen.findByTestId("edit-session-editor");
    fillDirectorDraft("调整节奏");
    fireEvent.click(screen.getByTestId("request-editing-director-suggestion"));
    await screen.findByTestId("editing-suggestion-preview");

    queryClient.setQueryData(
      ["edit-session", PROJECT_ID, SESSION_ID],
      persistedSession(DEFAULT_SESSION_TIMELINE, 2),
    );
    expect(await screen.findByTestId("editing-suggestion-stale")).toHaveTextContent("请重新请求");
    expect(screen.getByTestId("editing-suggestion-base-version")).toHaveTextContent("v1");
    expect(screen.getByTestId("edit-session-version")).toHaveTextContent("v2");
    expect(screen.getByTestId("request-editing-director-suggestion")).toBeEnabled();
    expect(screen.queryByTestId("edit-session-dirty")).not.toBeInTheDocument();
  });

  it("routes a production-repair issue to a Repair Proposal without saving the timeline", async () => {
    const calls: Array<{ method: string; url: string; body?: unknown }> = [];
    mockEditingFetch((input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      const body = init?.body ? JSON.parse(String(init.body)) : undefined;
      calls.push({ method, url, body });
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(persistedSession());
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-repair" });
      if (url.endsWith("/director-repair-routing")) return json(repairRouting(false));
      return json({});
    });

    renderPersistedSession();
    await screen.findByTestId("edit-session-editor");
    fillDirectorDraft("这段表演不到位，需要补拍，时间线无法解决。");
    fireEvent.click(screen.getByTestId("request-repair-routing"));

    const result = await screen.findByTestId("editing-repair-routing-result");
    expect(result).toHaveAttribute("data-can-fix", "false");
    expect(result).toHaveAttribute("data-proposal-id", "repair-proposal-1");
    expect(screen.getByTestId("editing-repair-routing-notice")).toHaveTextContent("不会自动执行");
    const request = calls.find((call) => call.url.endsWith("/director-repair-routing"));
    expect(request?.method).toBe("POST");
    expect(request?.body).toEqual({
      expected_session_version: 1,
      user_instruction: "这段表演不到位，需要补拍，时间线无法解决。",
    });
    expect(calls.some((call) => call.url.endsWith("/timeline"))).toBe(false);
  });

  it("keeps the timeline path when the Director says the timeline can fix the issue", async () => {
    mockEditingFetch((input) => {
      const url = String(input);
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(persistedSession());
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-repair-yes" });
      if (url.endsWith("/director-repair-routing")) return json(repairRouting(true));
      return json({});
    });

    renderPersistedSession();
    await screen.findByTestId("edit-session-editor");
    fillDirectorDraft("把停顿放长一点");
    fireEvent.click(screen.getByTestId("request-repair-routing"));

    const result = await screen.findByTestId("editing-repair-routing-result");
    expect(result).toHaveAttribute("data-can-fix", "true");
    expect(screen.getByTestId("editing-repair-routing-reason")).toHaveTextContent(
      "无需生产 Repair",
    );
    expect(screen.queryByTestId("editing-repair-routing-notice")).not.toBeInTheDocument();
  });

  it.each([409, 403, 404, 422])(
    "fails closed on a %s suggestion response without timeline save",
    async (status) => {
      const calls: string[] = [];
      mockEditingFetch((input) => {
        const url = String(input);
        calls.push(url);
        if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(persistedSession());
        if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-suggestion" });
        if (url.endsWith("/director-suggestion")) {
          return json({ detail: `suggestion rejected (${status})` }, status);
        }
        return json({});
      });
      renderPersistedSession();
      await screen.findByTestId("edit-session-editor");
      fillDirectorDraft("请给建议");
      fireEvent.click(screen.getByTestId("request-editing-director-suggestion"));

      expect(await screen.findByTestId("editing-suggestion-error")).toHaveTextContent(
        `suggestion rejected (${status})`,
      );
      expect(screen.queryByTestId("editing-suggestion-preview")).not.toBeInTheDocument();
      expect(calls.some((url) => url.endsWith("/timeline"))).toBe(false);
    },
  );

  it("does not submit an empty or whitespace-only instruction", async () => {
    const calls: string[] = [];
    mockEditingFetch((input) => {
      const url = String(input);
      calls.push(url);
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(persistedSession());
      return json({});
    });
    renderPersistedSession();
    await screen.findByTestId("edit-session-editor");
    fillDirectorDraft("");
    const button = screen.getByTestId("request-editing-director-suggestion");
    fireEvent.click(button);
    expect(screen.getByTestId("editing-suggestion-error")).toHaveTextContent("请先在项目导演");
    fillDirectorDraft("   \n  ");
    fireEvent.click(button);
    expect(calls.some((url) => url.endsWith("/director-suggestion"))).toBe(false);
  });

  it("ignores an in-flight response when the session version changes", async () => {
    let resolveSuggestion!: (response: Response) => void;
    const suggestionResponse = new Promise<Response>((resolve) => {
      resolveSuggestion = resolve;
    });
    mockEditingFetch((input) => {
      const url = String(input);
      if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(persistedSession());
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-suggestion" });
      if (url.endsWith("/director-suggestion")) return suggestionResponse;
      return json({});
    });
    const queryClient = renderPersistedSession();
    await screen.findByTestId("edit-session-editor");
    fillDirectorDraft("调整节奏");
    fireEvent.click(screen.getByTestId("request-editing-director-suggestion"));
    expect(await screen.findByTestId("editing-suggestion-pending")).toBeInTheDocument();

    queryClient.setQueryData(
      ["edit-session", PROJECT_ID, SESSION_ID],
      persistedSession(DEFAULT_SESSION_TIMELINE, 2),
    );
    await waitFor(() => expect(screen.getByTestId("edit-session-version")).toHaveTextContent("v2"));
    resolveSuggestion(await json(editingSuggestion(1)));
    await waitFor(() =>
      expect(screen.queryByTestId("editing-suggestion-pending")).not.toBeInTheDocument(),
    );
    expect(screen.queryByTestId("editing-suggestion-preview")).not.toBeInTheDocument();
    expect(screen.queryByTestId("editing-suggestion-error")).not.toBeInTheDocument();
  });

  it("surfaces an empty project and partial formal-video hand-off", async () => {
    const empty = mockEditingFetch(() => json(manifest([], [])));
    renderWorkspace();
    expect(await screen.findByTestId("editing-empty-project")).toHaveTextContent("暂无镜头");
    expect(screen.getByTestId("editing-no-clips")).toBeInTheDocument();
    expect(empty).toHaveBeenCalledTimes(2);
    expect(empty.mock.calls.map(([url]) => String(url))).toEqual(
      expect.arrayContaining([
        "/api/v1/projects/project-1/edit-sessions",
        "/api/v1/projects/project-1/opencut-manifest",
      ]),
    );

    vi.restoreAllMocks();
    mockEditingFetch(() =>
      json(
        manifest(
          [formalClip("artifact-formal")],
          [shot(SHOT_ID, "artifact-formal"), shot("shot-2")],
        ),
      ),
    );
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    render(
      <QueryClientProvider client={queryClient}>
        <EditingWorkspace projectId={PROJECT_ID} />
      </QueryClientProvider>,
    );
    expect(await screen.findByTestId("editing-partial-state")).toHaveTextContent(
      "1 个镜头尚未确认正式视频",
    );
    expect(screen.getAllByTestId("editing-clip")).toHaveLength(1);
  });

  it("does not render a fake timeline when the manifest API fails", async () => {
    mockEditingFetch(() => json({ detail: "manifest unavailable" }, 503));
    renderWorkspace();

    expect(await screen.findByText(/无法读取剪辑时间线/)).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "正式时间线" })).not.toBeInTheDocument();
    expect(screen.queryByTestId("editing-clip")).not.toBeInTheDocument();
  });

  it("reflects a changed manifest after refetch", async () => {
    let requestCount = 0;
    mockEditingFetch(() => {
      requestCount += 1;
      return json(
        requestCount === 1
          ? manifest(
              [{ ...formalClip("artifact-before"), source_url: null }],
              [shot(SHOT_ID, "artifact-before")],
            )
          : manifest([formalClip("artifact-after")], [shot(SHOT_ID, "artifact-after")]),
      );
    });
    const queryClient = renderWorkspace();
    expect(await screen.findByText("正式素材待交付")).toBeInTheDocument();

    await queryClient.refetchQueries({ queryKey: ["opencut-manifest", PROJECT_ID] });
    await waitFor(() => expect(screen.getByText("正式素材已交付")).toBeInTheDocument());
    expect(screen.queryByText("正式素材待交付")).not.toBeInTheDocument();
    expect(requestCount).toBe(2);
  });
});

it("does not offer an Asset identity where the renderer requires an audio Artifact", async () => {
  vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
    const url = String(input);
    if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(persistedSession());
    if (url.endsWith("/assets"))
      return json([{ id: "asset-not-an-audio-artifact", kind: "audio", name: "声音设定" }]);
    if (url.endsWith("/edit-sessions") || url.endsWith("/final-films")) return json([]);
    return json({});
  });
  renderPersistedSession();
  const control = await screen.findByTestId("clip-audio-0");
  await waitFor(() => expect(screen.getByTestId("edit-session-editor")).toBeInTheDocument());
  expect(within(control).queryByRole("option", { name: "声音设定" })).not.toBeInTheDocument();
  expect(getSelectOption(screen.getByTestId("clip-audio-0"), "沿用镜头对白")).toBeInTheDocument();
});

it("saves chosen audio Artifacts and an explicit mute only through timeline Save", async () => {
  let saved = persistedSession();
  const patches: Array<Record<string, unknown>> = [];
  const requests: string[] = [];
  mockEditingFetch((input, init) => {
    const url = String(input);
    requests.push(url);
    if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(saved);
    if (url.includes("/production-history/artifacts?"))
      return json({
        items: [
          {
            id: "artifact-real-audio",
            object_key: "audio/result.wav",
            content_hash: "h",
            byte_size: 16000,
            mime_type: "audio/wav",
            storage_state: "available",
            duration_seconds: "2.5",
            produced_by_run_id: null,
            width: null,
            height: null,
          },
        ],
        next_cursor: null,
      });
    if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-audio" });
    if (url.endsWith("/timeline")) {
      const body = JSON.parse(String(init?.body));
      patches.push(body);
      saved = persistedSession(body.timeline, saved.version + 1);
      return json(saved);
    }
    return json({});
  });
  renderPersistedSession();
  await screen.findByTestId("edit-session-editor");
  expect(requests.some((url) => url.includes("/production-history/artifacts"))).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "选择镜头 1 配音" }));
  fireEvent.click(await screen.findByRole("button", { name: "使用音频 1" }));
  expectSelectValue(screen.getByTestId("clip-audio-0"), "artifact-real-audio");
  fireEvent.click(screen.getByText("背景音乐（可选）"));
  fireEvent.click(screen.getByRole("button", { name: "选择背景音乐" }));
  fireEvent.click(await screen.findByRole("button", { name: "使用音频 1" }));
  expect(patches).toEqual([]);
  expect(screen.getByTestId("export-final-film")).toBeDisabled();
  fireEvent.click(screen.getByTestId("save-edit-timeline"));
  await waitFor(() => expect(patches).toHaveLength(1));
  expect(patches[0]).toMatchObject({
    expected_session_version: 1,
    timeline: { metadata: { music_artifact_id: "artifact-real-audio" } },
  });
  expect(saved.timeline).toMatchObject({
    clips: [
      expect.objectContaining({ audio_id: "artifact-real-audio", muted: false }),
      expect.objectContaining({ audio_id: "audio-2" }),
    ],
  });
  expect(patches[0]).not.toHaveProperty("production_lineage");
  await waitFor(() => expect(screen.getByTestId("save-edit-timeline")).toBeDisabled());
  await selectValue(screen.getByTestId("clip-audio-0"), "__muted__");
  expect(patches).toHaveLength(1);
  fireEvent.click(screen.getByTestId("save-edit-timeline"));
  await waitFor(() => expect(patches).toHaveLength(2));
  expect(patches[1]).toMatchObject({ expected_session_version: 2 });
  expect(saved.timeline).toMatchObject({
    clips: [
      expect.objectContaining({ audio_id: "", muted: true }),
      expect.objectContaining({ audio_id: "audio-2" }),
    ],
  });
  // This case renders the full editing workspace twice; keep a host-speed margin
  // above the global 15s so a loaded CI host reports a real failure, not a timeout.
}, 60_000);

it("selects the same clip in the visual timeline, source preview and inspector without saving", async () => {
  const writes: string[] = [];
  mockEditingFetch((input, init) => {
    const url = String(input);
    if ((init?.method ?? "GET") !== "GET") writes.push(url);
    if (url.endsWith(`/edit-sessions/${SESSION_ID}`)) return json(persistedSession());
    return json({});
  });
  renderPersistedSession();
  await screen.findByTestId("editing-visual-track");
  expect(screen.getByTestId("editing-track-clip-0")).toHaveAttribute("aria-pressed", "true");
  fireEvent.click(screen.getByTestId("editing-track-clip-1"));
  expect(screen.getByTestId("editing-track-clip-1")).toHaveAttribute("aria-pressed", "true");
  expect(screen.getByTestId("editing-clip-focus-1")).toHaveAttribute("aria-pressed", "true");
  expect(screen.getAllByTestId("edit-session-clip")[1]).toHaveAttribute("data-selected", "true");
  expect(screen.getByLabelText("片段 2 原始视频预览")).toHaveAttribute(
    "src",
    `/api/v1/projects/${PROJECT_ID}/artifacts/artifact-formal-2/content`,
  );
  expect(screen.getByTestId("save-edit-timeline")).toBeDisabled();
  expect(writes).toEqual([]);
});
