import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { SceneMediaGallery } from "../../src/features/scenes/SceneMediaGallery";
import type { SceneMediaFilter } from "../../src/features/scenes/sceneOverviewState";
import type { SceneSummary, ShotLite } from "../../src/features/scenes/api";

const scene: SceneSummary = {
  id: "scene-1",
  episode_id: "episode-1",
  episode_number: 1,
  scene_number: 1,
  location_name: "乌镇",
  time_of_day: "day",
  synopsis: "",
  version: 1,
  shot_count: 6,
  formal_keyframe_count: 6,
  formal_video_count: 5,
  risk_count: 0,
  pending_review_count: 0,
  generating_count: 0,
  failed_count: 0,
  unknown_count: 0,
  representative_artifact: null,
};
const shots: ShotLite[] = Array.from({ length: 6 }, (_, index) => ({
  id: `shot-${index + 1}`,
  project_id: "project-1",
  scene_id: scene.id,
  shot_number: index + 1,
  shot_type: "wide",
  camera_move: "static",
  visual_description: `画面 ${index + 1}`,
  dialogue: "",
  duration_seconds: "3",
  status: "ready",
  sort_order: index,
  version: 1,
  director_state: {},
  image_prompt: "",
  video_prompt: "",
  formal_keyframe_artifact_id: `frame-${index + 1}`,
  formal_video_artifact_id: index < 5 ? `video-${index + 1}` : null,
  formal_composite_artifact_id: null,
}));
function mount(filter: SceneMediaFilter = "all") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <SceneMediaGallery projectId="project-1" scene={scene} filter={filter} />
    </QueryClientProvider>,
  );
}
afterEach(() => vi.restoreAllMocks());
it("exposes all six shots, six frame actions and five playable videos without writes", async () => {
  const fetch = vi
    .spyOn(globalThis, "fetch")
    .mockResolvedValue(
      new Response(JSON.stringify({ shots }), { headers: { "Content-Type": "application/json" } }),
    );
  mount();
  const list = await screen.findByRole("list", { name: "场景镜头列表" });
  expect(within(list).getAllByRole("listitem")).toHaveLength(6);
  expect(within(list).getAllByRole("img")).toHaveLength(6);
  expect(within(list).getAllByText("正式画面：已选定")).toHaveLength(6);
  expect(within(list).getAllByText("正式视频：已选定")).toHaveLength(5);
  expect(within(list).getAllByText("正式视频：未选定")).toHaveLength(1);
  expect(screen.queryByText(/镜头 · 正式画面/)).not.toBeInTheDocument();
  expect(screen.getAllByTestId("scene-shot-card")).toHaveLength(6);
  expect(
    screen
      .getAllByRole("button", { name: /^播放视频 · 镜头/ })
      .filter((b) => !b.hasAttribute("disabled")),
  ).toHaveLength(5);
  expect(screen.getByRole("button", { name: "播放视频 · 镜头 6" })).toBeDisabled();
  expect(screen.getByRole("link", { name: "编辑镜头 6" })).toHaveAttribute(
    "href",
    "/projects/project-1?tool=production&focus=structure&sceneId=scene-1&shotId=shot-6",
  );
  expect(fetch.mock.calls.every(([, init]) => !init?.method || init.method === "GET")).toBe(true);
});
it("does not label loading data as missing media", () => {
  vi.spyOn(globalThis, "fetch").mockImplementation(() => new Promise(() => {}));
  mount();
  expect(screen.getByRole("status")).toHaveTextContent("正在读取镜头与素材");
  expect(screen.queryByText("此场景尚无镜头。")).not.toBeInTheDocument();
});
it("keeps read failure distinct from an empty scene", async () => {
  vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response("{}", { status: 503 }));
  mount();
  expect(await screen.findByRole("alert")).toHaveTextContent("不能据此判断素材缺失");
  expect(screen.queryByText("此场景尚无镜头。")).not.toBeInTheDocument();
});
it("shows an explicit empty scene after a successful read", async () => {
  vi.spyOn(globalThis, "fetch").mockResolvedValue(
    new Response(JSON.stringify({ shots: [] }), {
      headers: { "Content-Type": "application/json" },
    }),
  );
  mount();
  expect(await screen.findByText("此场景尚无镜头。")).toBeInTheDocument();
});

it("filters by actual Formal video identity, without confusing absent video with a failed read", async () => {
  const fetch = vi
    .spyOn(globalThis, "fetch")
    .mockResolvedValue(
      new Response(JSON.stringify({ shots }), { headers: { "Content-Type": "application/json" } }),
    );
  mount("missing-video");
  const list = await screen.findByRole("list", { name: "场景镜头列表" });
  expect(within(list).getAllByRole("listitem")).toHaveLength(1);
  expect(within(list).getByRole("link", { name: "编辑镜头 6" })).toBeInTheDocument();
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch.mock.calls.every(([, init]) => !init?.method || init.method === "GET")).toBe(true);
});

it("locates the sole missing Formal video among 34 shots without any write", async () => {
  const all = Array.from({ length: 34 }, (_, index) => ({
    ...shots[0],
    id: "shot-large-" + (index + 1),
    shot_number: index + 1,
    visual_description: "画面 " + (index + 1),
    formal_keyframe_artifact_id: "frame-large-" + (index + 1),
    formal_video_artifact_id: index === 16 ? null : "video-large-" + (index + 1),
  }));
  const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValue(
    new Response(JSON.stringify({ shots: all }), {
      headers: { "Content-Type": "application/json" },
    }),
  );
  const largeScene = {
    ...scene,
    shot_count: 34,
    formal_keyframe_count: 34,
    formal_video_count: 33,
  };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <SceneMediaGallery projectId="project-1" scene={largeScene} filter="missing-video" />
    </QueryClientProvider>,
  );
  const list = await screen.findByRole("list", { name: "场景镜头列表" });
  expect(within(list).getAllByRole("listitem")).toHaveLength(1);
  expect(within(list).getByRole("link", { name: "编辑镜头 17" })).toHaveAttribute(
    "href",
    "/projects/project-1?tool=production&focus=structure&sceneId=scene-1&shotId=shot-large-17",
  );
  expect(within(list).getByText("正式画面：已选定")).toBeInTheDocument();
  expect(within(list).getByText("正式视频：未选定")).toBeInTheDocument();
  expect(fetch.mock.calls.every(([, init]) => !init?.method || init.method === "GET")).toBe(true);
});

it("provides a shot-scoped review link for Formal media without mutating Formal", async () => {
  const fetch = vi
    .spyOn(globalThis, "fetch")
    .mockResolvedValue(
      new Response(JSON.stringify({ shots }), { headers: { "Content-Type": "application/json" } }),
    );
  mount();
  const link = await screen.findByRole("link", { name: "审片镜头 1" });
  expect(link).toHaveAttribute(
    "href",
    "/projects/project-1?tool=review&sceneId=scene-1&shotId=shot-1&from=scene",
  );
  expect(fetch.mock.calls.every(([, init]) => !init?.method || init.method === "GET")).toBe(true);
});
