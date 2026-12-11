import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import { renderWithRouter } from "./renderWithRouter";

import { BatchFillActions } from "../../src/features/production/BatchFillActions";
import { ProductionTodoQueue } from "../../src/features/production/ProductionTodoQueue";

const PROJECT_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const SCENE_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";

type Item = {
  shot_id: string;
  scene_id: string;
  shot_number: number;
  disposition: "ready" | "skipped" | "blocked";
  reason: string | null;
};

function json(body: unknown, status = 200) {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    }),
  );
}

function item(n: number, disposition: Item["disposition"], reason: string | null = null): Item {
  return {
    shot_id: `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`,
    scene_id: SCENE_ID,
    shot_number: n,
    disposition,
    reason,
  };
}

function preview(stage: string, items: Item[], fingerprint = "a".repeat(64)) {
  return {
    project_id: PROJECT_ID,
    scene_id: SCENE_ID,
    stage,
    fingerprint,
    ready_count: items.filter((entry) => entry.disposition === "ready").length,
    skipped_count: items.filter((entry) => entry.disposition === "skipped").length,
    blocked_count: items.filter((entry) => entry.disposition === "blocked").length,
    items,
  };
}

function renderActions(
  content: ReactNode = <BatchFillActions projectId={PROJECT_ID} sceneId={SCENE_ID} />,
) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return renderWithRouter(<QueryClientProvider client={client}>{content}</QueryClientProvider>);
}

describe("BatchFillActions", () => {
  afterEach(() => vi.restoreAllMocks());

  it("routes rejected candidates to generation and pending candidates to review", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(() =>
      json({
        items: [
          {
            ...item(1, "skipped"),
            category: "awaiting_review",
            stage: "image_keyframe",
            detail: "CANDIDATE_REJECTED",
            artifact_id: "rejected-artifact",
          },
          {
            ...item(2, "skipped"),
            category: "awaiting_review",
            stage: "image_keyframe",
            detail: "REVIEW_REQUIRED",
            artifact_id: "pending-artifact",
          },
        ],
        counts: { awaiting_review: 2 },
      }),
    );
    renderActions(<ProductionTodoQueue projectId={PROJECT_ID} />);
    const rejected = await screen.findByRole("link", { name: /镜头 1.*候选已被拒绝/ });
    const rejectedTarget = new URL(rejected.getAttribute("href")!, "http://localhost");
    expect(rejectedTarget.pathname).toBe(`/projects/${PROJECT_ID}`);
    expect(rejectedTarget.searchParams.get("tool")).toBe("production");
    expect(rejectedTarget.searchParams.get("focus")).toBe("generate");
    const pending = await screen.findByRole("link", { name: /镜头 2.*候选待处理/ });
    const pendingTarget = new URL(pending.getAttribute("href")!, "http://localhost");
    expect(pendingTarget.pathname).toBe(`/projects/${PROJECT_ID}`);
    expect(pendingTarget.searchParams.get("tool")).toBe("review");
    expect(pendingTarget.searchParams.get("artifactId")).toBe("pending-artifact");
    expect(pendingTarget.searchParams.has("focus")).toBe(false);
  });

  it("shows fill counts and authorizes exactly the ready operations without money fields", async () => {
    const writes: Record<string, unknown>[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.includes("/batch-production/preview")) {
        const stage = new URL(url, "http://localhost").searchParams.get("stage")!;
        return json(
          stage === "image_keyframe"
            ? preview(stage, [
                item(1, "ready"),
                item(2, "ready"),
                item(3, "skipped", "ALREADY_FORMAL"),
                item(4, "skipped", "STAGE_ALREADY_ACTIVE"),
                item(5, "blocked", "MODEL_BINDING_MISSING"),
                item(6, "skipped", "CANDIDATE_AWAITING_REVIEW"),
                item(7, "skipped", "CANDIDATE_AWAITING_FORMAL"),
                item(8, "skipped", "CANDIDATE_REJECTED"),
              ])
            : preview(stage, [item(1, "skipped", "ALREADY_FORMAL")]),
        );
      }
      if (url.endsWith(`/projects/${PROJECT_ID}/batch-production`)) {
        writes.push(JSON.parse(String(init?.body)) as Record<string, unknown>);
        return json({
          preview_fingerprint: "a".repeat(64),
          accepted_count: 2,
          node_run_ids: [],
          statuses: ["queued", "queued"],
        });
      }
      return json({});
    });
    renderActions();

    const fill = await screen.findByRole("button", { name: "补齐画面 · 2" });
    expect(await screen.findByRole("button", { name: "视频已齐" })).toBeDisabled();
    fireEvent.click(fill);

    const dialog = await screen.findByRole("dialog", { name: "补齐画面" });
    await waitFor(() => expect(dialog).toBeVisible());
    await waitFor(() => expect(dialog).toBeVisible());
    expect(within(dialog).getByText("已有正式版本")).toBeVisible();
    expect(within(dialog).getByText("正在生成")).toBeVisible();
    expect(within(dialog).getByText("已有候选，待审片")).toBeVisible();
    expect(within(dialog).getByText("审片已通过，待选正式版本")).toBeVisible();
    expect(within(dialog).getByText("候选已被拒绝，重新生成需单独发起")).toBeVisible();
    const regenerate = within(dialog).getByRole("link", { name: "重新生成镜头 8" });
    const regenerateTarget = new URL(regenerate.getAttribute("href")!, "http://localhost");
    expect(regenerateTarget.pathname).toBe(`/projects/${PROJECT_ID}`);
    expect(regenerateTarget.searchParams.get("sceneId")).toBe(SCENE_ID);
    expect(regenerateTarget.searchParams.get("focus")).toBe("generate");
    expect(writes).toHaveLength(0);
    expect(within(dialog).getByText("未选择模型")).toBeVisible();
    expect(within(dialog).getByRole("link", { name: "镜头 5" })).toBeVisible();
    expect(within(dialog).getByRole("link", { name: "去设置模型" })).toBeVisible();
    expect(within(dialog).queryByText(/预算|¥|CNY/)).toBeNull();

    fireEvent.click(within(dialog).getByRole("button", { name: "确认生成 2 个" }));
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toEqual({
      stage: "image_keyframe",
      scene_id: SCENE_ID,
      preview_fingerprint: "a".repeat(64),
      batch_key: `${SCENE_ID}:image_keyframe:${"a".repeat(24)}`,
      max_provider_calls: 2,
      owner_authorized: true,
    });
    expect(await screen.findByText("已创建 2 个任务")).toBeVisible();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("keeps the dialog open and refreshes when the preview went stale", async () => {
    let previewReads = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.includes("/batch-production/preview")) {
        const stage = new URL(url, "http://localhost").searchParams.get("stage")!;
        if (stage === "image_keyframe") previewReads += 1;
        return json(preview(stage, [item(1, "ready")]));
      }
      if (url.endsWith(`/projects/${PROJECT_ID}/batch-production`)) {
        return json(
          { code: "CONFLICT", message: "stale", details: { code: "BATCH_PREVIEW_STALE" } },
          409,
        );
      }
      return json({});
    });
    renderActions();

    fireEvent.click(await screen.findByRole("button", { name: "补齐画面 · 1" }));
    const dialog = await screen.findByRole("dialog", { name: "补齐画面" });
    await waitFor(() => expect(dialog).toBeVisible());
    await waitFor(() => expect(dialog).toBeVisible());
    fireEvent.click(within(dialog).getByRole("button", { name: "确认生成 1 个" }));
    expect(await within(dialog).findByText(/镜头状态已变化/)).toBeVisible();
    await waitFor(() => expect(previewReads).toBeGreaterThan(1));
  });
});
