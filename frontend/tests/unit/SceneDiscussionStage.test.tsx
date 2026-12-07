import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { SceneDiscussionStage } from "../../src/features/director/SceneDiscussionStage";
import type { ShotLite } from "../../src/features/shots/api";
import type { BindingLite } from "../../src/features/scenes/api";

const shot: ShotLite = {
  id: "shot-a",
  project_id: "project-a",
  scene_id: "scene-a",
  shot_number: 1,
  shot_type: "medium",
  camera_move: "static",
  visual_description: "她等待回应",
  dialogue: "",
  duration_seconds: "3",
  status: "draft",
  sort_order: 1,
  version: 7,
  director_state: {},
  image_prompt: "",
  video_prompt: "",
  formal_keyframe_artifact_id: null,
  formal_video_artifact_id: null,
  formal_composite_artifact_id: null,
};
const identity: BindingLite = {
  id: "identity-a",
  purpose: "identity",
  label: "岚",
  asset_id: "asset-a",
  asset_version_id: null,
  artifact_id: null,
  resolution_mode: "current_formal",
  stage: "image_keyframe",
  version: 1,
};

describe("SceneDiscussionStage", () => {
  it("takes only explicitly focused identity references to the project director", () => {
    const onDiscussionContext = vi.fn();
    const onOpenDirector = vi.fn();
    render(
      <QueryClientProvider
        client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      >
        <SceneDiscussionStage
          projectId="project-a"
          shots={[shot]}
          selectedShotId={shot.id}
          subjects={[
            identity,
            { ...identity, id: "layout", label: "温室", purpose: "scene_layout" },
          ]}
          onSelectShot={vi.fn()}
          onDiscussionContext={onDiscussionContext}
          onOpenDirector={onOpenDirector}
        >
          作品
        </SceneDiscussionStage>
      </QueryClientProvider>,
    );
    expect(screen.queryByRole("button", { name: "关注身份参考：温室" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "关注身份参考：岚" }));
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    expect(onOpenDirector).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "与导演讨论所选" }));
    expect(onDiscussionContext).toHaveBeenLastCalledWith({ shots: [], identities: [identity] });
    expect(onOpenDirector).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole("button", { name: "关注身份参考：岚" }));
    expect(screen.queryByRole("button", { name: "与导演讨论所选" })).not.toBeInTheDocument();
    expect(onDiscussionContext).toHaveBeenLastCalledWith(null);
  });

  it("does not invent an Agent or accept an intent when no shot exists", () => {
    render(
      <SceneDiscussionStage
        projectId="project-a"
        shots={[]}
        selectedShotId={null}
        onSelectShot={vi.fn()}
        onDiscussionContext={vi.fn()}
      >
        空场景
      </SceneDiscussionStage>,
    );
    expect(screen.queryByLabelText("当前镜头身份参考")).not.toBeInTheDocument();
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "与导演讨论所选" })).not.toBeInTheDocument();
  });
});
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
