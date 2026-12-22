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
function mockApi(
  repairPlan?: object,
  existingRepairs: object[] = [],
  withHash = false,
  rejectionFlow = false,
) {
  let decision: "approved" | "rejected" | undefined;
  let decisionReason: string | undefined;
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
          ...(rejectionFlow
            ? ["formal-A", "other-video", "other-refusal"].map((artifact_id) => ({
                artifact_id,
                artifact_type: "video",
                stage: "video",
                status: "completed",
                review_allowed: artifact_id === "formal-A",
                review_decision: artifact_id === "other-refusal" ? "rejected" : "approved",
              }))
            : []),
        ],
      });
    if (url.includes("/review-summary")) {
      summaries.push(url);
      return json({
        artifact_id: "candidate-B",
        review_node_run_id: "review-B",
        review_artifact_id: "review-evidence-B",
        machine_status: "needs_human",
        ...(rejectionFlow && {
          decision,
          decision_reason: decisionReason,
          shot_version: shot.version,
          allowed_actions: decision === "approved" ? ["set_formal"] : ["approve", "reject"],
        }),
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
      if (rejectionFlow && url.endsWith("/review-decisions")) {
        decision = body.decision;
        decisionReason = body.reason;
        return json({ ...body, id: "decision-B", shot_id: "s1" });
      }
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

describe("ordinary review after a human rejection", () => {
  it("does not reuse the rejection as approval and previews only the rejected candidate's repair", async () => {
    const reason = "服装在转身后与参考不一致";
    const plan = {
      ...exactRepairPlan,
      annotation_count: 0,
      annotation_ids: [],
      rejection: { decision_id: "decision-B", subject_fingerprint: "e".repeat(64), reason },
    };
    const { writes, repairPreviews } = mockApi(plan, [], true, true);
    show(target);
    const field = () => screen.getByLabelText("视频漂移审查判断理由");
    fireEvent.change(await screen.findByLabelText("视频漂移审查判断理由"), {
      target: { value: reason },
    });
    const reject = screen.getByRole("button", { name: "拒绝此素材" });
    await waitFor(() => expect(reject).toBeEnabled());
    fireEvent.click(reject);
    const planButton = await screen.findByRole("button", { name: "用此驳回理由规划修复" });
    expect(writes).toEqual([
      expect.objectContaining({ artifact_id: "candidate-B", decision: "rejected", reason }),
    ]);
    expect(screen.queryByRole("button", { name: "通过并设为正式" })).toBeNull();
    expect(screen.queryByRole("button", { name: "通过此素材" })).toBeNull();
    expect(screen.getByRole("link", { name: "查看保留的正式版本" })).toHaveAttribute(
      "href",
      expect.stringContaining("artifactId=formal-A"),
    );
    expect(screen.getByRole("link", { name: "打开剪辑" })).toHaveAttribute(
      "href",
      expect.stringContaining("tool=editing"),
    );
    expect(screen.getByRole("link", { name: "查看替代候选 1" })).toHaveAttribute(
      "href",
      expect.stringContaining("artifactId=other-video"),
    );
    expect(screen.queryByRole("link", { name: "查看替代候选 2" })).toBeNull();

    fireEvent.click(planButton);
    expect(await screen.findByTestId("repair-rejection-reason")).toHaveTextContent(reason);
    expect(repairPreviews).toEqual([frozenRepairSelection]);
    expect(writes).toHaveLength(1); // No copied annotation and no generated run.
    fireEvent.click(screen.getByRole("button", { name: "确认修复计划" }));
    await waitFor(() => expect(writes).toHaveLength(2));
    expect(writes[1]).toMatchObject({
      repair_option: "rerun_video",
      plan_hash: plan.plan_hash,
      target: frozenRepairSelection,
    });

    fireEvent.click(screen.getByRole("button", { name: "重新判断此素材" }));
    expect(field()).toHaveValue("");
    const approve = screen.getByRole("button", { name: "通过此素材" });
    fireEvent.change(field(), { target: { value: reason } });
    expect(approve).toBeDisabled();
    fireEvent.change(field(), {
      target: { value: "重新对照已确认设定，确认这套服装是该场景的正式选择" },
    });
    fireEvent.click(approve);
    await waitFor(() => expect(writes).toHaveLength(3));
    expect(writes[2]).toMatchObject({
      artifact_id: "candidate-B",
      decision: "approved",
      reason: "重新对照已确认设定，确认这套服装是该场景的正式选择",
    });
  });

  it("links a completed repair step to its new result, never the old rejected candidate", async () => {
    const { writes, repairPreviews } = mockApi(
      undefined,
      [
        {
          id: "repair-of-B",
          shot_id: "s1",
          closed_reason: null,
          option: "rerun_video",
          target: frozenRepairSelection,
          next_action: "review_candidate",
          next_step_ordinal: 2,
          steps: [
            {
              id: "step-that-produced-C",
              stage: "video_rerun",
              ordinal: 1,
              result_artifact_id: "new-output-C",
              node_run_status: "completed",
              next_action: "review_candidate",
            },
          ],
        },
      ],
      true,
    );
    show(target);
    await screen.findByLabelText("指定视频审片播放器");
    fireEvent.click(screen.getByTestId("review-open-repair"));
    const link = await screen.findByRole("link", { name: "审查本步候选" });
    const url = new URL(link.getAttribute("href")!, "https://localhost");
    expect(url.searchParams.get("artifactId")).toBe("new-output-C");
    expect(url.searchParams.get("repairRequestId")).toBe("repair-of-B");
    expect(url.searchParams.get("repairStepId")).toBe("step-that-produced-C");
    expect(repairPreviews).toEqual([]);
    expect(writes).toEqual([]);
  });
});
