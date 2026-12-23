import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import { UiProvider } from "../../src/components/ui";
import { CompleteFilmPlanCard } from "../../src/features/director/CompleteFilmPlanCard";
import type { components } from "../../src/shared/api/generated";

vi.mock("../../src/features/editing/FinalFilmPlayback", () => ({
  FinalFilmPlayback: () => null,
}));

function deliveredFixture(): components["schemas"]["CompleteFilmPreview"] {
  return {
    title: "灯会故事",
    max_provider_calls: 1,
    new_provider_calls: 0,
    input_stale_reasons: [],
    story_step: { key: "apply_story", flow_key: "story", status: "succeeded", retryable: false },
    episodes: [
      {
        episode_number: 1,
        title: "灯会",
        story_markdown: "旁白[bridge]：灯影像在水里写信。",
        outputs: ["mp4", "srt"],
        source_facts: [],
        generation_facts: {},
        story_updates: [],
        changes: { story: "create", editing: "create" },
        clips: [
          {
            source: {
              kind: "asset_version",
              asset_id: "asset",
              asset_version_id: "asset-version",
              asset_version_reference_id: "asset-ref",
            },
            duration_seconds: 5,
            source_in_seconds: 0,
            subtitle: "灯影像在水里写信。",
          },
        ],
        steps: [
          {
            key: "deliver",
            flow_key: "episode-1",
            status: "succeeded",
            retryable: false,
            receipt: { artifact_id: "film", export_id: "export", subtitle_artifact_id: "subtitle" },
          },
        ],
        expression_evidence: [
          {
            phase: "delivered",
            phrase: "灯影像在水里写信。",
            kind: "artistic",
            field: "narration",
            segment_key: "bridge",
            script_version: 2,
            receipt_id: "real-receipt",
          },
          {
            phase: "delivered",
            phrase: "灯火的记述",
            kind: "cited",
            field: "visual_description",
            scene_number: 1,
            shot_number: 1,
            script_version: 2,
            receipt_id: "real-receipt",
            citation: null,
          },
        ],
      },
    ],
  };
}

it("shows original adopted expression metadata at delivery without rewriting subtitle text", () => {
  const plan = deliveredFixture();
  render(
    <UiProvider>
      <QueryClientProvider client={new QueryClient()}>
        <CompleteFilmPlanCard projectId="p" plan={plan} showDeliveryFirst />
      </QueryClientProvider>
    </UiProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: "成片采用的剧本出处" }));
  expect(screen.getByText(/旁白 · bridge · 剧本 v2/)).toBeInTheDocument();
  expect(screen.getByText("艺术创作，不是史实")).toBeInTheDocument();
  expect(screen.getByText("已有依据记录，原文当前不可读")).toBeInTheDocument();
  expect(screen.queryByLabelText("资料出处")).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "采用记录" }));
  expect(screen.getByText("real-receipt")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "下载本集字幕" }).getAttribute("href")).toBe(
    "/api/v1/projects/p/artifacts/subtitle/content",
  );
  expect(plan.episodes[0].clips[0].subtitle).toBe("灯影像在水里写信。");
});
