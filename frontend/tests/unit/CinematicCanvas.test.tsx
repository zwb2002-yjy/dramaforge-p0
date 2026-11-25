import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { SetStudioMedia } from "../../src/components/workstation/StudioSelection";
import { CinematicCanvas } from "../../src/features/shots/CinematicCanvas";
import type { ShotLite } from "../../src/features/shots/api";
import { parseShotCandidates } from "../../src/features/shots/shotCandidates";

const SHOT = {
  id: "shot-1",
  project_id: "project-1",
  scene_id: "scene-1",
  shot_number: 1,
  shot_type: "medium",
  camera_move: "static",
  visual_description: "A waits by the window",
  dialogue: "",
  duration_seconds: "3",
  status: "draft",
  sort_order: 1,
  version: 1,
  director_state: {},
  image_prompt: "",
  video_prompt: "",
  formal_keyframe_artifact_id: null,
  formal_video_artifact_id: null,
  formal_composite_artifact_id: null,
};

describe("CinematicCanvas", () => {
  it("renders a server candidate without exposing sidebar controls", () => {
    render(
      <CinematicCanvas
        projectId="project-1"
        shot={SHOT}
        candidates={[
          {
            artifact_id: "candidate-a",
            artifact_type: "image",
            stage: "image_keyframe",
            status: "completed",
          },
        ]}
      />,
    );

    expect(screen.getByTestId("shot-candidate")).toBeInTheDocument();
    expect(screen.getByTestId("shot-candidate-preview-candidate-a")).toBeInTheDocument();
    expect(screen.getByTestId("shot-candidate")).toHaveTextContent("未确认");
    expect(screen.getByTestId("shot-candidate")).not.toHaveTextContent("candidate-a");
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
  });

  it("gives formal output precedence over an unselected server candidate", () => {
    render(
      <CinematicCanvas
        projectId="project-1"
        shot={{ ...SHOT, formal_keyframe_artifact_id: "formal-a" }}
        candidates={[
          {
            artifact_id: "candidate-a",
            artifact_type: "image",
            stage: "image_keyframe",
            status: "completed",
          },
        ]}
      />,
    );

    expect(screen.getByTestId("shot-keyframe")).toBeInTheDocument();
    expect(screen.queryByTestId("shot-candidate")).not.toBeInTheDocument();
  });

  it("allows an explicit candidate preview to temporarily cover formal output", () => {
    const candidate = parseShotCandidates([
      {
        artifact_id: "candidate-a",
        node_run_id: "run-a",
        artifact_type: "image",
        stage: "image_keyframe",
        status: "completed",
      },
    ])[0];
    render(
      <CinematicCanvas
        projectId="project-1"
        shot={{ ...SHOT, formal_video_artifact_id: "formal-video" }}
        candidates={[
          {
            artifact_id: "candidate-a",
            node_run_id: "run-a",
            artifact_type: "image",
            stage: "image_keyframe",
            status: "completed",
          },
        ]}
        selectedCandidate={candidate}
      />,
    );

    expect(screen.getByTestId("shot-candidate-preview-candidate-a")).toBeInTheDocument();
    expect(screen.queryByTestId("shot-video-player")).not.toBeInTheDocument();
  });

  it("restores formal output when an explicit preview is cleared after refetch", () => {
    const candidate = parseShotCandidates([
      {
        artifact_id: "candidate-a",
        node_run_id: "run-a",
        artifact_type: "image",
        stage: "image_keyframe",
        status: "completed",
      },
    ])[0];
    const view = render(
      <CinematicCanvas
        projectId="project-1"
        shot={{ ...SHOT, formal_keyframe_artifact_id: "formal-a" }}
        candidates={[candidate]}
        selectedCandidate={candidate}
      />,
    );

    expect(screen.getByTestId("shot-candidate-preview-candidate-a")).toBeInTheDocument();
    view.rerender(
      <CinematicCanvas
        projectId="project-1"
        shot={{ ...SHOT, formal_keyframe_artifact_id: "formal-a" }}
        candidates={[candidate]}
        selectedCandidate={null}
      />,
    );

    expect(screen.getByTestId("shot-keyframe")).toBeInTheDocument();
    expect(screen.queryByTestId("shot-candidate")).not.toBeInTheDocument();
  });

  it("publishes only the newly selected Shot's media when the canvas persists", () => {
    const publish = vi.fn();
    const shotView = (shot: ShotLite, candidates: unknown[] = []) => (
      <SetStudioMedia.Provider value={publish}>
        <CinematicCanvas projectId="project-1" shot={shot} candidates={candidates} />
      </SetStudioMedia.Provider>
    );
    const view = render(
      shotView(SHOT, [
        {
          artifact_id: "preview-a",
          artifact_type: "image",
          stage: "image_keyframe",
          status: "completed",
        },
      ]),
    );
    fireEvent.click(screen.getByTestId("shot-candidate"));
    publish.mockClear();

    view.rerender(shotView({ ...SHOT, id: "shot-2", formal_keyframe_artifact_id: "formal-b" }));
    expect(screen.queryByTestId("shot-candidate-preview-preview-a")).not.toBeInTheDocument();
    expect(screen.getByTestId("shot-keyframe")).toBeInTheDocument();
    expect(publish).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({ shotId: "shot-2", id: "formal-b" }),
    );
  });

  it("surfaces an active execution state when no media is available", () => {
    render(
      <CinematicCanvas
        projectId="project-1"
        shot={SHOT}
        trace={[{ node_key: "keyframe", status: "running" }]}
      />,
    );

    expect(screen.getByTestId("shot-execution-state")).toHaveTextContent("正在执行");
    expect(screen.getByTestId("shot-execution-status")).toHaveAttribute("data-status", "running");
    expect(screen.getByRole("status")).toHaveTextContent("正在执行");
    expect(screen.getByTestId("shot-execution-state")).not.toHaveTextContent("keyframe");
    expect(screen.queryByTestId("shot-placeholder")).not.toBeInTheDocument();
  });

  it("keeps an ambiguous provider submission separate from an ordinary failure", () => {
    render(
      <CinematicCanvas
        projectId="project-1"
        shot={SHOT}
        trace={[
          {
            node_key: "video",
            status: "failed",
            error_code: "PROVIDER_SUBMISSION_UNKNOWN",
          },
        ]}
      />,
    );

    expect(screen.getByTestId("shot-execution-state")).toHaveTextContent("提交结果未知");
    expect(screen.getByRole("status")).toHaveTextContent("不要盲目重试");
  });
});
