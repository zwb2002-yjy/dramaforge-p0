import { sliderValue } from "./sliderValue";
import { findSelectOption, expectSelectValue, selectValue } from "./selectValue";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { renderWithRouter as render } from "./renderWithRouter";
import { afterEach, describe, expect, it, vi } from "vitest";

import { SceneWorkspace } from "../../src/features/scenes/SceneWorkspace";
import { loadShotDraft } from "../../src/features/shots/shotDraftStorage";
import type { DirectorTurnRead } from "../../src/features/director/suggestion-types";
import { ProjectDirectorDraft } from "../fixtures/ProjectDirectorDraft";
import { directorTurnSummary } from "../fixtures/directorTurnSummary";

function json(body: unknown, status = 200) {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    }),
  );
}

const SHOT_1 = {
  id: "shot-1",
  project_id: "project-1",
  scene_id: "scene-1",
  shot_number: 1,
  shot_type: "medium",
  camera_move: "static",
  visual_description: "A turns",
  dialogue: "Hi",
  duration_seconds: "3",
  status: "draft",
  sort_order: 1,
  version: 1,
  director_state: {},
  image_prompt: "close up",
  video_prompt: "locked",
  formal_keyframe_artifact_id: null,
  formal_video_artifact_id: null,
  formal_composite_artifact_id: null,
};

const SHOT_2 = {
  ...SHOT_1,
  id: "shot-2",
  shot_number: 2,
  sort_order: 2,
  visual_description: "B looks back",
  image_prompt: "second keyframe",
  video_prompt: "second motion",
};

function mockBackend() {
  const calls: Array<{ method: string; url: string }> = [];
  let serverShot = { ...SHOT_1, director_state: { ...SHOT_1.director_state } };
  vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
    calls.push({ method, url });
    if (url.endsWith("/workspace") && method === "GET") {
      return json({
        scene: {
          id: "scene-1",
          episode_id: "episode-1",
          episode_number: 1,
          scene_number: 1,
          location_name: "Studio",
          time_of_day: "day",
          synopsis: "intro",
          version: 1,
          design_state: {},
        },
        shots: [serverShot],
        references: { "shot-1": [] },
        candidates: { "shot-1": [] },
        trace: {
          "shot-1": [
            {
              node_run_id: "run-1",
              node_key: "keyframe",
              status: "completed",
              error_code: null,
              finished_at: null,
              result_artifact_id: null,
            },
          ],
        },
      });
    }
    if (url.endsWith("/design") && method === "PATCH") {
      serverShot = {
        ...serverShot,
        version: serverShot.version + 1,
        image_prompt:
          typeof body.image_prompt === "string" ? body.image_prompt : serverShot.image_prompt,
        video_prompt:
          typeof body.video_prompt === "string" ? body.video_prompt : serverShot.video_prompt,
        director_state:
          body.director_state && typeof body.director_state === "object"
            ? (body.director_state as Record<string, unknown>)
            : serverShot.director_state,
      };
      return json({ ...serverShot });
    }
    if (url.includes("/execution-models/preflight")) {
      return json({
        project_id: "project-1",
        stages: [
          {
            stage: "image_keyframe",
            ready: true,
            source: "project_binding",
            requested_model_id: "agnes/agnes-image-2.1-flash",
            resolved_model_id: "agnes/agnes-image-2.1-flash",
            binding_id: "binding-image",
            reason: null,
          },
          {
            stage: "video",
            ready: true,
            source: "project_binding",
            requested_model_id: "agnes/agnes-video-v2.0",
            resolved_model_id: "agnes/agnes-video-v2.0",
            binding_id: "binding-video",
            reason: null,
          },
        ],
      });
    }
    return json({});
  });
  return calls;
}

function openPrompts() {
  const toggle = screen.getByRole("button", { name: /^提示词$/ });
  if (toggle.getAttribute("aria-expanded") !== "true") fireEvent.click(toggle);
}

describe("SceneWorkspace", () => {
  it("does not navigate again while an explicit route Shot is waiting for its workspace snapshot", async () => {
    let release!: (value: Response) => void;
    vi.spyOn(globalThis, "fetch").mockImplementation((input) =>
      String(input).endsWith("/workspace")
        ? new Promise((resolve) => {
            release = resolve;
          })
        : json({}),
    );
    const changed = vi.fn();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <SceneWorkspace
          projectId="project-1"
          sceneId="scene-1"
          initialShotId="shot-1"
          onSelectedShotChange={changed}
        />
      </QueryClientProvider>,
    );
    await screen.findByTestId("scene-workspace");
    expect(changed).not.toHaveBeenCalled();
    await act(async () =>
      release(
        new Response(
          JSON.stringify({
            scene: {
              id: "scene-1",
              episode_number: 1,
              scene_number: 1,
              location_name: "Studio",
              time_of_day: "day",
              version: 1,
            },
            shots: [SHOT_1],
            references: {},
            candidates: {},
            trace: {},
          }),
          { headers: { "Content-Type": "application/json" } },
        ),
      ),
    );
    await screen.findByLabelText("画面描述");
    expect(changed).not.toHaveBeenCalled();
  });

  it("renders the shot strip, placeholder canvas, and design panel", async () => {
    mockBackend();
    const queryClient = new QueryClient();
    render(
      <QueryClientProvider client={queryClient}>
        <SceneWorkspace projectId="project-1" sceneId="scene-1" />
      </QueryClientProvider>,
    );
    expect(await screen.findByTestId("scene-workspace")).toBeInTheDocument();
    expect(await screen.findByText("Studio")).toBeInTheDocument();
    expect(screen.getByTestId("shot-strip")).toBeInTheDocument();
    expect(screen.getByText("#1")).toBeInTheDocument();
    expect(screen.getByTestId("shot-placeholder")).toHaveTextContent("A turns");
    expect(screen.getByTestId("no-formal-result")).toHaveTextContent(
      "还没有画面，在右侧点「生成画面」",
    );
    expect(screen.getByTestId("scene-stage")).toContainElement(screen.getByTestId("shot-strip"));
    const canvas = screen.getByTestId("cinematic-canvas");
    expect(within(canvas).queryByRole("textbox")).not.toBeInTheDocument();
    expect(within(canvas).queryByRole("combobox")).not.toBeInTheDocument();
    expect(screen.getByTestId("shot-execution-status")).toHaveAttribute("data-status", "completed");
    expect(screen.getByTestId("scene-edit-entry")).toHaveAttribute(
      "href",
      "/projects/project-1?tool=editing",
    );
    expect(screen.getByRole("link", { name: "返回全片分镜总览" })).toHaveAttribute(
      "href",
      "/projects/project-1?tool=production&focus=structure",
    );

    // One inspector, organised around the Shot: no tool dock, no tab layers.
    expect(screen.queryByTestId("context-dock")).not.toBeInTheDocument();
    const inspector = screen.getByTestId("shot-inspector");
    expect(inspector).toHaveAttribute("data-shot-id", "shot-1");
    expect(within(inspector).getByRole("heading", { name: "镜头 1" })).toBeInTheDocument();
    expect(within(inspector).queryByRole("tab")).not.toBeInTheDocument();
    expect(within(inspector).getByLabelText("画面描述")).toHaveValue("A turns");
    fireEvent.click(within(inspector).getByText("镜头参数"));
    expect(within(inspector).getByLabelText("镜头类型")).toBeInTheDocument();
    expect(within(inspector).getByTestId("shot-production-actions")).toBeInTheDocument();
    expect(within(inspector).queryByTestId("shot-production-trace")).not.toBeInTheDocument();
    expect(within(inspector).queryByText(/NodeRun/)).not.toBeInTheDocument();

    fireEvent.click(within(inspector).getByText("详情"));
    const details = await screen.findByTestId("shot-details-sheet");
    expect(details).toHaveAttribute("data-shot-id", "shot-1");
    expect(within(details).getByTestId("shot-production-trace")).toBeInTheDocument();
  });

  it("shows no candidate tray until there is something to review", async () => {
    mockBackend();
    const queryClient = new QueryClient();
    render(
      <QueryClientProvider client={queryClient}>
        <SceneWorkspace projectId="project-1" sceneId="scene-1" />
      </QueryClientProvider>,
    );
    await screen.findByText("Studio");
    expect(screen.queryByTestId("shot-candidate-tray")).not.toBeInTheDocument();
    expect(screen.getByTestId("shot-inspector")).toBeInTheDocument();
  });

  it("saves image/video prompt edits via the design panel", async () => {
    const calls = mockBackend();
    const queryClient = new QueryClient();
    render(
      <QueryClientProvider client={queryClient}>
        <SceneWorkspace projectId="project-1" sceneId="scene-1" />
      </QueryClientProvider>,
    );
    await screen.findByText("Studio");
    openPrompts();
    const image = await screen.findByLabelText("图片提示词");
    fireEvent.change(image, { target: { value: "close up, eye level" } });
    // An unsaved design makes saving the one primary action.
    fireEvent.click(await screen.findByTestId("shot-primary-save"));
    await waitFor(() => {
      expect(calls.some((call) => call.method === "PATCH" && call.url.endsWith("/design"))).toBe(
        true,
      );
    });
    expect(await screen.findByTestId("shot-design-message")).toHaveTextContent("已保存。");
  });

  it("keeps a draft across sheet close and guards a Shot switch until discard", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url.endsWith("/workspace") && method === "GET") {
        return json({
          scene: {
            id: "scene-1",
            episode_id: "episode-1",
            episode_number: 1,
            scene_number: 1,
            location_name: "Studio",
            time_of_day: "day",
            synopsis: "intro",
            version: 1,
            design_state: {},
          },
          shots: [SHOT_1, SHOT_2],
          references: { "shot-1": [], "shot-2": [] },
          candidates: { "shot-1": [], "shot-2": [] },
          trace: { "shot-1": [], "shot-2": [] },
        });
      }
      return json({});
    });

    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <SceneWorkspace projectId="project-1" sceneId="scene-1" />
      </QueryClientProvider>,
    );
    await screen.findByText("Studio");
    openPrompts();
    fireEvent.change(screen.getByLabelText("图片提示词"), {
      target: { value: "A unsaved keyframe" },
    });
    const canvas = screen.getByTestId("cinematic-canvas");
    expect(await screen.findByTestId("shot-design-dirty")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("shot-strip-card-shot-2"));
    expect(await screen.findByTestId("unsaved-changes-guard")).toBeInTheDocument();
    expect(screen.getByTestId("cinematic-canvas")).toHaveAttribute("data-shot-id", "shot-1");
    fireEvent.click(screen.getByRole("button", { name: "返回保存" }));
    expect(screen.queryByTestId("unsaved-changes-guard")).not.toBeInTheDocument();
    expect(screen.getByLabelText("图片提示词")).toHaveValue("A unsaved keyframe");

    fireEvent.click(screen.getByTestId("shot-strip-card-shot-2"));
    fireEvent.click(await screen.findByRole("button", { name: "放弃并切换" }));
    await waitFor(() =>
      expect(screen.getByTestId("cinematic-canvas")).toHaveAttribute("data-shot-id", "shot-2"),
    );
    expect(screen.getByTestId("cinematic-canvas")).toBe(canvas);
    openPrompts();
    expect(screen.getByLabelText("图片提示词")).toHaveValue("second keyframe");
    expect(screen.getByLabelText("图片提示词")).not.toHaveValue("A unsaved keyframe");
  });

  it("keeps the controlled draft and production gate after a save failure", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url.endsWith("/workspace") && method === "GET") {
        return json({
          scene: {
            id: "scene-1",
            episode_id: "episode-1",
            episode_number: 1,
            scene_number: 1,
            location_name: "Studio",
            time_of_day: "day",
            synopsis: "intro",
            version: 1,
            design_state: {},
          },
          shots: [SHOT_1],
          references: { "shot-1": [] },
          candidates: { "shot-1": [] },
          trace: { "shot-1": [] },
        });
      }
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.endsWith("/design") && method === "PATCH") {
        return json({ code: "VERSION_CONFLICT", detail: "shot changed" }, 409);
      }
      return json({});
    });

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <SceneWorkspace projectId="project-1" sceneId="scene-1" />
      </QueryClientProvider>,
    );
    await screen.findByText("Studio");
    openPrompts();
    fireEvent.change(screen.getByLabelText("图片提示词"), {
      target: { value: "keep after failure" },
    });
    fireEvent.click(await screen.findByTestId("shot-primary-save"));
    expect(await screen.findByText(/保存失败/)).toBeInTheDocument();
    expect(screen.getByLabelText("图片提示词")).toHaveValue("keep after failure");
    // Generation stays gated behind the unsaved design.
    expect(screen.getByTestId("shot-primary-save")).toBeInTheDocument();
    expect(screen.queryByTestId("generate-keyframe")).not.toBeInTheDocument();
  });

  it("polls effective active runs to completion and stops at terminal state", async () => {
    vi.useFakeTimers();
    let reads = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url.endsWith("/workspace") && method === "GET") {
        reads += 1;
        const status = reads === 1 ? "queued" : reads === 2 ? "running" : "completed";
        return json({
          scene: {
            id: "scene-1",
            episode_id: "episode-1",
            episode_number: 1,
            scene_number: 1,
            location_name: "Studio",
            time_of_day: "day",
            synopsis: "intro",
            version: 1,
            design_state: {},
          },
          shots: [SHOT_1],
          references: { "shot-1": [] },
          candidates:
            status === "completed"
              ? {
                  "shot-1": [
                    {
                      artifact_id: "artifact-completed",
                      node_run_id: "run-new",
                      stage: "image_keyframe",
                      status: "completed",
                      artifact_type: "image",
                      storage_state: "available",
                    },
                  ],
                }
              : { "shot-1": [] },
          trace: {
            "shot-1": [
              { node_run_id: "run-new", node_key: "keyframe", status },
              { node_run_id: "run-old", node_key: "keyframe", status: "failed" },
            ],
          },
        });
      }
      return json({});
    });

    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <SceneWorkspace projectId="project-1" sceneId="scene-1" />
      </QueryClientProvider>,
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(reads).toBe(1);
    expect(screen.getByTestId("scene-active-sync")).toBeInTheDocument();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(4_000);
    });
    expect(reads).toBe(2);
    await act(async () => {
      // Flush the observer's notification after the terminal poll resolves.
      await vi.advanceTimersByTimeAsync(4_001);
    });
    expect(reads).toBe(3);
    expect(screen.getByTestId("shot-candidate-preview-artifact-completed")).toBeInTheDocument();
    expect(screen.queryByTestId("scene-active-sync")).not.toBeInTheDocument();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(8_000);
    });
    expect(reads).toBe(3);
  });

  it("keeps the last server run truthful when a polling refresh loses connection", async () => {
    let reads = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url.endsWith("/workspace") && method === "GET") {
        reads += 1;
        if (reads > 1) return Promise.reject(new Error("network offline"));
        return json({
          scene: {
            id: "scene-1",
            episode_id: "episode-1",
            episode_number: 1,
            scene_number: 1,
            location_name: "Studio",
            time_of_day: "day",
            synopsis: "intro",
            version: 1,
            design_state: {},
          },
          shots: [SHOT_1],
          references: { "shot-1": [] },
          candidates: { "shot-1": [] },
          trace: {
            "shot-1": [{ node_run_id: "run-1", node_key: "keyframe", status: "queued" }],
          },
        });
      }
      return json({});
    });

    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <SceneWorkspace projectId="project-1" sceneId="scene-1" />
      </QueryClientProvider>,
    );
    await screen.findByText("Studio");
    expect(screen.getByTestId("shot-execution-status")).toHaveAttribute("data-status", "queued");
    await act(async () => {
      await client.refetchQueries();
    });
    expect(reads).toBe(2);
    await waitFor(() =>
      expect(screen.getByTestId("scene-sync-error")).toHaveTextContent("连接中断，状态待同步"),
    );
    expect(screen.getByTestId("shot-execution-status")).toHaveAttribute("data-status", "queued");
    expect(screen.getByTestId("scene-active-sync")).toBeInTheDocument();
  });

  it("binds formal confirmation to the currently selected shot", async () => {
    const shot2 = {
      ...SHOT_1,
      id: "shot-2",
      shot_number: 2,
      sort_order: 2,
      visual_description: "B looks back",
      image_prompt: "second keyframe",
    };
    const calls: Array<{ url: string; method: string; body: Record<string, unknown> }> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
      calls.push({ url, method, body });
      if (url.endsWith("/workspace") && method === "GET") {
        return json({
          scene: {
            id: "scene-1",
            episode_id: "episode-1",
            episode_number: 1,
            scene_number: 1,
            location_name: "Studio",
            time_of_day: "day",
            synopsis: "intro",
            version: 1,
            design_state: {},
          },
          shots: [SHOT_1, shot2],
          references: { "shot-1": [], "shot-2": [] },
          candidates: {
            "shot-1": [
              {
                artifact_id: "artifact-1",
                node_run_id: "run-1",
                stage: "image_keyframe",
                status: "completed",
                artifact_type: "image",
                review_allowed: true,
                review_decision: "approved",
                review_blocked_reason: null,
              },
            ],
            "shot-2": [
              {
                artifact_id: "artifact-2",
                node_run_id: "run-2",
                stage: "image_keyframe",
                status: "completed",
                artifact_type: "image",
                review_allowed: true,
                review_decision: "approved",
                review_blocked_reason: null,
              },
            ],
          },
          trace: { "shot-1": [], "shot-2": [] },
        });
      }
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.endsWith("/formal-keyframe")) {
        return json({
          shot_id: "shot-2",
          formal_keyframe_artifact_id: "artifact-2",
          version: 2,
        });
      }
      return json({});
    });

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    render(
      <QueryClientProvider client={queryClient}>
        <SceneWorkspace projectId="project-1" sceneId="scene-1" />
      </QueryClientProvider>,
    );
    await screen.findByText("Studio");
    expect(screen.getByTestId("shot-candidate-tray")).toHaveAttribute("data-expanded", "true");
    expect(screen.getByTestId("cinematic-canvas")).toHaveAttribute(
      "data-preview-candidate",
      "image_keyframe:artifact-1",
    );
    fireEvent.click(screen.getByTestId("shot-strip-card-shot-2"));
    await waitFor(() => {
      expect(screen.getByTestId("cinematic-canvas")).toHaveAttribute(
        "data-preview-candidate",
        "image_keyframe:artifact-2",
      );
    });
    // A reviewable candidate makes "审片" the primary next step.
    fireEvent.click(await screen.findByTestId("shot-primary-review"));
    expect(await screen.findByTestId("shot-candidate-artifact-2")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "设为正式" }));
    await screen.findByTestId("shot-candidate-success");

    const confirmation = calls.find((call) => call.url.endsWith("/formal-keyframe"));
    expect(confirmation?.url).toContain("/projects/project-1/shots/shot-2/");
    expect(confirmation?.body).toMatchObject({
      artifact_id: "artifact-2",
      expected_shot_version: 1,
    });
  });

  it("submits only the selected shot's resolved references", async () => {
    let releaseSecondBindings: (() => void) | undefined;
    const shot2 = {
      ...SHOT_1,
      id: "shot-2",
      shot_number: 2,
      sort_order: 2,
      visual_description: "B looks back",
      image_prompt: "second keyframe",
    };
    const calls: Array<{ method: string; url: string; body: Record<string, unknown> }> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
      calls.push({ method, url, body });
      if (url.endsWith("/workspace") && method === "GET") {
        return json({
          scene: {
            id: "scene-1",
            episode_id: "episode-1",
            episode_number: 1,
            scene_number: 1,
            location_name: "Studio",
            time_of_day: "day",
            synopsis: "intro",
            version: 1,
            design_state: {},
          },
          shots: [SHOT_1, shot2],
          references: { "shot-1": [], "shot-2": [] },
          candidates: { "shot-1": [], "shot-2": [] },
          trace: { "shot-1": [], "shot-2": [] },
        });
      }
      if (url.endsWith("/assets") && method === "GET") {
        return json([
          {
            id: "asset-a",
            project_id: "project-1",
            kind: "character",
            name: "A",
            description: "",
            metadata: {},
            status: "active",
            version: 1,
            created_at: "",
            updated_at: "",
          },
          {
            id: "asset-b",
            project_id: "project-1",
            kind: "character",
            name: "B",
            description: "",
            metadata: {},
            status: "active",
            version: 1,
            created_at: "",
            updated_at: "",
          },
        ]);
      }
      if (url.endsWith("/shots/shot-1/references") && method === "GET") {
        return json([
          {
            id: "binding-a",
            project_id: "project-1",
            shot_id: "shot-1",
            shot_experiment_id: null,
            stage: "both",
            asset_id: "asset-a",
            asset_version_id: "version-a",
            artifact_id: null,
            resolution_mode: "current_formal",
            purpose: "identity",
            label: "A",
            sort_order: 0,
            metadata: {},
            version: 1,
            created_at: "",
            updated_at: "",
          },
        ]);
      }
      if (url.endsWith("/shots/shot-2/references") && method === "GET") {
        const bindings = [
          {
            id: "binding-b",
            project_id: "project-1",
            shot_id: "shot-2",
            shot_experiment_id: null,
            stage: "both",
            asset_id: "asset-b",
            asset_version_id: "version-b",
            artifact_id: null,
            resolution_mode: "current_formal",
            purpose: "identity",
            label: "B",
            sort_order: 0,
            metadata: {},
            version: 1,
            created_at: "",
            updated_at: "",
          },
        ];
        return new Promise((resolve) => {
          releaseSecondBindings = () => resolve(json(bindings));
        });
      }
      if (url.endsWith("/shots/shot-1/references/resolve") && method === "POST") {
        return json([
          {
            binding_id: "binding-a",
            purpose: "identity",
            role: "front_face",
            artifact_id: "artifact-a",
            label: "A",
            source: "current_formal",
            asset_id: "asset-a",
            asset_version_id: "version-a",
            mime_type: "image/png",
            fingerprint: "fingerprint-a",
          },
        ]);
      }
      if (url.endsWith("/shots/shot-2/references/resolve") && method === "POST") {
        return json([
          {
            binding_id: "binding-b",
            purpose: "identity",
            role: "front_face",
            artifact_id: "artifact-b",
            label: "B",
            source: "current_formal",
            asset_id: "asset-b",
            asset_version_id: "version-b",
            mime_type: "image/png",
            fingerprint: "fingerprint-b",
          },
        ]);
      }
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.includes("/execution-models/preflight")) {
        return json({
          project_id: "project-1",
          stages: [
            {
              stage: "image_keyframe",
              ready: true,
              source: "project_binding",
              requested_model_id: "agnes/agnes-image-2.1-flash",
              resolved_model_id: "agnes/agnes-image-2.1-flash",
              binding_id: "binding-image",
              reason: null,
            },
            {
              stage: "video",
              ready: true,
              source: "project_binding",
              requested_model_id: "agnes/agnes-video-v2.0",
              resolved_model_id: "agnes/agnes-video-v2.0",
              binding_id: "binding-video",
              reason: null,
            },
          ],
        });
      }
      if (url.endsWith("/execution-plan")) {
        const stage = String(body.stage);
        const shotId = url.includes("/shot-2/") ? "shot-2" : "shot-1";
        return json({
          plan_fingerprint: "a".repeat(64),
          compiler_contract_preview: {
            compile_level: "provider_contract",
            readiness: "contract_validated",
            transport_verified: false,
            account_verified: false,
            wire_fingerprint: "b".repeat(64),
            redacted_wire: { model_id: "agnes/agnes-image-2.1-flash" },
            effective_options: stage === "video" ? { duration_seconds: 5 } : {},
            errors: [],
            warnings: [],
          },
          plan: {
            project_id: "project-1",
            shot_id: shotId,
            expected_shot_version: 1,
            stage,
            mode_id: body.mode_id,
            prompt: body.prompt,
            resolved_model: {
              status: "RESOLVED",
              resolved_model_id: "agnes/agnes-image-2.1-flash",
            },
            planned_references: [],
            capability_gaps: [],
            accepted_approximations: [],
            effective_options: stage === "video" ? { duration_seconds: 5 } : {},
            duration_seconds: stage === "video" ? 5 : null,
          },
        });
      }
      if (url.endsWith("/executions")) {
        return json({
          node_run_id: "run-1",
          graph_id: "graph-1",
          graph_version_id: "version-graph-1",
          status: "queued",
          plan_fingerprint: "a".repeat(64),
        });
      }
      return json({});
    });

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    render(
      <QueryClientProvider client={queryClient}>
        <SceneWorkspace projectId="project-1" sceneId="scene-1" />
      </QueryClientProvider>,
    );
    await screen.findByText("Studio");
    expect(await screen.findByText(/本次生成将使用的参考素材/)).toBeInTheDocument();
    const firstGenerate = await screen.findByTestId("generate-keyframe");
    await waitFor(() => expect(firstGenerate).toBeEnabled());
    fireEvent.click(firstGenerate);
    const confirm = await screen.findByTestId("confirm-generate-button");
    await waitFor(() => expect(confirm).toBeEnabled());
    const executionWrites = calls.filter(
      (call) => call.method === "POST" && call.url.endsWith("/executions"),
    );
    expect(executionWrites).toHaveLength(0);
    fireEvent.click(confirm);
    await screen.findByTestId("shot-production-status");
    const firstPlan = calls.find(
      (call) => call.method === "POST" && call.url.endsWith("/execution-plan"),
    );
    expect(firstPlan?.body.references).toMatchObject([
      { binding_id: "binding-a", artifact_id: "artifact-a" },
    ]);

    fireEvent.click(screen.getByTestId("shot-strip-card-shot-2"));
    expect(screen.getByTestId("cinematic-canvas")).toHaveAttribute("data-shot-id", "shot-2");
    expect(screen.getByTestId("cinematic-canvas")).toHaveTextContent("B looks back");
    const inspector = screen.getByTestId("shot-inspector");
    expect(inspector).toHaveAttribute("data-shot-id", "shot-2");
    openPrompts();
    expect(screen.getByLabelText("图片提示词")).toHaveValue("second keyframe");
    await waitFor(() =>
      expect(screen.getByTestId("asset-reference-picker")).toHaveAttribute(
        "data-shot-id",
        "shot-2",
      ),
    );
    expect(within(inspector).getByTestId("shot-production-actions")).toHaveAttribute(
      "data-shot-id",
      "shot-2",
    );
    fireEvent.click(within(inspector).getByText("详情"));
    expect(await screen.findByTestId("shot-details-sheet")).toHaveAttribute(
      "data-shot-id",
      "shot-2",
    );
    expect(screen.getByTestId("shot-production-trace")).toHaveAttribute("data-shot-id", "shot-2");
    const secondGenerate = screen.getByTestId("generate-keyframe");
    expect(secondGenerate).toBeDisabled();
    expect(calls.filter((call) => call.url.endsWith("/execution-plan"))).toHaveLength(1);
    await waitFor(() => expect(releaseSecondBindings).toBeTypeOf("function"));
    await act(async () => releaseSecondBindings?.());
    await waitFor(() => expect(secondGenerate).toBeEnabled());
    fireEvent.click(secondGenerate);
    await waitFor(() => {
      const plans = calls.filter(
        (call) => call.method === "POST" && call.url.endsWith("/execution-plan"),
      );
      expect(plans).toHaveLength(2);
    });
    const secondPlan = calls.filter(
      (call) => call.method === "POST" && call.url.endsWith("/execution-plan"),
    )[1];
    expect(secondPlan.body.references).toMatchObject([
      { binding_id: "binding-b", artifact_id: "artifact-b" },
    ]);
  });
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("Contextual Director entry", () => {
  it("opens the real selected-shot panel without requesting or applying a suggestion", async () => {
    const calls = mockBackend();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <ProjectDirectorDraft projectId="project-1">
          <SceneWorkspace
            projectId="project-1"
            sceneId="scene-1"
            initialShotId="shot-1"
            openDirector
          />
        </ProjectDirectorDraft>
      </QueryClientProvider>,
    );
    const suggestion = await screen.findByTestId("shot-director-suggestion-panel");
    expect(suggestion).toHaveAttribute("data-shot-id", "shot-1");
    expect(within(suggestion).queryByRole("textbox")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "生成镜头建议" }));
    expect(suggestion).toHaveTextContent("请先在项目导演写下镜头要求");
    // Only reads: the reference resolution POST is a read-only resolve.
    expect(
      calls.filter((call) => call.method !== "GET" && !call.url.endsWith("/references/resolve")),
    ).toEqual([]);
  });
  it("does not replace an invalid explicit target with a different shot", async () => {
    const calls = mockBackend();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <SceneWorkspace
          projectId="project-1"
          sceneId="scene-1"
          initialShotId="foreign-shot"
          openDirector
        />
      </QueryClientProvider>,
    );
    expect(await screen.findByText("目标镜头不在此场景，请重新选择镜头。")).toBeInTheDocument();
    expect(screen.queryByTestId("shot-director-suggestion-panel")).not.toBeInTheDocument();
    expect(calls.every((call) => call.method === "GET")).toBe(true);
  });
});

it("uses route-owned editing navigation instead of reloading a cached HTML route", async () => {
  mockBackend();
  const onOpenEditing = vi.fn();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <SceneWorkspace projectId="project-1" sceneId="scene-1" onOpenEditing={onOpenEditing} />
    </QueryClientProvider>,
  );
  await screen.findByText("Studio");
  fireEvent.click(screen.getByTestId("scene-edit-entry"));
  expect(onOpenEditing).toHaveBeenCalledTimes(1);
});

it("keeps each shot draft and candidate scoped across an A→B→A route selection", async () => {
  const projectId = "scoped-project";
  const candidateA = {
    artifact_id: "candidate-a",
    node_run_id: "run-a",
    stage: "image_keyframe",
    status: "completed",
    artifact_type: "image",
    storage_state: "available",
  };
  const candidateB = { ...candidateA, artifact_id: "candidate-b", node_run_id: "run-b" };
  vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
    const url = String(input);
    if (url.endsWith("/workspace")) {
      return json({
        scene: {
          id: "scene-1",
          location_name: "Scoped Studio",
          episode_number: 1,
          scene_number: 1,
          time_of_day: "day",
          version: 1,
        },
        shots: [
          { ...SHOT_1, project_id: projectId },
          { ...SHOT_2, project_id: projectId },
        ],
        candidates: { "shot-1": [candidateA], "shot-2": [candidateB] },
        references: {},
        trace: {},
      });
    }
    return json(url.endsWith("/references") || url.endsWith("/references/resolve") ? [] : {});
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = (shotId: string) => (
    <QueryClientProvider client={client}>
      <SceneWorkspace projectId={projectId} sceneId="scene-1" routeShotId={shotId} openCandidates />
    </QueryClientProvider>
  );
  const mounted = render(view("shot-1"));
  fireEvent.click(await screen.findByTestId("shot-candidate-preview-candidate-a"));
  openPrompts();
  fireEvent.change(screen.getByLabelText("图片提示词"), { target: { value: "draft for A" } });
  const visual = screen.getByLabelText("画面描述");

  mounted.rerender(view("shot-2"));
  expect(screen.getByLabelText("画面描述")).toBe(visual);
  expect(visual).toHaveValue("B looks back");
  expect(screen.queryByTestId("shot-candidate-preview-candidate-a")).not.toBeInTheDocument();
  fireEvent.click(screen.getByTestId("shot-candidate-preview-candidate-b"));
  openPrompts();
  expect(screen.getByLabelText("图片提示词")).toHaveValue("second keyframe");
  fireEvent.change(screen.getByLabelText("图片提示词"), { target: { value: "draft for B" } });

  mounted.rerender(view("shot-1"));
  expect(screen.getByLabelText("画面描述")).toBe(visual);
  expect(screen.queryByTestId("shot-candidate-preview-candidate-b")).not.toBeInTheDocument();
  expect(screen.getByTestId("shot-candidate-preview-candidate-a")).toBeInTheDocument();
  openPrompts();
  expect(screen.getByLabelText("图片提示词")).toHaveValue("draft for A");
  expect(screen.getByTestId("asset-reference-picker")).toHaveAttribute("data-shot-id", "shot-1");
  expect(sessionStorage.getItem(`df:shot-draft:${projectId}:shot-2`)).toContain("draft for B");
});

it("recovers A's accepted suggestion when its decision returns while B is selected", async () => {
  const projectId = "director-scoped-project";
  const ref = { turn_id: "accepted-a", output_hash: "b".repeat(64) };
  const turn: DirectorTurnRead = {
    id: ref.turn_id,
    project_id: projectId,
    workspace_id: "workspace-1",
    actor_id: "user-1",
    thread_id: null,
    turn_kind: "workflow",
    origin_agent_turn_id: null,
    scope_type: "shot",
    scope_entity_id: SHOT_1.id,
    request_key: "shot-a-suggestion",
    context_hash: "a".repeat(64),
    input_versions: { shot: 1 },
    status: "awaiting_user",
    wait_reason: "proposal_decision",
    revision: 3,
    runtime_execution_id: "director-runtime-a",
    runtime_revision: 2,
    transport_record_id: null,
    transport_status: "succeeded",
    engine_version: "python:director-workflow-steps-v1",
    state_schema_version: "director-workflow-steps-v1",
    request_summary: { task: "shot_director_suggestion" },
    intent_snapshot: { user_instruction: "Push in on A" },
    response_summary: {},
    source_evidence_redacted: false,
    token_usage: {},
    reported_cost: null,
    cost_status: "unknown",
    currency: "USD",
    schema_repair_count: 0,
    proposal_id: null,
    dispatched_command_key: null,
    node_run_ids: [],
    step_count: 1,
    deadline: null,
    last_error: null,
    created_at: "2026-12-23T00:00:00Z",
    updated_at: "2026-12-23T00:00:01Z",
    model_resolution: {
      slot: "planning.storyboard",
      model_id: "text",
      model_binding_ref: "text-binding",
    },
    output_hash: ref.output_hash,
    output_snapshot: {
      base_shot_version: 1,
      suggested_director_state: {},
      suggested_image_prompt: "director suggests A",
      suggested_video_prompt: "locked",
      change_summary: "push in",
    },
  };
  let resolveDecision: ((response: Response) => void) | undefined;
  let decisionSettled = false;
  vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
    const url = String(input);
    if (url.endsWith("/workspace")) {
      return json({
        scene: { id: "scene-1", location_name: "Studio", episode_number: 1, scene_number: 1 },
        shots: [
          { ...SHOT_1, project_id: projectId },
          { ...SHOT_2, project_id: projectId },
        ],
        candidates: {},
        references: {},
        trace: {},
      });
    }
    if (url.endsWith("/auth/csrf")) return json({ csrf_token: "test" });
    if (url.includes("/turns?") && url.includes("scope_entity_id=shot-1")) {
      return json(decisionSettled ? [] : [directorTurnSummary(turn)]);
    }
    if (url.endsWith(`/turns/${turn.id}`)) return json(turn);
    if (url.endsWith(`/turns/${turn.id}/decision`) && init?.method === "POST") {
      return new Promise<Response>((resolve) => {
        resolveDecision = resolve;
      });
    }
    if (
      url.includes("/turns?") ||
      url.endsWith("/references") ||
      url.endsWith("/references/resolve")
    ) {
      return json([]);
    }
    return json({});
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = (shotId: string) => (
    <QueryClientProvider client={client}>
      <ProjectDirectorDraft projectId={projectId}>
        <SceneWorkspace projectId={projectId} sceneId="scene-1" routeShotId={shotId} openDirector />
      </ProjectDirectorDraft>
    </QueryClientProvider>
  );
  const mounted = render(view(SHOT_1.id));
  const apply = await screen.findByTestId("apply-shot-director-suggestion");
  await waitFor(() => expect(apply).toBeEnabled());
  fireEvent.click(apply);
  await waitFor(() => expect(resolveDecision).toBeTypeOf("function"));
  mounted.rerender(view(SHOT_2.id));
  decisionSettled = true;
  await act(async () => resolveDecision?.(await json({ ...turn, status: "succeeded" })));
  await waitFor(() => expect(loadShotDraft(projectId, SHOT_1.id)?.draft.suggestion).toEqual(ref));
  expect(loadShotDraft(projectId, SHOT_2.id)).toBeNull();
  openPrompts();
  expect(screen.getByLabelText("图片提示词")).toHaveValue(SHOT_2.image_prompt);
  mounted.rerender(view(SHOT_1.id));
  fireEvent.click(await screen.findByRole("button", { name: "恢复草稿" }));
  openPrompts();
  expect(screen.getByLabelText("图片提示词")).toHaveValue("director suggests A");
  expect(loadShotDraft(projectId, SHOT_1.id)?.draft.suggestion).toEqual(ref);
});

it("keeps dialogue and voice drafts and guards shot switches without generating", async () => {
  const calls: Array<{ url: string; method: string; body: unknown }> = [];
  vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    const body: unknown = init?.body ? JSON.parse(String(init.body)) : undefined;
    calls.push({ url, method, body });
    if (url.endsWith("/auth/csrf") && method === "GET") {
      return json({ csrf_token: "csrf-test" });
    }
    if (url.endsWith("/references") && method === "GET") return json([]);
    if (url.endsWith("/workspace")) {
      return json({
        scene: {
          id: "scene-1",
          episode_id: "episode-1",
          episode_number: 1,
          scene_number: 1,
          location_name: "Voice Studio",
          time_of_day: "day",
          synopsis: "intro",
          version: 1,
          design_state: {},
        },
        shots: [SHOT_1, { ...SHOT_2, dialogue: "第二个镜头的对白" }],
        references: { "shot-1": [], "shot-2": [] },
        candidates: { "shot-1": [], "shot-2": [] },
        trace: { "shot-1": [], "shot-2": [] },
      });
    }
    if (url.endsWith("/voice-options")) {
      return json({
        status: "configured",
        binding_id: "binding-voice",
        model_id: "voice-model",
        provider_type: "agnes",
        default_voice: "catalog-a",
        notice: "联网神经配音·Edge（非官方服务，无SLA）；配置未验证。",
        voices: [
          { id: "catalog-a", label: "目录声音甲", locale: "zh-CN" },
          { id: "catalog-b", label: "目录声音乙", locale: "zh-CN" },
        ],
      });
    }
    return json({});
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <SceneWorkspace projectId="project-1" sceneId="scene-1" />
    </QueryClientProvider>,
  );
  await screen.findByText("Voice Studio");
  fireEvent.click(
    within(screen.getByTestId("shot-design-voice")).getByRole("button", { name: "配音" }),
  );
  await findSelectOption(screen.getByLabelText("配音音色"), "目录声音乙 · zh-CN");
  fireEvent.change(screen.getByLabelText("对白／旁白文本"), {
    target: { value: "尚未保存的对白" },
  });
  await selectValue(screen.getByLabelText("配音音色"), "voice:catalog-b");
  sliderValue(screen.getByLabelText("配音语速"), -9);
  expect(screen.getByTestId("shot-design-dirty")).toBeInTheDocument();
  expect(screen.getByLabelText("对白／旁白文本")).toHaveValue("尚未保存的对白");
  expectSelectValue(screen.getByLabelText("配音音色"), "voice:catalog-b");
  expect(screen.getByLabelText("配音语速")).toHaveAttribute("aria-valuenow", "-9");

  fireEvent.click(screen.getByTestId("shot-strip-card-shot-2"));
  expect(await screen.findByTestId("unsaved-changes-guard")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "返回保存" }));
  expect(screen.getByLabelText("对白／旁白文本")).toHaveValue("尚未保存的对白");
  expectSelectValue(screen.getByLabelText("配音音色"), "voice:catalog-b");
  fireEvent.click(screen.getByTestId("shot-strip-card-shot-2"));
  fireEvent.click(await screen.findByRole("button", { name: "放弃并切换" }));
  await waitFor(() =>
    expect(screen.getByTestId("cinematic-canvas")).toHaveAttribute("data-shot-id", "shot-2"),
  );
  expect(screen.getByLabelText("对白／旁白文本")).toHaveValue("第二个镜头的对白");
  fireEvent.click(
    within(screen.getByTestId("shot-design-voice")).getByRole("button", { name: "配音" }),
  );
  expectSelectValue(screen.getByLabelText("配音音色"), "");
  expect(screen.getByLabelText("配音语速")).toHaveAttribute("aria-valuenow", "0");
  for (const shotId of ["shot-1", "shot-2"]) {
    expect(calls).toContainEqual({
      url: `/api/v1/projects/project-1/shots/${shotId}/references`,
      method: "GET",
      body: undefined,
    });
  }
  expect(calls.filter((call) => call.method !== "GET")).toEqual([]);
});
