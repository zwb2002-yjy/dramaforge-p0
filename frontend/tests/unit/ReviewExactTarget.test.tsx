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
  StudioSelection,
  type StudioAttachment,
} from "../../src/components/workstation/StudioSelection";
import {
  reviewTargetHref,
  reviewTargetSearch,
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
function show(
  search: ReviewTargetSearch,
  showAttachment?: (attachment: StudioAttachment | null) => void,
) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const root = createRootRoute({
    component: () => (
      <QueryClientProvider client={client}>
        <StudioSelection.Provider
          value={
            showAttachment
              ? {
                  attachment: null,
                  media: null,
                  showAttachment,
                  show: vi.fn(),
                }
              : null
          }
        >
          <ReviewWorkspace projectId="p1" targetSearch={search} />
        </StudioSelection.Provider>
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
function mockApi(repairPlan?: object, existingRepairs: object[] = [], withHash = false) {
  const writes: Record<string, unknown>[] = [];
  const summaries: string[] = [];
  const repairPreviews: unknown[] = [];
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
            ...(withHash ? { content_hash: "b".repeat(64) } : {}),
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
    if (url.endsWith("/repair-plan")) {
      repairPreviews.push(init?.body ? JSON.parse(String(init.body)) : null);
      return json(repairPlan ?? {});
    }
    if (url.endsWith("/repairs") && init?.method !== "POST") return json(existingRepairs);
    if (init?.method === "POST") {
      const body = JSON.parse(String(init.body));
      writes.push(body);
      if (url.endsWith("/repairs")) {
        return json({
          ...body,
          option: body.repair_option,
          id: "new-repair",
          shot_id: "s1",
          closed_reason: null,
          next_action: "execute_step",
          next_step_ordinal: 1,
          annotation_ids: ["note-B"],
          steps: [],
        });
      }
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
  return { writes, summaries, repairPreviews };
}

const repairSelection = {
  artifact_id: "candidate-B",
  stage: "formal_video",
  expected_shot_version: 4,
};
const frozenRepairSelection = { ...repairSelection, artifact_hash: "b".repeat(64) };
const exactRepairPlan = {
  shot_id: "s1",
  target: frozenRepairSelection,
  plan_hash: "f".repeat(64),
  plan_schema_version: 2,
  annotation_count: 1,
  annotation_ids: ["note-B"],
  suggested_option: "rerun_video",
  repair_options: ["rerun_video"],
  retained_assets: ["formal_keyframe"],
  cost_estimate_note: "No Provider in preview.",
};

describe("exact review target", () => {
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
  it("locates and attaches the routed Artifact frame without starting a request", async () => {
    const { writes } = mockApi(undefined, [], true);
    const attach = vi.fn();
    show({ ...target, frameTimeMs: "1250" }, attach);
    const player = await screen.findByLabelText<HTMLVideoElement>("指定视频审片播放器");
    Object.defineProperty(player, "duration", { value: 5, configurable: true });
    fireEvent.loadedMetadata(player);
    await waitFor(() => expect(player.currentTime).toBe(1.25));
    fireEvent.click(screen.getByRole("button", { name: "附上当前画面问导演" }));
    expect(attach).toHaveBeenCalledWith(
      expect.objectContaining({
        frameReview: {
          shotId: "s1",
          shotVersion: 4,
          parts: [
            {
              kind: "artifact",
              artifact_id: "candidate-B",
              expected_content_hash: "b".repeat(64),
              transform: { frame_time_ms: 1250, max_edge: 560 },
            },
          ],
        },
      }),
    );
    expect(writes).toHaveLength(0);
  });

  it("sends the visible Artifact to repair preview and repeats the frozen target at confirmation", async () => {
    const { writes, repairPreviews } = mockApi(exactRepairPlan);
    show(target);
    const player = await screen.findByLabelText("指定视频审片播放器");
    expect(player).toHaveAttribute("src", "/api/v1/projects/p1/artifacts/candidate-B/content");
    fireEvent.click(screen.getByTestId("review-open-repair"));
    const confirm = await screen.findByTestId("repair-confirm");
    expect(repairPreviews).toEqual([repairSelection]);
    expect(writes).toHaveLength(0);
    fireEvent.click(confirm);
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      repair_option: "rerun_video",
      plan_hash: exactRepairPlan.plan_hash,
      target: frozenRepairSelection,
    });
  });

  it("never confirms a reply scoped to the whole shot in an exact review", async () => {
    const { writes, repairPreviews } = mockApi({ ...exactRepairPlan, target: null });
    show(target);
    await screen.findByLabelText("指定视频审片播放器");
    fireEvent.click(screen.getByTestId("review-open-repair"));
    expect(await screen.findByRole("alert")).toHaveTextContent("不能确认修复");
    expect(repairPreviews).toEqual([repairSelection]);
    expect(screen.queryByTestId("repair-confirm")).not.toBeInTheDocument();
    expect(writes).toHaveLength(0);
  });

  it("leaves another Artifact's existing repair in its own review", async () => {
    const { writes, repairPreviews } = mockApi(exactRepairPlan, [
      {
        id: "repair-A",
        shot_id: "s1",
        closed_reason: null,
        target: { ...frozenRepairSelection, artifact_id: "formal-A" },
      },
    ]);
    show(target);
    await screen.findByLabelText("指定视频审片播放器");
    fireEvent.click(screen.getByTestId("review-open-repair"));
    expect(await screen.findByText(/已有针对其他素材/)).toBeVisible();
    expect(screen.queryByTestId("repair-confirm")).not.toBeInTheDocument();
    expect(repairPreviews).toHaveLength(0);
    expect(writes).toHaveLength(0);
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
