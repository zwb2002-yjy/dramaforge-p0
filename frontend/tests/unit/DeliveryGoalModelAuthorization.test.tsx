import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { UiProvider } from "../../src/components/ui";
import { ConversationGoalCard } from "../../src/features/director/DeliveryGoals";
import { setSelectedWorkspaceId } from "../../src/lib/navigationPreferences";
import type { components } from "../../src/shared/api/generated";
import { selectValue } from "./selectValue";

type Schema = components["schemas"];
const goalPath = "/api/v1/projects/project/director/master-runs/run";
const flowKey = "complete_film.media.1.motion";
const digest = "a".repeat(64);
const run: Schema["RunRead"] = {
  id: "run",
  project_id: "project",
  source_thread_id: "thread",
  origin_turn_id: "origin",
  goal: "灯会宣传片",
  status: "paused",
  desired_state: "pause",
  revision: 7,
  control_epoch: 3,
  current_plan_id: "original",
  current_plan_revision: 4,
  wait_reason: null,
  deadline_at: null,
  finished_at: null,
  archived_at: null,
  progress: { completed_steps: 2, required_steps: 6 },
  unresolved_external_count: 0,
  available_actions: ["resume", "cancel"],
};
const base: Schema["FilmRevisionBase"] = {
  kind: "accepted",
  plan_id: "original",
  plan_revision: 4,
  plan_hash: digest,
  run_revision: 7,
};

function filmPlan(revised: boolean): Schema["PlanRead"] {
  const id = revised ? "preview" : "original";
  const binding = revised ? "new-binding" : "old-binding";
  const shot = { scene_number: 1, shot_number: 2 };
  const first = {
    generation_key: "frame",
    role: "first_frame",
    source: "approved_plan_formal_keyframe",
  } as const;
  const egress = (
    purpose: "video_generation" | "image_generation",
    host: string,
    referenceCount: number,
  ): Schema["EgressPreview"] => ({
    mode: "allowlisted",
    policy_revision: 7,
    policy_revision_id: "policy-7",
    actual_processing_location: "external",
    destination_revision_id: host,
    destination_host: host,
    purpose,
    required_purposes: [purpose],
    payload_summary: {
      text_count: 1,
      reference_count: referenceCount,
      file_count: 0,
      fragment_count: 0,
    },
    source_eligibility: {
      allowed: true,
      status: "no_source_inputs",
      eligibility_fingerprint: digest,
    },
    blockers: [],
  });
  return {
    id,
    master_run_id: "run",
    revision: revised ? 5 : 4,
    schema_version: "complete_film_plan_v1",
    plan_hash: revised ? "b".repeat(64) : digest,
    decision_ref: "decision-" + id,
    proposal_id: "proposal-" + id,
    created_at: "2026-12-19T00:00:00Z",
    decision_status: revised ? "pending" : "accepted",
    source_evidence_redacted: false,
    plan_data: {
      decision_basis: {
        current_plan_id: "original",
        current_plan_revision: 4,
        expected_run_revision: 7,
        expected_control_epoch: 3,
      },
      ...(revised && { supersedes_plan_id: "original" }),
    },
    ...(revised && {
      film_revision: {
        base,
        changes: [
          {
            kind: "replace_generation",
            episode_number: 1,
            generation_key: "motion",
            before: { hash: digest, summary: "原视频模型连接", truncated: false },
            after: { hash: "b".repeat(64), summary: "新视频模型连接", truncated: false },
          },
        ],
        affected_generation_keys: { "1": ["motion"] },
        preserved_episode_numbers: [],
        provider_calls: { before_new: 1, after_new: 1, before_total: 2, after_total: 2 },
        model_choice_flow_key: flowKey,
      },
    }),
    complete_film: {
      title: "灯会宣传片",
      max_provider_calls: 2,
      new_provider_calls: 1,
      input_stale_reasons: [],
      story_step: {
        key: "apply_story",
        flow_key: "complete_film.story",
        status: "succeeded",
        retryable: false,
      },
      episodes: [
        {
          episode_number: 1,
          title: "灯廊",
          story_markdown: "# 第1集：灯廊",
          story_updates: [],
          clips: [
            {
              source: { kind: "generated_media", generation_key: "motion" },
              duration_seconds: 5,
              source_in_seconds: 0,
              subtitle: "",
            },
          ],
          generations: [
            {
              key: "frame",
              draft_shot: shot,
              selection_rule: "approved_plan_technical_selection_v1",
              execution: {
                stage: "image_keyframe",
                mode_id: "text_to_image",
                prompt: "点亮灯廊",
                requested_binding_id: "keyframe-binding",
                output: { aspect_ratio: "16:9" },
              },
            },
            {
              key: "motion",
              draft_shot: shot,
              selection_rule: "approved_plan_technical_selection_v1",
              first_frame: first,
              execution: {
                stage: "video",
                mode_id: "first_frame",
                prompt: "灯影沿水面缓慢流动",
                requested_binding_id: binding,
                output: { aspect_ratio: "16:9", duration_seconds: 5, resolution: "720P" },
              },
            },
          ],
          generation_facts: {
            frame: {
              model_id: "fixture/image",
              model_revision: "r1",
              binding_id: "keyframe-binding",
              connection_revision_id: "frame-connection",
              credential_revision_id: null,
              manifest_hash: digest,
              effective_prompt: "点亮灯廊",
              wire_fingerprint: digest,
              egress: egress("image_generation", "keyframes.invalid", 0),
            },
            motion: {
              model_id: "fixture/video",
              model_revision: "r1",
              binding_id: binding,
              connection_revision_id: binding + "-revision",
              credential_revision_id: null,
              manifest_hash: digest,
              effective_prompt: "灯影沿水面缓慢流动",
              wire_fingerprint: null,
              reference_scope: {
                ...first,
                max_count: 1,
                source_verified_at: "materialization",
                contracts_by_mime: { "image/png": "frame" },
                transport: "public_url",
                model_native_options: {},
              },
              egress: egress(
                "video_generation",
                revised ? "confirmed-receiver.invalid" : "old-receiver.invalid",
                1,
              ),
            },
          },
          source_facts: [],
          outputs: ["mp4"],
          changes: { story: "retain", editing: "create" },
          steps: [
            {
              key: "generate_media",
              generation_key: "frame",
              flow_key: "complete_film.media.1.frame",
              status: "succeeded",
              retryable: false,
              receipt: { node_run_id: "original-frame-run" },
            },
            {
              key: "generate_media",
              generation_key: "motion",
              flow_key: flowKey,
              status: "pending",
              retryable: false,
            },
          ],
        },
      ],
    },
  };
}

const json = (value: unknown, status = 200) =>
  new Response(JSON.stringify(value), { status, headers: { "Content-Type": "application/json" } });

afterEach(() => {
  setSelectedWorkspaceId(null);
  vi.restoreAllMocks();
});

it.each([false, true])(
  "discloses only the selected model's frozen recipient in final confirmation (stale: %s)",
  async (stale) => {
    setSelectedWorkspaceId("workspace");
    const proposal = filmPlan(true);
    let latest = filmPlan(false);
    let observedRun = run;
    const posts: { path: string; body: unknown }[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const path = String(input);
      if (init?.method === "POST") {
        posts.push({ path, body: JSON.parse(String(init.body)) });
        if (path === goalPath + "/plans/complete-film") {
          latest = proposal;
          return json(proposal, 201);
        }
        if (path === "/api/v1/projects/project/director/proposals/proposal-preview/apply") {
          latest = { ...proposal, decision_status: "accepted" };
          observedRun = {
            ...run,
            current_plan_id: proposal.id,
            current_plan_revision: proposal.revision,
            revision: 8,
            control_epoch: 4,
          };
          return json({ accepted: [proposal.decision_ref] });
        }
        throw new Error("Unexpected write: " + path);
      }
      if (path === goalPath) return json(observedRun);
      if (path === goalPath + "/plans?limit=1") return json([latest]);
      if (path === "/api/v1/auth/csrf") return json({ csrf_token: "test-csrf" });
      if (path === "/api/v1/workspaces/workspace/model-bindings") {
        return json(
          [
            ["old-binding", "原连接"],
            ["new-binding", "另一个连接"],
          ].map(([id, connection_name]) => ({
            id,
            connection_name,
            model_id: "fixture/video",
            media_type: "video",
            purpose: "video",
            enabled: true,
          })),
        );
      }
      throw new Error("Unexpected read: " + path);
    });

    render(
      <QueryClientProvider
        client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      >
        <UiProvider>
          <ConversationGoalCard
            projectId="project"
            threadId="thread"
            goalId="run"
            onDiscuss={vi.fn()}
          />
        </UiProvider>
      </QueryClientProvider>,
    );
    const card = within(await screen.findByRole("region", { name: "本次制作方案与进度" }));
    fireEvent.click(await card.findByRole("button", { name: "更换本次制作模型" }));
    await selectValue(card.getByLabelText("要调整的制作项"), flowKey);
    await selectValue(await card.findByLabelText("另一个已配置模型"), "new-binding");
    expect(posts).toEqual([]);
    fireEvent.click(card.getByRole("button", { name: "重新预览制作方案" }));
    const open = await card.findByRole("button", { name: /^确认更换计划$/ });
    await waitFor(() => expect(open).toBeEnabled());
    expect(posts).toEqual([
      {
        path: goalPath + "/plans/complete-film",
        body: {
          expected_run_revision: 7,
          base,
          model_choice: {
            episode_number: 1,
            generation_key: "motion",
            requested_binding_id: "new-binding",
          },
        },
      },
    ]);
    if (stale) {
      latest = {
        ...structuredClone(proposal),
        id: "other-preview",
        revision: 6,
        plan_hash: "c".repeat(64),
      };
      latest.complete_film!.episodes[0].generation_facts.motion.egress.destination_host =
        "different-unconfirmed.invalid";
    }
    fireEvent.click(open);

    const dialog = within(await screen.findByRole("dialog", { name: "核对制作授权" }));
    const scope = dialog.getByRole("region", { name: "本次发送范围" });
    await waitFor(() => expect(scope).toBeVisible());
    for (const text of [
      "confirmed-receiver.invalid",
      "外部处理",
      "视频生成",
      "参考素材 1 项",
      "策略版本 7",
    ]) {
      expect(scope).toHaveTextContent(text);
    }
    expect(scope).not.toHaveTextContent(
      /old-receiver\.invalid|keyframes\.invalid|different-unconfirmed\.invalid/,
    );
    expect(dialog.getByText("本次预计新增 1 次供应商操作，目标累计上限 2 次。")).toBeVisible();
    expect(posts).toHaveLength(1);
    const approve = dialog.getByRole("button", { name: /^确认更换计划$/ });
    if (stale) {
      expect(await dialog.findByText("计划或目标状态已变化，请返回核对。")).toBeVisible();
      expect(approve).toBeDisabled();
      expect(posts).toHaveLength(1);
      return;
    }
    await waitFor(() => expect(approve).toBeEnabled());
    fireEvent.click(approve);
    await waitFor(() => expect(posts).toHaveLength(2));
    expect(posts[1]).toEqual({
      path: "/api/v1/projects/project/director/proposals/proposal-preview/apply",
      body: {
        decisions: [{ item_id: "decision-preview", decision: "accepted" }],
        continue_after_apply: false,
      },
    });
  },
);
