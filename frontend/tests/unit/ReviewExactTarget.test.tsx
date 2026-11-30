import { expectSelectValue } from "./selectValue";
import {
  createRootRoute,
  createRouter,
  createMemoryHistory,
  RouterProvider,
} from "@tanstack/react-router";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ReviewWorkspace } from "../../src/features/review/ReviewWorkspace";
import {
  reviewOriginSearch,
  reviewTargetHref,
  reviewTargetSearch,
  type ReviewOrigin,
  type ReviewTargetSearch,
} from "../../src/features/review/reviewTarget";

const shot = {
  id: "s1",
  project_id: "p1",
  scene_id: "scene",
  version: 4,
  shot_number: 1,
  duration_seconds: "5",
  formal_video_artifact_id: "formal-A",
  formal_keyframe_artifact_id: null,
};
const target = {
  shotId: "s1",
  artifactId: "candidate-B",
  stage: "formal_video",
  reviewKind: "video_drift",
};
const json = (body: unknown) =>
  Promise.resolve(
    new Response(JSON.stringify(body), { headers: { "Content-Type": "application/json" } }),
  );
function show(search: ReviewTargetSearch, origin?: ReviewOrigin) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const root = createRootRoute({
    component: () => (
      <QueryClientProvider client={client}>
        <ReviewWorkspace projectId="p1" targetSearch={search} origin={origin} />
      </QueryClientProvider>
    ),
  });
  render(
    <RouterProvider
      router={createRouter({
        routeTree: root,
        history: createMemoryHistory({ initialEntries: ["/"] }),
      })}
    />,
  );
}
afterEach(() => vi.restoreAllMocks());
function mockApi() {
  const writes: Record<string, unknown>[] = [];
  const summaries: string[] = [];
  vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
    const url = String(input);
    if (url.endsWith("/auth/csrf")) return json({ csrf_token: "test" });
    if (url.endsWith("/shots")) return json([shot]);
    if (url.endsWith("/workbench"))
      return json({
        shot,
        candidates: [
          {
            artifact_id: "candidate-B",
            artifact_type: "video",
            stage: "video",
            status: "completed",
          },
        ],
      });
    if (url.includes("/review-summary")) {
      summaries.push(url);
      return json({
        artifact_id: "candidate-B",
        review_node_run_id: "review-B",
        review_artifact_id: "review-evidence-B",
        machine_status: "needs_human",
      });
    }
    if (init?.method === "POST") {
      const body = JSON.parse(String(init.body));
      writes.push(body);
      return json({ ...body, id: "note", shot_id: "s1" });
    }
    if (url.endsWith("/repairs/r1"))
      return json({
        shot_id: "s1",
        steps: [{ id: "step1", stage: "video_rerun", result_artifact_id: "candidate-B" }],
      });
    if (url.endsWith("/annotations"))
      return json([
        {
          id: "old",
          artifact_id: "formal-A",
          target_kind: "video_time",
          note: "甲的批注",
          time_start: "0",
          time_end: null,
        },
      ]);
    return json({});
  });
  return { writes, summaries };
}
describe("exact review target", () => {
  it.each(["approved", "rejected"] as const)(
    "records %s for the exact goal candidate and leaves Formal to the confirmed plan",
    async (decision) => {
      const { writes } = mockApi();
      show(target, reviewOriginSearch({ from: "goal" }));

      expect(await screen.findByLabelText("指定视频审片播放器")).toHaveAttribute(
        "src",
        "/api/v1/projects/p1/artifacts/candidate-B/content",
      );
      expect(screen.queryByRole("button", { name: "通过并设为正式" })).not.toBeInTheDocument();
      expect(
        screen.queryByRole("link", { name: "返回此镜头选择正式版本" }),
      ).not.toBeInTheDocument();
      fireEvent.change(screen.getByLabelText("视频漂移审查判断理由"), {
        target: { value: "核对本次候选" },
      });
      fireEvent.click(
        screen.getByRole("button", {
          name: decision === "approved" ? "人工通过此素材" : "人工拒绝此素材",
        }),
      );
      await waitFor(() => expect(writes).toHaveLength(1));
      expect(writes[0]).toMatchObject({
        artifact_id: "candidate-B",
        review_node_run_id: "review-B",
        decision,
      });
      expect(vi.mocked(fetch).mock.calls.map(([url]) => String(url))).not.toContain(
        "/api/v1/projects/p1/shots/s1/formal-video",
      );
      expect(await screen.findByTestId("review-decision-feedback")).toHaveTextContent(
        "可在原制作目标查看后续进度",
      );
    },
  );
  it("rejects a goal-review link without its exact candidate", async () => {
    mockApi();
    show({ shotId: "s1" }, reviewOriginSearch({ from: "goal" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("无法审查指定结果");
    expect(screen.queryByLabelText("正式视频审片播放器")).not.toBeInTheDocument();
  });
  it("binds a repair candidate's player, annotation and decision to B, never formal A", async () => {
    const { writes, summaries } = mockApi();
    show({ ...target, repairRequestId: "r1", repairStepId: "step1" });
    const player = await screen.findByLabelText("指定视频审片播放器");
    expect(player).toHaveAttribute("src", "/api/v1/projects/p1/artifacts/candidate-B/content");
    expect(screen.getByRole("button", { name: "通过并设为正式" })).toBeVisible();
    expect(screen.queryByText("甲的批注")).not.toBeInTheDocument();
    expect(summaries.every((url) => url.includes("artifact_id=candidate-B"))).toBe(true);
    Object.defineProperty(player, "duration", { value: 5, configurable: true });
    fireEvent.loadedMetadata(player);
    fireEvent.change(screen.getByLabelText("批注说明"), { target: { value: "乙的批注" } });
    fireEvent.click(screen.getByRole("button", { name: "保存视频批注" }));
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0].artifact_id).toBe("candidate-B");
    fireEvent.change(screen.getByLabelText("视频漂移审查判断理由"), {
      target: { value: "乙通过" },
    });
    fireEvent.click(screen.getByTestId("review-approve-video_drift"));
    await waitFor(() => expect(writes).toHaveLength(2));
    expect(writes[1]).toMatchObject({ artifact_id: "candidate-B", review_node_run_id: "review-B" });
  });
  it.each([
    { ...target, artifactId: "absent" },
    { ...target, stage: "formal_keyframe" },
    { ...target, repairRequestId: "r1", repairStepId: "wrong-step" },
    { artifactId: "candidate-B" },
  ])("refuses an invalid explicit target instead of falling back", async (search) => {
    mockApi();
    show(search);
    expect(await screen.findByRole("alert")).toHaveTextContent("不会改为显示正式版本");
    expect(screen.queryByLabelText("正式视频审片播放器")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("指定视频审片播放器")).not.toBeInTheDocument();
  });
  it("preserves malformed search values and builds an encoded exact link", () => {
    expect(reviewTargetSearch({ artifactId: 3 })).toEqual({ artifactId: "" });
    expect(
      reviewTargetHref("p1", {
        shotId: "s1",
        artifactId: "b",
        stage: "formal_video",
        reviewKind: "video_drift",
      }),
    ).toContain("artifactId=b");
  });
});

it("shows loading instead of missing formal media while the selected shot is unresolved", async () => {
  let resolveWorkbench!: (value: Response) => void;
  const pending = new Promise<Response>((resolve) => {
    resolveWorkbench = resolve;
  });
  vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
    const url = String(input);
    if (url.endsWith("/shots")) return json([shot]);
    if (url.endsWith("/workbench")) return pending;
    if (url.endsWith("/annotations")) return json([]);
    return json({});
  });
  show({});
  expect(await screen.findByTestId("review-media-loading")).toBeInTheDocument();
  expect(screen.queryByTestId("review-keyframe-missing")).not.toBeInTheDocument();
  expect(screen.queryByTestId("review-open-repair")).not.toBeInTheDocument();
  resolveWorkbench(
    new Response(JSON.stringify({ shot, candidates: [] }), {
      headers: { "Content-Type": "application/json" },
    }),
  );
  expect(await screen.findByLabelText("正式视频审片播放器")).toHaveAttribute(
    "src",
    "/api/v1/projects/p1/artifacts/formal-A/content",
  );
  expect(screen.queryByTestId("review-media-loading")).not.toBeInTheDocument();
});
it("shows a read error, not an empty-material claim, when workbench fails", async () => {
  vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
    const url = String(input);
    if (url.endsWith("/shots")) return json([shot]);
    if (url.endsWith("/workbench"))
      return Promise.resolve(
        new Response(JSON.stringify({ detail: "unavailable" }), {
          status: 503,
          headers: { "Content-Type": "application/json" },
        }),
      );
    if (url.endsWith("/annotations")) return json([]);
    return json({});
  });
  show({});
  expect(await screen.findByRole("alert")).toHaveTextContent("不代表素材缺失");
  expect(screen.queryByTestId("review-keyframe-missing")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "重新读取素材" })).toBeEnabled();
});

it("opens a shot-only review link at the chosen shot without claiming an exact Artifact", async () => {
  const { writes } = mockApi();
  show({ shotId: "s1" });
  const player = await screen.findByLabelText("正式视频审片播放器");
  expect(player).toHaveAttribute("src", "/api/v1/projects/p1/artifacts/formal-A/content");
  expectSelectValue(screen.getByLabelText("当前镜头"), "s1");
  expect(writes).toEqual([]);
});

it("refuses a foreign shot-only link rather than displaying the first shot", async () => {
  mockApi();
  show({ shotId: "foreign" });
  expect(await screen.findByRole("alert")).toHaveTextContent("不在当前项目");
  expect(screen.queryByLabelText("正式视频审片播放器")).not.toBeInTheDocument();
});
