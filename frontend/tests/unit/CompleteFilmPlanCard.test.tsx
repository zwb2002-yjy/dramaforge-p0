import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { UiProvider } from "../../src/components/ui";
import { CompleteFilmPlanCard } from "../../src/features/director/CompleteFilmPlanCard";
import { FilmPlanRevision } from "../../src/features/director/FilmPlanRevision";
import * as recoveryApi from "../../src/features/maintenance/api";
import type { components } from "../../src/shared/api/generated";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function fixture(): components["schemas"]["CompleteFilmPreview"] {
  return {
    title: "灯会两集",
    max_provider_calls: 2,
    new_provider_calls: 0,
    input_stale_reasons: [],
    story_step: { key: "apply_story", flow_key: "story", status: "succeeded", retryable: false },
    episodes: [1, 2].map((number) => ({
      episode_number: number,
      title: `灯会${number}`,
      story_markdown: `第${number}集的已确认故事`,
      story_updates: [],
      clips: [
        {
          source: {
            kind: "asset_version",
            asset_id: `asset-${number}`,
            asset_version_id: `version-${number}`,
            asset_version_reference_id: `ref-${number}`,
          },
          duration_seconds: number * 5,
          source_in_seconds: 0,
          subtitle: `第${number}集字幕`,
        },
      ],
      generations: [],
      generation_facts: {},
      source_facts: [
        {
          clip_id: "film-clip-1",
          artifact_id: `image-${number}`,
          artifact_hash: "a".repeat(64),
          media_kind: "image",
          display_name: `本集素材${number}`,
        },
      ],
      outputs: ["mp4", "srt"],
      changes: { story: "retain", editing: "create" },
      steps: [
        { key: "deliver", flow_key: `episode-${number}`, status: "waiting", retryable: false },
      ],
    })),
  };
}

describe("Complete film plan in the project conversation", () => {
  it("recovers the original accepted media failure only from the current plan", async () => {
    const plan = fixture();
    const failure = "2026-11-30T10:09:08.001234Z";
    plan.episodes[0].steps = [
      {
        key: "adopt_media",
        flow_key: "episode-1-video",
        status: "waiting_user",
        wait_reason: "PROVIDER_MEDIA_DOWNLOAD_FAILED",
        retryable: false,
        receipt: { download_recovery: { node_run_id: "original-run", failed_at: failure } },
      },
    ];
    const restart = vi.spyOn(recoveryApi, "replayRecoveryItem").mockResolvedValue({
      kind: "media_node_run",
      id: "original-run",
      applied: true,
      replayed_at: "2026-11-30T10:10:00Z",
    });
    const client = new QueryClient();
    function content(allowRecovery: boolean) {
      return (
        <QueryClientProvider client={client}>
          <UiProvider>
            <CompleteFilmPlanCard projectId="project-1" plan={plan} allowRecovery={allowRecovery} />
          </UiProvider>
        </QueryClientProvider>
      );
    }
    const view = render(content(false));
    fireEvent.click(screen.getByRole("button", { name: "第 1 集 · 灯会1" }));
    expect(screen.queryByRole("button", { name: "重新下载原素材" })).not.toBeInTheDocument();
    view.rerender(content(true));
    const retry = screen.getByRole("button", { name: "重新下载原素材" });
    expect(restart).not.toHaveBeenCalled();
    fireEvent.click(retry);
    expect(await screen.findByText("已安排重新下载。")).toBeVisible();
    expect(restart).toHaveBeenCalledExactlyOnceWith({
      kind: "media_node_run",
      project_id: "project-1",
      id: "original-run",
      failed_at: failure,
    });
    expect(retry).toBeDisabled();
  });

  it("shows only actual changes to the identified formal shot before confirmation", () => {
    const plan = fixture();
    plan.episodes[0].changes.story = "update";
    plan.episodes[0].story_updates = [
      {
        episode_number: 1,
        scene_number: 2,
        shot_number: 3,
        before: {
          kind: "shot",
          episode_id: "episode-1",
          scene_id: "scene-2",
          shot_id: "shot-3",
          version: 4,
          text_hash: "a".repeat(64),
        },
        before_text: {
          kind: "shot",
          visual_description: "灯下扎纸",
          dialogue: "旧对白",
          image_prompt: "保留的首帧",
          video_prompt: "旧视频要求",
        },
        after: {
          kind: "shot",
          visual_description: "灯下扎纸",
          dialogue: "新的对白",
          image_prompt: "保留的首帧",
          video_prompt: "镜头缓慢拉近",
        },
      },
    ];
    render(
      <UiProvider>
        <CompleteFilmPlanCard projectId="project-1" plan={plan} />
      </UiProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "第 1 集 · 灯会1" }));
    fireEvent.click(screen.getByRole("button", { name: "第 2 场 · 第 3 镜" }));
    expect(screen.getByText("旧对白")).toBeVisible();
    expect(screen.getByText("新的对白")).toBeVisible();
    expect(screen.getByText("旧视频要求")).toBeVisible();
    expect(screen.getByText("镜头缓慢拉近")).toBeVisible();
    expect(screen.queryByText("保留的首帧")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "下载本集 MP4" })).not.toBeInTheDocument();
  });

  it.each([true, false])(
    "shows the actual local edit and only reads the exact base on demand (matching=%s)",
    async (matching) => {
      const revision: components["schemas"]["FilmRevisionDiff"] = {
        base: {
          kind: "pending",
          plan_id: "base-plan",
          plan_revision: 2,
          plan_hash: "a".repeat(64),
          run_revision: 4,
        },
        changes: [
          {
            kind: "replace_clip",
            episode_number: 2,
            clip_ordinal: 0,
            before: { hash: "b".repeat(64), summary: "旧字幕：走过石桥", truncated: true },
            after: { hash: "c".repeat(64), summary: "新字幕：灯影映着石桥", truncated: false },
          },
        ],
        affected_generation_keys: { "2": ["lantern-video"] },
        preserved_episode_numbers: [1],
        provider_calls: { before_total: 2, after_total: 2, before_new: 0, after_new: 1 },
      };
      const read = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        expect(String(input)).toContain("/master-runs/run/plans/base-plan");
        expect(init?.method ?? "GET").toBe("GET");
        return Promise.resolve(
          new Response(
            JSON.stringify({
              id: "base-plan",
              master_run_id: "run",
              revision: 2,
              plan_hash: matching ? revision.base.plan_hash : "d".repeat(64),
              complete_film: fixture(),
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      });
      vi.stubGlobal("fetch", read);
      render(
        <UiProvider>
          <QueryClientProvider
            client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
          >
            <FilmPlanRevision projectId="project-1" runId="run" revision={revision} />
          </QueryClientProvider>
        </UiProvider>,
      );
      expect(screen.getByText("未改动：第 1 集。")).toBeVisible();
      fireEvent.click(screen.getByRole("button", { name: "第 2 集 · 第 1 个剪辑片段" }));
      expect(screen.getByText("旧字幕：走过石桥")).toBeVisible();
      expect(screen.getByText("新字幕：灯影映着石桥")).toBeVisible();
      expect(screen.getByText(/原内容这里只显示摘要/)).toBeVisible();
      expect(read).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole("button", { name: "查看原方案" }));
      if (matching) expect(await screen.findByRole("heading", { name: "灯会两集" })).toBeVisible();
      else {
        expect(await screen.findByText("原方案身份不匹配，请重新读取当前方案。")).toBeVisible();
        expect(screen.queryByRole("heading", { name: "灯会两集" })).not.toBeInTheDocument();
      }
      expect(read).toHaveBeenCalledTimes(1);
    },
  );

  it("shows the approved per-episode scope and keeps unfinished work out of deliverables", () => {
    render(
      <UiProvider>
        <CompleteFilmPlanCard projectId="project-1" plan={fixture()} />
      </UiProvider>,
    );
    expect(screen.getByText(/本次预计新增 0 次供应商操作/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "第 2 集 · 灯会2" }));
    expect(screen.getByText(/1 个片段，共 10 秒/)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "本集故事与片段安排" }));
    expect(screen.getByText("本集素材2")).toBeVisible();
    expect(screen.queryByText("本集素材1")).not.toBeVisible();
    expect(screen.queryByRole("link", { name: "下载本集 MP4" })).not.toBeInTheDocument();
  });

  it("only exposes the matching completed receipt and respects MP4-only output", () => {
    const plan = fixture();
    plan.episodes[0].outputs = ["mp4"];
    plan.episodes[0].steps[0].status = "succeeded";
    plan.episodes[0].steps[0].receipt = { export_id: "export-1", artifact_id: "video-1" };
    plan.episodes[1].steps[0].receipt = { export_id: "export-2", artifact_id: "video-2" };
    render(
      <UiProvider>
        <CompleteFilmPlanCard projectId="project-1" plan={plan} />
      </UiProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "第 1 集 · 灯会1" }));
    expect(screen.getByRole("link", { name: "下载本集 MP4" }).getAttribute("href")).toContain(
      "/projects/project-1/artifacts/video-1/content",
    );
    expect(screen.queryByRole("link", { name: "下载本集字幕" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "第 2 集 · 灯会2" }));
    expect(screen.getAllByRole("link", { name: "下载本集 MP4" })).toHaveLength(1);
  });
});
