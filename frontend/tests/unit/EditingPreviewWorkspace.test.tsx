import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { EditingPreviewWorkspace } from "../../src/features/editing/EditingPreviewWorkspace";
import { repeatedVideoRanges } from "../../src/features/editing/repeatedVideoRanges";
import { previewEditTimeline, type TimelinePreviewRead } from "../../src/features/editing/api";
import type { EditableTimeline } from "../../src/features/editing/useTimelineDraft";
import { ApiError } from "../../src/lib/api";

vi.mock("../../src/features/editing/api", () => ({ previewEditTimeline: vi.fn() }));
const draft: EditableTimeline = {
  clips: [{ id: "clip", artifact_id: "video", duration_seconds: 1, muted: true, subtitle: "字幕" }],
  metadata: {},
};
const plan: TimelinePreviewRead = {
  edit_session_id: "session",
  baseline_version: 1,
  draft_fingerprint: "fingerprint",
  duration_ms: 1000,
  unsupported: [],
  clips: [
    {
      clip_id: "clip",
      video_artifact_id: "video",
      visual_media_kind: "video",
      start_ms: 0,
      end_ms: 1000,
      source_in_ms: 0,
      source_out_ms: 1000,
      duration_ms: 1000,
      subtitle_text: "字幕",
      audio_artifact_id: null,
      audio_state: "muted",
      audio_volume: 1,
    },
  ],
};
const props = {
  projectId: "project",
  sessionId: "session",
  baselineVersion: 1,
  dirty: false,
  selectedIndex: 0,
  onSelectClip: vi.fn(),
  onReorder: vi.fn(),
};
beforeEach(() => {
  vi.mocked(previewEditTimeline).mockReset();
  vi.spyOn(HTMLMediaElement.prototype, "play").mockResolvedValue();
  vi.spyOn(HTMLMediaElement.prototype, "pause").mockImplementation(() => {});
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});
const compile = () => {
  fireEvent.click(screen.getByRole("tab", { name: "剪辑预览" }));
  fireEvent.click(screen.getByRole("button", { name: "更新剪辑预览" }));
};

const fitsExistingVoice: NonNullable<TimelinePreviewRead["voice_fit"]> = {
  clip_id: "clip",
  status: "extend",
  current_duration_ms: 1000,
  voice_duration_ms: 1650,
  picture_duration_ms: 2500,
  visual_media_kind: "video",
  later_clips: 1,
};
const checkVoiceFit = () =>
  fireEvent.click(screen.getByRole("button", { name: "核对本段配音与画面时长" }));

it("shows proven old and new times and only then applies a no-retime patch to the draft", async () => {
  const onUpdateClip = vi.fn();
  const withVoice = {
    ...draft,
    clips: [{ ...draft.clips[0], muted: false, audio_id: "existing-voice" }],
  };
  vi.mocked(previewEditTimeline).mockResolvedValue({ ...plan, voice_fit: fitsExistingVoice });
  render(<EditingPreviewWorkspace {...props} draft={withVoice} onUpdateClip={onUpdateClip} />);
  expect(previewEditTimeline).not.toHaveBeenCalled();
  checkVoiceFit();
  expect(await screen.findByText(/当前画面 1 秒，已选音轨 1.65 秒/)).toBeInTheDocument();
  expect(screen.getByText(/之后 1 段的画面和字幕会顺延/)).toBeInTheDocument();
  expect(previewEditTimeline).toHaveBeenCalledWith("project", "session", withVoice, 1, "clip");
  expect(onUpdateClip).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "仅调整到剪辑草稿" }));
  expect(onUpdateClip).toHaveBeenCalledOnce();
  expect(onUpdateClip).toHaveBeenCalledWith(0, {
    ...withVoice.clips[0],
    duration_seconds: 1.65,
    source_out_seconds: 1.65,
  });
});

it("does not apply a stale fit, or extend beyond an actual source", async () => {
  const onUpdateClip = vi.fn();
  let complete!: (result: TimelinePreviewRead) => void;
  vi.mocked(previewEditTimeline).mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        complete = resolve;
      }),
  );
  const { rerender } = render(
    <EditingPreviewWorkspace {...props} draft={draft} onUpdateClip={onUpdateClip} />,
  );
  checkVoiceFit();
  const changed = { ...draft, clips: [{ ...draft.clips[0], audio_id: "replacement" }] };
  rerender(
    <EditingPreviewWorkspace {...props} draft={changed} onUpdateClip={onUpdateClip} dirty />,
  );
  await act(async () => complete({ ...plan, voice_fit: fitsExistingVoice }));
  expect(screen.queryByRole("button", { name: "仅调整到剪辑草稿" })).not.toBeInTheDocument();

  vi.mocked(previewEditTimeline).mockResolvedValue({
    ...plan,
    voice_fit: { ...fitsExistingVoice, status: "picture_too_short", picture_duration_ms: 1500 },
  });
  checkVoiceFit();
  expect(await screen.findByText(/已有画面不足/)).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "仅调整到剪辑草稿" })).not.toBeInTheDocument();
  expect(onUpdateClip).not.toHaveBeenCalled();
});

it.each([false, true])(
  "plays embedded sound only from the explicit preview instruction (retain=%s)",
  async (retain) => {
    vi.mocked(previewEditTimeline).mockResolvedValue({
      ...plan,
      clips: [
        {
          ...plan.clips[0],
          audio_state: "none",
          audio_volume: 0.37,
          ...(retain && { retain_source_audio: true }),
        },
      ],
    });
    render(<EditingPreviewWorkspace {...props} draft={draft} />);
    compile();
    const video = await screen.findByLabelText<HTMLVideoElement>("剪辑预览视频");
    Object.defineProperty(video, "readyState", { value: 4 });
    fireEvent.loadedMetadata(video);
    expect(video.muted).toBe(!retain);
    expect(video.volume).toBe(retain ? 0.37 : 1);
    expect(screen.getByTestId("editing-composition-player").querySelector("audio")).toBeNull();
  },
);

it("only detects positive ranges on the same proven video, using each clip's own clock", () => {
  const first = {
    ...plan.clips[0],
    clip_id: "first",
    source_in_ms: 1000,
    source_out_ms: 5000,
    duration_ms: 2000,
    end_ms: 2000,
  };
  const second = {
    ...first,
    clip_id: "second",
    source_in_ms: 3000,
    source_out_ms: 7000,
    duration_ms: 4000,
    start_ms: 2000,
    end_ms: 6000,
  };
  const touching = {
    ...second,
    clip_id: "touching",
    source_in_ms: 7000,
    source_out_ms: 8000,
  };
  const different = { ...second, clip_id: "other-video", video_artifact_id: "other" };
  const still = { ...second, clip_id: "hold", visual_media_kind: "image" as const };
  const publicItem = {
    ...second,
    clip_id: "public",
    video_public_ref: { public_asset_link_id: "link", publication_item_id: "item" },
  };
  const unbound = { ...second, clip_id: "unbound", video_artifact_id: null };
  expect(
    repeatedVideoRanges([first, second, touching, different, still, publicItem, unbound]),
  ).toEqual([
    {
      sourceInMs: 3000,
      sourceOutMs: 5000,
      locations: [
        { clipId: "first", timelineMs: 1000 },
        { clipId: "second", timelineMs: 2000 },
      ],
    },
  ]);
});

it("locates repeat uses from the current read-only preview, not from an expired draft", async () => {
  const onSelectClip = vi.fn();
  const onUpdateClip = vi.fn();
  const repeatedDraft = {
    ...draft,
    clips: [
      { ...draft.clips[0], id: "first" },
      { ...draft.clips[0], id: "second", source_in_seconds: 0.5, source_out_seconds: 1.5 },
    ],
  };
  const preview = {
    ...plan,
    duration_ms: 2000,
    clips: [
      { ...plan.clips[0], clip_id: "first" },
      {
        ...plan.clips[0],
        clip_id: "second",
        source_in_ms: 500,
        source_out_ms: 1500,
        start_ms: 1000,
        end_ms: 2000,
      },
    ],
  };
  vi.mocked(previewEditTimeline).mockResolvedValue(preview);
  const { rerender } = render(
    <EditingPreviewWorkspace
      {...props}
      draft={repeatedDraft}
      onSelectClip={onSelectClip}
      onUpdateClip={onUpdateClip}
    />,
  );

  expect(screen.queryByRole("button", { name: "核对重复画面" })).not.toBeInTheDocument();
  compile();
  fireEvent.click(await screen.findByRole("button", { name: "核对重复画面" }));
  expect(await screen.findByText("原视频 00:00.500 至 00:01.000")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "定位片段 2" }));
  expect(onSelectClip).toHaveBeenLastCalledWith(1);
  expect(onUpdateClip).not.toHaveBeenCalled();
  expect(previewEditTimeline).toHaveBeenCalledTimes(1);
  expect(screen.getByRole("tab", { name: "源素材" })).toHaveAttribute("aria-selected", "true");

  vi.mocked(previewEditTimeline).mockRejectedValueOnce(new Error("素材权限已撤回"));
  compile();
  expect(await screen.findByRole("alert")).toHaveTextContent("素材权限已撤回");
  expect(screen.queryByRole("button", { name: "核对重复画面" })).not.toBeInTheDocument();
  compile();
  expect(await screen.findByRole("button", { name: "核对重复画面" })).toBeInTheDocument();

  rerender(
    <EditingPreviewWorkspace
      {...props}
      draft={{
        ...repeatedDraft,
        clips: [repeatedDraft.clips[0], { ...repeatedDraft.clips[1], source_in_seconds: 1 }],
      }}
      onSelectClip={onSelectClip}
      onUpdateClip={onUpdateClip}
      dirty
    />,
  );
  expect(screen.queryByRole("button", { name: "核对重复画面" })).not.toBeInTheDocument();
});

it("checks a saved public visual type before opening its fixed source preview", async () => {
  const fixed = {
    kind: "public_material",
    public_asset_link_id: "project-link",
    publication_id: "publication",
    publication_item_id: "fixed-item",
  };
  const legacy: EditableTimeline = {
    schema_version: 2,
    clips: [
      {
        id: "clip",
        source: fixed,
        duration_seconds: 1,
        selection_snapshot: {
          identity: fixed,
          artifact_id: "original",
          artifact_hash: "a".repeat(64),
        },
      },
    ],
    metadata: {},
  };
  vi.mocked(previewEditTimeline).mockResolvedValue({
    ...plan,
    clips: [
      {
        ...plan.clips[0],
        visual_media_kind: "image",
        video_artifact_id: null,
        video_public_ref: {
          public_asset_link_id: fixed.public_asset_link_id,
          publication_item_id: fixed.publication_item_id,
        },
      },
    ],
  });
  render(<EditingPreviewWorkspace {...props} draft={legacy} />);
  expect(screen.getByText(/核对这个已保存的公共素材/)).toBeInTheDocument();
  expect(screen.queryByLabelText("片段 1 原始视频预览")).not.toBeInTheDocument();
  compile();
  const image = await screen.findByAltText("剪辑合成图片预览");
  expect(image.getAttribute("src")).toContain("/public-asset-links/project-link/items/fixed-item/");
  fireEvent.click(screen.getByRole("tab", { name: "源素材" }));
  expect(await screen.findByAltText("片段 1 原始图片预览")).toHaveAttribute(
    "src",
    image.getAttribute("src"),
  );
  expect(previewEditTimeline).toHaveBeenCalledTimes(1);
});

it("ignores a late preview for a changed draft and requires an explicit fresh compilation", async () => {
  let finish!: (value: TimelinePreviewRead) => void;
  vi.mocked(previewEditTimeline).mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  const { rerender } = render(<EditingPreviewWorkspace {...props} draft={draft} />);
  compile();
  const changed = { ...draft, clips: [{ ...draft.clips[0], subtitle: "修改后" }] };
  rerender(<EditingPreviewWorkspace {...props} draft={changed} dirty />);
  await act(async () => finish(plan));
  expect(screen.queryByTestId("editing-composition-player")).not.toBeInTheDocument();
  expect(previewEditTimeline).toHaveBeenCalledTimes(1);
  vi.mocked(previewEditTimeline).mockResolvedValue({
    ...plan,
    draft_fingerprint: "new",
    clips: [{ ...plan.clips[0], subtitle_text: "修改后" }],
  });
  fireEvent.click(screen.getByRole("button", { name: "更新剪辑预览" }));
  expect(await screen.findByTestId("editing-composition-subtitle")).toHaveTextContent("修改后");
  expect(previewEditTimeline).toHaveBeenLastCalledWith("project", "session", changed, 1);
});

it("refuses to portray unsupported effects as a hard-cut composition", async () => {
  vi.mocked(previewEditTimeline).mockResolvedValue({
    ...plan,
    unsupported: ["crossfade", "background_music"],
  });
  render(<EditingPreviewWorkspace {...props} draft={draft} />);
  compile();
  expect(await screen.findByTestId("editing-preview-unsupported")).toHaveTextContent("交叉淡化");
  expect(screen.getByTestId("editing-preview-unsupported")).toHaveTextContent("背景音乐混音");
  expect(screen.queryByTestId("editing-composition-player")).not.toBeInTheDocument();
});

it("pauses an invalidated preview and never revives playback when the draft is restored", async () => {
  vi.mocked(previewEditTimeline).mockResolvedValue(plan);
  const { rerender } = render(<EditingPreviewWorkspace {...props} draft={draft} />);
  compile();
  const video = await screen.findByLabelText<HTMLVideoElement>("剪辑预览视频");
  Object.defineProperty(video, "readyState", { value: 4 });
  fireEvent.loadedMetadata(video);
  fireEvent.click(screen.getByTestId("editing-timeline-play"));
  await waitFor(() => expect(video.play).toHaveBeenCalled());
  vi.mocked(video.pause).mockClear();
  rerender(
    <EditingPreviewWorkspace
      {...props}
      draft={{ ...draft, clips: [{ ...draft.clips[0], duration_seconds: 0.5 }] }}
      dirty
    />,
  );
  expect(screen.queryByTestId("editing-composition-player")).not.toBeInTheDocument();
  expect(video.pause).toHaveBeenCalled();
  expect(previewEditTimeline).toHaveBeenCalledTimes(1);
  rerender(<EditingPreviewWorkspace {...props} draft={draft} />);
  const restored = screen.getByLabelText<HTMLVideoElement>("剪辑预览视频");
  vi.mocked(restored.play).mockClear();
  Object.defineProperty(restored, "readyState", { value: 4 });
  fireEvent.loadedMetadata(restored);
  fireEvent.seeked(restored);
  expect(screen.getByTestId("editing-timeline-play")).toHaveAttribute("aria-label", "播放时间线");
  expect(restored.play).not.toHaveBeenCalled();
});

it("gives an actionable preview error when the serving backend has no preview endpoint", async () => {
  vi.mocked(previewEditTimeline).mockRejectedValue(new ApiError("Not Found", 404, "HTTP_ERROR"));
  render(<EditingPreviewWorkspace {...props} draft={draft} />);
  compile();
  expect(await screen.findByRole("alert")).toHaveTextContent("当前服务无法提供此剪辑预览");
  expect(screen.queryByText("Not Found", { exact: true })).not.toBeInTheDocument();
  expect(screen.getByRole("tab", { name: "源素材" })).toBeEnabled();
  expect(previewEditTimeline).toHaveBeenCalledTimes(1);
});

it("continues after a native media end even when the final animation frame has not rendered", async () => {
  const second = { ...draft.clips[0], id: "next", artifact_id: "next-video" };
  vi.mocked(previewEditTimeline).mockResolvedValue({
    ...plan,
    duration_ms: 2000,
    clips: [
      plan.clips[0],
      {
        ...plan.clips[0],
        clip_id: "next",
        video_artifact_id: "next-video",
        start_ms: 1000,
        end_ms: 2000,
        subtitle_text: "下一镜字幕",
      },
    ],
  });
  render(
    <EditingPreviewWorkspace {...props} draft={{ ...draft, clips: [draft.clips[0], second] }} />,
  );
  fireEvent.click(screen.getByTestId("editing-timeline-play"));
  const video = await screen.findByLabelText<HTMLVideoElement>("剪辑预览视频");
  Object.defineProperty(video, "readyState", { value: 4 });
  fireEvent.loadedMetadata(video);
  await waitFor(() => expect(video.play).toHaveBeenCalled());
  video.currentTime = 1;
  fireEvent.ended(video);
  expect(screen.getByTestId("editing-composition-player")).toHaveAttribute("data-clip-id", "next");
  expect(screen.getByTestId("editing-composition-subtitle")).toHaveTextContent("下一镜字幕");
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(screen.getByTestId("editing-timeline-play")).toHaveAttribute("aria-label", "暂停时间线");
});

it("reports a genuinely truncated source instead of silently advancing to the next clip", async () => {
  vi.mocked(previewEditTimeline).mockResolvedValue(plan);
  render(<EditingPreviewWorkspace {...props} draft={draft} />);
  fireEvent.click(screen.getByTestId("editing-timeline-play"));
  const video = await screen.findByLabelText<HTMLVideoElement>("剪辑预览视频");
  Object.defineProperty(video, "readyState", { value: 4 });
  fireEvent.loadedMetadata(video);
  await waitFor(() => expect(video.play).toHaveBeenCalled());
  video.currentTime = 0.4;
  fireEvent.ended(video);
  expect(screen.getByRole("alert")).toHaveTextContent("预览素材读取或播放失败");
  expect(screen.getByTestId("editing-timeline-play")).toHaveAttribute("aria-label", "播放时间线");
});

it("keeps a manual timeline seek paused after switching away and back to composition", async () => {
  vi.mocked(previewEditTimeline).mockResolvedValue(plan);
  render(<EditingPreviewWorkspace {...props} draft={draft} />);
  fireEvent.click(screen.getByTestId("editing-timeline-play"));
  const video = await screen.findByLabelText<HTMLVideoElement>("剪辑预览视频");
  Object.defineProperty(video, "readyState", { value: 4 });
  fireEvent.loadedMetadata(video);
  await waitFor(() => expect(video.play).toHaveBeenCalled());
  fireEvent.change(screen.getByRole("spinbutton", { name: "时间线播放头（秒）" }), {
    target: { value: "0.3" },
  });
  expect(screen.getByTestId("editing-timeline-play")).toHaveAttribute("aria-label", "播放时间线");
  fireEvent.click(screen.getByRole("tab", { name: "源素材" }));
  fireEvent.click(screen.getByRole("tab", { name: "剪辑预览" }));
  const remounted = screen.getByLabelText<HTMLVideoElement>("剪辑预览视频");
  vi.mocked(remounted.play).mockClear();
  Object.defineProperty(remounted, "readyState", { value: 4 });
  fireEvent.loadedMetadata(remounted);
  fireEvent.seeked(remounted);
  await waitFor(() => expect(remounted.currentTime).toBeCloseTo(0.3));
  expect(screen.getByTestId("editing-timeline-play")).toHaveAttribute("aria-label", "播放时间线");
  expect(remounted.play).not.toHaveBeenCalled();
  expect(previewEditTimeline).toHaveBeenCalledTimes(1);
});

it.each(["seek", "source", "hidden"])(
  "does not revive a pending play request after a later %s interaction",
  async (interaction) => {
    let finish!: (value: TimelinePreviewRead) => void;
    vi.mocked(previewEditTimeline).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    render(<EditingPreviewWorkspace {...props} draft={draft} />);
    fireEvent.click(screen.getByTestId("editing-timeline-play"));
    if (interaction === "seek")
      fireEvent.change(screen.getByRole("spinbutton", { name: "时间线播放头（秒）" }), {
        target: { value: "0.3" },
      });
    else if (interaction === "source") {
      fireEvent.click(screen.getByRole("tab", { name: "源素材" }));
      fireEvent.click(screen.getByRole("tab", { name: "剪辑预览" }));
    } else {
      vi.spyOn(document, "hidden", "get").mockReturnValue(true);
      fireEvent(document, new Event("visibilitychange"));
    }
    await act(async () => finish(plan));
    const video = screen.getByLabelText<HTMLVideoElement>("剪辑预览视频");
    Object.defineProperty(video, "readyState", { value: 4 });
    fireEvent.loadedMetadata(video);
    fireEvent.seeked(video);
    expect(screen.getByTestId("editing-timeline-play")).toHaveAttribute("aria-label", "播放时间线");
    expect(video.currentTime).toBeCloseTo(interaction === "seek" ? 0.3 : 0);
    expect(video.play).not.toHaveBeenCalled();
    expect(previewEditTimeline).toHaveBeenCalledTimes(1);
  },
);
