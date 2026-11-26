import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { UiProvider } from "../../src/components/ui";
import { CompleteFilmPlanCard } from "../../src/features/director/CompleteFilmPlanCard";
import type { components } from "../../src/shared/api/generated";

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
