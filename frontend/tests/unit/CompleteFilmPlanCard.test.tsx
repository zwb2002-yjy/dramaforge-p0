import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { UiProvider } from "../../src/components/ui";
import { CompleteFilmPlanCard } from "../../src/features/director/CompleteFilmPlanCard";
import { FilmPlanRevision } from "../../src/features/director/FilmPlanRevision";
import * as recoveryApi from "../../src/features/maintenance/api";
import * as reviewApi from "../../src/features/review/reviewDecisionApi";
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
          role: "visual",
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
  it("distinguishes an explicitly independent cut from importing or overwriting an old edit", () => {
    const plan = fixture();
    plan.episodes[0].fork_edit_from = {
      edit_session_id: "4dc243fa-ba78-4881-a1df-a4f97e152ba0",
      timeline_version: 6,
      timeline_hash: "e".repeat(64),
    };
    plan.input_stale_reasons = ["edit_fork_changed"];
    render(
      <UiProvider>
        <CompleteFilmPlanCard projectId="project-1" plan={plan} />
      </UiProvider>,
    );
    expect(screen.getByText(/原剪辑 v6.*原成片保持不变/)).toBeVisible();
    expect(screen.getByText(/不会自动导入旧剪辑设置/)).toBeVisible();
    expect(screen.getByText(/选定的原剪辑已变化，请重新选择/)).toBeVisible();
  });

  it("shows the exact fixed character, outfit and scene images without expanding the episode", () => {
    const plan = fixture();
    const episode = plan.episodes[0];
    const images = [
      { purpose: "identity", name: "小林", label: "人物正面", version: 2 },
      { purpose: "clothing", name: "小林", label: "仪式礼服", version: 2 },
      { purpose: "generic_reference", name: "河岸", label: "清晨全景", version: 4 },
    ] as const;
    const pins = images.map(({ purpose, name, label, version }) => ({
      source: {
        kind: "asset_version" as const,
        asset_id: "asset-" + (purpose === "clothing" ? "identity" : purpose),
        asset_version_id: "fixed-version-" + (purpose === "clothing" ? "identity" : purpose),
        asset_version_reference_id: "member-" + purpose,
        purpose,
      },
      artifact_id: "image-" + purpose,
      fingerprint: "e".repeat(64),
      mime_type: "image/png",
      display_name: name,
      member_label: label,
      asset_version_number: version,
      asset_ai_permission_revision: 1,
    }));
    episode.generations = [
      {
        key: "motion",
        draft_shot: { scene_number: 1, shot_number: 1 },
        selection_rule: "approved_plan_technical_selection_v1",
        execution: {
          stage: "video",
          mode_id: "omni_reference",
          prompt: "小林走向河岸",
          requested_binding_id: "video-binding",
          output: { aspect_ratio: "9:16", duration_seconds: 5 },
        },
        image_references: pins.map((pin) => pin.source),
      },
    ];
    episode.generation_facts.motion = {
      model_id: "h3",
      model_revision: "v3",
      binding_id: "video-binding",
      connection_revision_id: "connection-version",
      credential_revision_id: null,
      manifest_hash: "a".repeat(64),
      wire_fingerprint: "b".repeat(64),
      effective_prompt: "小林走向河岸",
      pinned_image_references: pins,
      egress: {
        mode: "current",
        policy_revision: 1,
        policy_revision_id: null,
        actual_processing_location: "local",
        destination_revision_id: "destination-version",
        destination_host: "127.0.0.1",
        purpose: "video_generation",
        required_purposes: [],
        payload_summary: { text_count: 1, reference_count: 3, file_count: 0, fragment_count: 0 },
        source_eligibility: {
          allowed: true,
          status: "eligible",
          eligibility_fingerprint: "c".repeat(64),
        },
        blockers: [],
      },
    };
    render(
      <UiProvider>
        <CompleteFilmPlanCard projectId="project-1" plan={plan} />
      </UiProvider>,
    );
    expect(screen.getByRole("region", { name: "本方案使用的参考图" })).toBeVisible();
    expect(screen.getByText("角色参考图：小林 · 人物正面（版本 2）")).toBeVisible();
    expect(screen.getByText("场景参考图：河岸 · 清晨全景（版本 4）")).toBeVisible();
    expect(screen.getByText("服装参考图：小林 · 仪式礼服（版本 2）")).toBeVisible();
    expect(screen.getByText("服装图会作为生成参考，实际造型仍需审片确认。")).toBeVisible();
    expect(
      screen.getAllByRole("link", { name: "查看原图" }).map((link) => link.getAttribute("href")),
    ).toEqual([
      "/api/v1/projects/project-1/artifacts/image-identity/content",
      "/api/v1/projects/project-1/artifacts/image-clothing/content",
      "/api/v1/projects/project-1/artifacts/image-generic_reference/content",
    ]);
  });

  it("discloses the saved second frame and the no-downgrade rule before generation", () => {
    const plan = fixture();
    const episode = plan.episodes[0];
    const draft = {
      key: "motion",
      draft_shot: { scene_number: 1, shot_number: 1 },
      selection_rule: "approved_plan_technical_selection_v1" as const,
      execution: {
        stage: "video" as const,
        mode_id: "first_last_frame" as const,
        prompt: "灯笼渐渐亮起",
        requested_binding_id: "video-binding",
        output: { aspect_ratio: "9:16" as const, duration_seconds: 5 },
      },
      first_frame: {
        generation_key: "frame",
        role: "first_frame" as const,
        source: "delivered_plan_formal_keyframe" as const,
      },
      last_frame: { binding_id: "saved-tail", binding_version: 2 },
    };
    episode.generations = [draft];
    const referenceScope = {
      ...draft.first_frame,
      role: "first_frame" as const,
      max_count: 1 as const,
      contracts_by_mime: { "image/png": null },
      transport: "bytes" as const,
      source_verified_at: "materialization" as const,
      model_native_options: {},
      last_frame: {
        selection: draft.last_frame,
        shot_id: "actual-shot",
        binding_owner_id: "owner",
        artifact_id: "tail-artifact",
        fingerprint: "e".repeat(64),
        mime_type: "image/png",
        resolution_mode: "direct_artifact" as const,
        stage: "video" as const,
        label: "河岸灯影尾帧",
      },
    };
    episode.generation_facts.motion = {
      model_id: "fl2va-contract",
      model_revision: "v2",
      binding_id: "video-binding",
      connection_revision_id: "connection-revision",
      credential_revision_id: null,
      manifest_hash: "a".repeat(64),
      wire_fingerprint: null,
      effective_prompt: draft.execution.prompt,
      reference_scope: referenceScope,
      egress: {
        mode: "current",
        policy_revision: 1,
        policy_revision_id: null,
        actual_processing_location: "local",
        destination_revision_id: "destination",
        destination_host: "127.0.0.1",
        purpose: "video_generation",
        required_purposes: [],
        payload_summary: { text_count: 1, reference_count: 2, file_count: 0, fragment_count: 0 },
        source_eligibility: {
          allowed: true,
          status: "eligible",
          eligibility_fingerprint: "c".repeat(64),
        },
        blockers: [],
      },
    };
    render(
      <UiProvider>
        <CompleteFilmPlanCard projectId="project-1" plan={plan} />
      </UiProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "第 1 集 · 灯会1" }));
    fireEvent.click(screen.getByRole("button", { name: "第 1 项生成 · fl2va-contract" }));
    expect(screen.getByText(/第二张是此镜头已保存的尾帧「河岸灯影尾帧」/)).toBeVisible();
    expect(screen.getByText(/按首帧、尾帧的顺序提交两张图；尾帧或许可变化时停止/)).toBeVisible();
  });

  it("explains why an overlong new voice needs an updated plan", () => {
    const plan = fixture();
    plan.episodes[0].steps.unshift({
      key: "save_edit",
      flow_key: "episode-1",
      status: "waiting_user",
      retryable: false,
      wait_reason: "COMPLETE_FILM_VOICE_DURATION_MISMATCH",
    });
    render(
      <UiProvider>
        <CompleteFilmPlanCard projectId="project-1" plan={plan} />
      </UiProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "第 1 集 · 灯会1" }));
    expect(screen.getByText("新配音长于片段，请调整片段时长并重新确认方案。")).toBeVisible();
  });

  it("shows the measured voice and picture lengths without offering another production run", () => {
    const plan = fixture();
    plan.episodes[0].steps.unshift({
      key: "save_edit",
      flow_key: "episode-1",
      status: "waiting_user",
      retryable: false,
      wait_reason: "COMPLETE_FILM_VOICE_DURATION_MISMATCH",
      receipt: {
        voice_duration_mismatch: { voice_duration_seconds: 7.2, clip_duration_seconds: 6 },
      },
    });
    render(
      <UiProvider>
        <CompleteFilmPlanCard projectId="project-1" plan={plan} />
      </UiProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "第 1 集 · 灯会1" }));
    expect(screen.getByText("新配音长 7.2 秒，片段长 6 秒。请调整方案后重新确认。")).toBeVisible();
  });

  it.each([false, true])(
    "shows the frozen voice before confirmation (narration=%s)",
    (narration) => {
      const plan = fixture();
      plan.new_provider_calls = 1;
      plan.max_provider_calls = 1;
      const episode = plan.episodes[0];
      episode.clips[0].audio_source = { kind: "generated_media", generation_key: "dialogue" };
      const voice = {
        stage: "voice" as const,
        prompt: episode.clips[0].subtitle,
        requested_binding_id: "voice-binding",
        voice_id: "narrator-a",
        rate_percent: 10,
      };
      episode.generations = [
        narration
          ? {
              key: "dialogue",
              after: [],
              selection_rule: "approved_plan_technical_selection_v1",
              execution: { ...voice, mode_id: "narration", language: "zh-CN" },
            }
          : {
              key: "dialogue",
              draft_shot: { scene_number: 1, shot_number: 1 },
              after: [],
              selection_rule: "approved_plan_technical_selection_v1",
              execution: {
                ...voice,
                mode_id: "speech",
                speaker_asset_version_id: "speaker-version",
              },
            },
      ];
      episode.generation_facts.dialogue = {
        model_id: "speech-model",
        model_revision: null,
        binding_id: "voice-binding",
        connection_revision_id: "connection-version",
        credential_revision_id: null,
        manifest_hash: "a".repeat(64),
        wire_fingerprint: "b".repeat(64),
        effective_prompt: episode.clips[0].subtitle,
        ...(narration
          ? {
              narration_scope: {
                episode_number: 1,
                segment_key: "dialogue",
                text_hash: "d".repeat(64),
                language: "zh-CN" as const,
                clip_ordinal: 1,
                clip_duration_seconds: 5,
                duration_policy: "fit_fixed_clip" as const,
              },
            }
          : {
              dialogue_speaker: {
                asset_id: "speaker-card",
                asset_version_id: "speaker-version",
                display_name: "小舟",
                version_number: 2,
              },
            }),
        voice_execution: {
          engine: "voice_model",
          voice: "narrator-a",
          rate_percent: 10,
          engine_version: "v1",
          output_format: "audio/wav",
          binding_id: "voice-binding",
          model_id: "speech-model",
        },
        egress: {
          mode: "current",
          policy_revision: 1,
          policy_revision_id: null,
          actual_processing_location: "external",
          destination_revision_id: "destination-version",
          destination_host: "speech.example",
          purpose: "voice_generation",
          required_purposes: [],
          payload_summary: { text_count: 1, reference_count: 0, file_count: 0, fragment_count: 0 },
          source_eligibility: {
            allowed: true,
            status: "no_source_inputs",
            eligibility_fingerprint: "c".repeat(64),
          },
          blockers: [],
        },
      };
      render(
        <UiProvider>
          <CompleteFilmPlanCard projectId="project-1" plan={plan} />
        </UiProvider>,
      );
      fireEvent.click(screen.getByRole("button", { name: "第 1 集 · 灯会1" }));
      fireEvent.click(screen.getByRole("button", { name: "本集故事与片段安排" }));
      expect(screen.getByText("使用本方案批准的新配音。")).toBeVisible();
      fireEvent.click(screen.getByRole("button", { name: "第 1 项生成 · speech-model" }));
      if (narration) {
        expect(screen.getByText("含 1 段中文旁白，不绑定角色。")).toBeVisible();
        expect(screen.getByText(/中文旁白 · 第 1 段，/)).toBeVisible();
        expect(screen.queryByText("第 1 场 · 第 1 镜配音")).not.toBeInTheDocument();
        expect(screen.queryByText(/说话人：/)).not.toBeInTheDocument();
      } else {
        expect(screen.getByText("第 1 场 · 第 1 镜配音")).toBeVisible();
        expect(screen.getByText("说话人：小舟（角色版本 2）")).toBeVisible();
      }
      expect(screen.getByText("音色 narrator-a，语速调整 10%，输出 WAV。")).toBeVisible();
      expect(screen.getByText(episode.clips[0].subtitle, { selector: ".pre-wrap" })).toBeVisible();
      expect(screen.getByText(/本次预计新增 1 次供应商操作/)).toBeVisible();
    },
  );

  it("shows selected audio while keeping the visual source label", () => {
    const plan = fixture();
    plan.episodes[0].clips[0].audio_source = {
      kind: "asset_version",
      asset_id: "voice-asset",
      asset_version_id: "voice-version",
      asset_version_reference_id: "voice-reference",
    };
    plan.episodes[0].source_facts.unshift({
      clip_id: "film-clip-1",
      role: "audio",
      artifact_id: "voice-artifact",
      artifact_hash: "b".repeat(64),
      media_kind: "audio",
      display_name: "已选音轨",
    });
    render(
      <UiProvider>
        <CompleteFilmPlanCard projectId="project-1" plan={plan} />
      </UiProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "第 1 集 · 灯会1" }));
    fireEvent.click(screen.getByRole("button", { name: "本集故事与片段安排" }));
    expect(screen.getByText("本集素材1")).toBeVisible();
    expect(screen.getByText("使用已确认的固定版本音轨。")).toBeVisible();
  });

  it.each(["current", "replaced"] as const)(
    "binds a rejection in the director conversation to the %s review evidence",
    async (evidence) => {
      const plan = fixture();
      plan.episodes[0].steps.unshift({
        key: "adopt_media",
        flow_key: "episode-1-video",
        status: "waiting_user",
        retryable: false,
        review_target: {
          shot_id: "shot-1",
          artifact_id: "candidate-1",
          stage: "video",
          reason: "REVIEW_REQUIRED",
          review_node_run_id: "review-1",
        },
      });
      const summary = vi.spyOn(reviewApi, "fetchReviewSummary").mockResolvedValue({
        review_node_run_id: evidence === "current" ? "review-1" : "review-2",
        review_artifact_id: "evidence",
        shot_version: 3,
      } as reviewApi.ReviewSummaryRead);
      const record = vi.spyOn(reviewApi, "createReviewDecision").mockResolvedValue({
        decision: "rejected",
      } as reviewApi.ReviewDecisionRead);
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      render(
        <QueryClientProvider client={client}>
          <UiProvider>
            <CompleteFilmPlanCard projectId="project-1" plan={plan} allowActions />
          </UiProvider>
        </QueryClientProvider>,
      );
      fireEvent.click(screen.getByRole("button", { name: "查看这次候选并作出审片决定" }));
      expect(screen.getByLabelText("本次制作的视频候选")).toHaveAttribute(
        "src",
        "/api/v1/projects/project-1/artifacts/candidate-1/content",
      );
      expect(screen.queryByRole("button", { name: "通过并设为正式" })).not.toBeInTheDocument();
      await waitFor(() =>
        expect(summary).toHaveBeenCalledWith(
          "project-1",
          "shot-1",
          "candidate-1",
          "video_drift",
          "formal_video",
        ),
      );
      fireEvent.change(screen.getByRole("textbox", { name: "视频审片判断理由" }), {
        target: { value: "画面不符" },
      });
      const reject = screen.getByRole("button", { name: "拒绝此素材" });
      if (evidence === "replaced") {
        expect(await screen.findByText("审片证据已变化，请重新读取当前制作目标。")).toBeVisible();
        expect(reject).toBeDisabled();
        expect(record).not.toHaveBeenCalled();
      } else {
        await waitFor(() => expect(reject).toBeEnabled());
        fireEvent.click(reject);
        await waitFor(() =>
          expect(record).toHaveBeenCalledExactlyOnceWith(
            "project-1",
            "shot-1",
            {
              artifact_id: "candidate-1",
              review_node_run_id: "review-1",
              review_kind: "video_drift",
              decision: "rejected",
              reason: "画面不符",
              expected_shot_version: 3,
            },
            expect.any(String),
          ),
        );
      }
    },
  );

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
    function content(allowActions: boolean) {
      return (
        <QueryClientProvider client={client}>
          <UiProvider>
            <CompleteFilmPlanCard projectId="project-1" plan={plan} allowActions={allowActions} />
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

  it("shows a scene-version change and its separate cross-episode findings in the plan revision", () => {
    const revision: components["schemas"]["FilmRevisionDiff"] = {
      base: {
        kind: "accepted",
        plan_id: "confirmed-plan",
        plan_revision: 2,
        plan_hash: "a".repeat(64),
        run_revision: 4,
      },
      changes: [
        {
          kind: "replace_generation",
          episode_number: 1,
          generation_key: "bridge",
          before: { hash: "b".repeat(64), summary: "旧版场景参考", truncated: false },
          after: { hash: "c".repeat(64), summary: "新版场景参考", truncated: false },
        },
      ],
      affected_generation_keys: { "1": ["bridge"] },
      preserved_episode_numbers: [2, 3],
      provider_calls: { before_total: 2, after_total: 3, before_new: 0, after_new: 1 },
      scene_version_impacts: [
        {
          asset_id: "bridge-scene",
          display_name: "古桥",
          previous_version_number: 2,
          next_version_id: "v3",
          next_version_number: 3,
          works: [
            {
              title: "入夜以后",
              changed_episode_numbers: [1],
              proven_uses: [{ episode_number: 2, clip_ordinals: [1] }],
              review_episode_numbers: [3],
            },
          ],
        },
      ],
    };
    render(
      <UiProvider>
        <QueryClientProvider client={new QueryClient()}>
          <FilmPlanRevision projectId="project-1" runId="run" revision={revision} />
        </QueryClientProvider>
      </UiProvider>,
    );
    expect(screen.getByText(/古桥：版本 2.*版本 3/)).toBeVisible();
    expect(screen.getByText("本次只在以下各集更换这个场景版本：第 1 集。")).toBeVisible();
    expect(screen.getByText("第 2 集已使用旧版场景图（片段 1）。")).toBeVisible();
    expect(screen.getByText("仍需核对：第 3 集。")).toBeVisible();
    expect(screen.getByText(/未改动：第 2 集、第 3 集/)).toBeVisible();
  });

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
    plan.episodes[0].retained_delivery = {
      episode_number: 1,
      episode_id: "episode-1",
      edit_session_id: "old-edit-session",
      timeline_version: 1,
      timeline_hash: "a".repeat(64),
      export_id: "old-export",
      render_node_run_id: "old-render",
      mp4_artifact_id: "old-video",
      mp4_content_hash: "b".repeat(64),
      srt_artifact_id: "old-subtitle",
      srt_content_hash: "c".repeat(64),
    };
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
    expect(screen.getByLabelText("第 1 集成片播放器").querySelector("track")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "第 2 集 · 灯会2" }));
    expect(screen.getAllByRole("link", { name: "下载本集 MP4" })).toHaveLength(1);
  });
});
