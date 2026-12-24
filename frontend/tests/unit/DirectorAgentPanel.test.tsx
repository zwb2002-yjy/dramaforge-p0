import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AgentProposalCard } from "../../src/features/director/AgentProposalCard";
import { DirectorAgentPanel } from "../../src/features/director/DirectorAgentPanel";
import { getDirectorAgentRequest, type AgentTurnResult } from "../../src/features/director/api";
import { agentPanelStorageKey } from "../../src/features/director/agentPanelStorage";
import type { ShotLite } from "../../src/features/shots/api";
import { setSelectedWorkspaceId } from "../../src/lib/navigationPreferences";
import { queryKeys } from "../../src/lib/queryKeys";

const shot: ShotLite = {
  id: "shot-1",
  project_id: "project-1",
  scene_id: "scene-1",
  shot_number: 1,
  shot_type: "medium",
  camera_move: "static",
  visual_description: "Old bridge",
  dialogue: "",
  duration_seconds: "3",
  status: "draft",
  sort_order: 1,
  version: 5,
  director_state: {},
  image_prompt: "Old prompt",
  video_prompt: "Old video",
  formal_keyframe_artifact_id: null,
  formal_video_artifact_id: null,
  formal_composite_artifact_id: null,
};
const user = { id: "user-1", email: "owner@example.com", display_name: "Owner" };
const result: AgentTurnResult = {
  turn_id: "turn-1",
  thread_id: "thread-1",
  status: "completed",
  assistant_message_id: "answer-1",
  transport_status: "succeeded",
  retry_candidate: false,
  submission_check: null,
  next_step: null,
  proposal_ids: ["proposal-1"],
  stop_reason: "completed",
  usage: {},
  model_calls: 2,
  tool_calls: 1,
  version: 4,
};
const turn = {
  id: "turn-1",
  thread_id: "thread-1",
  turn_kind: "agent",
  request_key: "saved-request",
  status: "completed",
  revision: 4,
  output_snapshot: { proposal_ids: ["proposal-1"] },
};
const proposal = {
  id: "proposal-1",
  project_id: "project-1",
  thread_id: "thread-1",
  scope_type: "shot",
  scope_entity_id: "shot-1",
  status: "pending",
  items: [
    {
      id: "item-1",
      command: "shot.update_image_prompt",
      payload: { shot_id: "shot-1", image_prompt: "New prompt" },
      expected_target_version: 5,
      status: "pending",
      rationale: "Keep the documented arches.",
      benefit: "",
      cost: "",
      risk: "",
      impact: "",
    },
  ],
};
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
const acceptance = (requestKey: string) => ({
  thread_id: "thread-1",
  turn_id: "turn-1",
  user_message_id: "user-message-1",
  master_run_id: null,
  status: "queued",
  accepted_revision: 1,
  read_url: `/api/v1/projects/project-1/director/threads/thread-1/requests?request_key=${encodeURIComponent(requestKey)}`,
  request_key: requestKey,
});

type ProposalItemInput = {
  id: string;
  command: string;
  payload: Record<string, unknown>;
  expected_target_version: number | null;
  rationale?: string;
  impact?: string;
};

function setup({
  restored = false,
  receiptErrorStatus,
  applyConflict = false,
  running = false,
  applyStale = false,
  applyLost = false,
  items,
  applyFailure,
  proposalScopeType = "shot",
  proposalScopeId = shot.id,
}: {
  restored?: boolean;
  receiptErrorStatus?: number;
  applyConflict?: boolean;
  running?: boolean;
  applyStale?: boolean;
  applyLost?: boolean;
  items?: ProposalItemInput[];
  applyFailure?: string;
  proposalScopeType?: string;
  proposalScopeId?: string;
} = {}) {
  const calls: { path: string; method: string; body: Record<string, unknown> }[] = [];
  const known = restored || running;
  let outcome: typeof result | null = running
    ? { ...result, status: "thinking", proposal_ids: [] }
    : restored
      ? { ...result }
      : null;
  let currentProposal = {
    ...structuredClone(proposal),
    scope_type: proposalScopeType,
    scope_entity_id: proposalScopeId,
    items: (items ?? structuredClone(proposal).items).map((item) => ({
      rationale: "Keep the documented arches.",
      benefit: "",
      cost: "",
      risk: "",
      impact: "",
      status: "pending",
      ...item,
    })),
  };
  const requestKey = "saved-request";
  const fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    const method = init?.method ?? "GET";
    const body = init?.body ? JSON.parse(String(init.body)) : {};
    calls.push({ path, method, body });
    if (path.includes("/auth/me")) return json(user);
    if (path.includes("/auth/csrf")) return json({ csrf_token: "csrf" });
    if (path.includes("/director/turns?") && method === "GET") {
      const scope = new URL(path, "https://test.invalid").searchParams.get("scope_entity_id");
      return json(
        known && scope === shot.id
          ? [
              {
                ...turn,
                request_key: requestKey,
                status: outcome?.status ?? "thinking",
                wait_reason: outcome?.stop_reason ?? null,
                transport_status: outcome?.transport_status ?? "submission_started",
                output_snapshot: { proposal_ids: outcome?.proposal_ids ?? [] },
              },
            ]
          : [],
      );
    }
    if (path.includes("/threads/thread-1/requests?"))
      return outcome
        ? json({ acceptance: acceptance(requestKey), turn: outcome })
        : json(
            { code: "AGENT_REQUEST_NOT_FOUND", detail: "Not yet visible" },
            receiptErrorStatus ?? 404,
          );
    if (path.includes("/threads/thread-1?"))
      return json({
        id: "thread-1",
        scope_type: "shot",
        scope_entity_id: shot.id,
        messages: outcome
          ? [
              {
                id: "answer-1",
                turn_id: "turn-1",
                role: "assistant",
                content: "Review this proposal.",
                created_at: "2026-11-11T00:00:00Z",
              },
            ]
          : [],
        offset: 0,
        limit: 20,
        total: outcome ? 1 : 0,
        has_more: false,
        has_previous: false,
      });
    if (path.includes("/turns/turn-1/tools?"))
      return json({ turn_id: "turn-1", offset: 0, limit: 20, tools: [] });
    if (path.endsWith("/proposals/proposal-1")) return json(currentProposal);
    if (path.endsWith("/proposals/proposal-1/apply")) {
      if (applyConflict) return json({ detail: "Shot version changed", code: "CONFLICT" }, 409);
      if (applyStale) {
        currentProposal = {
          ...currentProposal,
          status: "decided",
          items: currentProposal.items.map((item) => ({
            ...item,
            status: "stale",
          })),
        };
        return json({
          accepted: [],
          rejected: [],
          failed: [{ item_id: "item-1", error: "stale" }],
        });
      }
      const decisions = body.decisions as { item_id: string; decision: string }[];
      if (applyFailure)
        return json({
          accepted: [],
          rejected: [],
          failed: [{ item_id: decisions[0].item_id, error: applyFailure }],
        });
      const next = currentProposal.items.map((item) => ({
        ...item,
        status: decisions.find((decision) => decision.item_id === item.id)?.decision ?? item.status,
      }));
      currentProposal = {
        ...currentProposal,
        status: next.some((item) => item.status === "pending") ? "pending" : "applied",
        items: next,
      };
      if (applyLost) throw new TypeError("Apply receipt was lost after commit");
      return json({
        accepted: decisions.filter((d) => d.decision === "accepted").map((d) => d.item_id),
        rejected: decisions.filter((d) => d.decision === "rejected").map((d) => d.item_id),
        failed: [],
      });
    }
    if (path.endsWith("/agent/turns/turn-1/stop")) {
      outcome = { ...result, status: "cancelled", proposal_ids: [], stop_reason: "user_stop" };
      return json(outcome);
    }
    throw new Error(`Unexpected ${method} ${path}`);
  });
  vi.stubGlobal("fetch", fetcher);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const applied = vi.fn();
  const view = (dirty = false, target = shot) => (
    <QueryClientProvider client={client}>
      <DirectorAgentPanel projectId="project-1" shot={target} dirty={dirty} onApplied={applied} />
    </QueryClientProvider>
  );
  return {
    calls,
    fetcher,
    client,
    applied,
    view,
    complete: () => {
      outcome = { ...result };
    },
    setOutcome: (value: typeof result) => {
      outcome = value;
    },
    unknown: () => {
      outcome = {
        ...result,
        status: "failed",
        proposal_ids: [],
        stop_reason: "unknown_submission",
        transport_status: "unknown_submission",
      };
    },
  };
}

beforeEach(() => {
  sessionStorage.clear();
  localStorage.clear();
  setSelectedWorkspaceId("workspace-1");
});
afterEach(() => {
  vi.unstubAllGlobals();
});

function seedPending() {
  const key = agentPanelStorageKey("user-1", "workspace-1", "project-1", "shot-1");
  sessionStorage.setItem(
    key,
    JSON.stringify({
      draft: "Historical instruction",
      pending: { threadId: "thread-1", requestKey: "saved-request" },
    }),
  );
  return key;
}

/** Receipt reads for a stored request identity; a replay would be a POST instead. */
function receiptReads(world: ReturnType<typeof setup>, requestKey = "saved-request") {
  return world.calls.filter(
    (call) =>
      call.method === "GET" &&
      call.path.includes("/requests?") &&
      new URL(call.path, "https://test.invalid").searchParams.get("request_key") === requestKey,
  );
}
const posts = (world: ReturnType<typeof setup>) =>
  world.calls.filter((call) => call.method === "POST");

describe("DirectorAgentPanel", () => {
  it("reads an existing discussion and loads diagnostics only when opened", async () => {
    const world = setup({ restored: true });
    render(world.view());
    await screen.findByText("Review this proposal.");
    expect(await screen.findByTestId("director-agent-proposal")).toHaveTextContent(
      "第 1 镜 · 请逐项核对。待选建议尚未采纳，也没有据此生成或导出。",
    );
    expect(screen.getByTestId("director-agent-rationale")).toHaveTextContent(
      "Keep the documented arches.",
    );
    expect(screen.queryByRole("textbox", { name: "给导演的想法" })).not.toBeInTheDocument();
    expect(world.calls.some((call) => call.method !== "GET")).toBe(false);
    expect(world.calls.some((call) => call.path.includes("/tools?"))).toBe(false);
    fireEvent.click(screen.getByText("工具活动与诊断"));
    await waitFor(() =>
      expect(world.calls.some((call) => call.path.includes("/tools?"))).toBe(true),
    );
    expect(screen.getByTestId("director-agent-before")).toHaveTextContent("Old prompt");
    expect(screen.getByTestId("director-agent-after")).toHaveTextContent("New prompt");
  });

  it("keeps batch decisions in the original chat and protects a dirty target", async () => {
    const second = {
      id: "item-2",
      command: "shot.update_image_prompt",
      payload: {
        shot_id: "shot-2",
        image_prompt: "New prompt 2",
        prompt_basis: { shot_number: 2, scene_id: "scene-1", before: "Old prompt 2" },
      },
      expected_target_version: 5,
    };
    const world = setup({
      restored: true,
      proposalScopeType: "scene",
      proposalScopeId: "scene-1",
      items: [
        {
          id: "item-1",
          command: "shot.update_image_prompt",
          payload: {
            shot_id: "shot-1",
            image_prompt: "New prompt 1",
            prompt_basis: { shot_number: 1, scene_id: "scene-1", before: "Old prompt" },
          },
          expected_target_version: 5,
        },
        second,
      ],
    });
    const panel = (target?: ShotLite, dirty = false) => (
      <QueryClientProvider client={world.client}>
        <AgentProposalCard
          proposalId="proposal-1"
          projectId="project-1"
          shot={target}
          dirty={dirty}
          threadId="thread-1"
          queryPrefix={["multi-shot-proposal"]}
          enabled
          onApplied={world.applied}
          onReadRefresh={async () => {}}
          hideOtherScopes
          promptOnly
        />
      </QueryClientProvider>
    );
    const { rerender } = render(panel(shot, true));
    await screen.findByText("New prompt 2");
    expect(screen.getByTestId("director-agent-proposal")).toHaveTextContent("已核对 2 个镜头");
    expect(screen.getByTestId("director-agent-proposal")).toHaveTextContent("Old prompt 2");
    expect(screen.getByRole("button", { name: "采纳第 1 镜" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "采纳第 2 镜" }));
    expect(world.calls.some((call) => call.path.endsWith("/apply"))).toBe(false);

    rerender(panel());
    expect(await screen.findByTestId("director-agent-proposal")).toHaveTextContent("New prompt 1");
    expect(screen.getByTestId("director-agent-proposal")).toHaveTextContent("Old prompt 2");
    expect(screen.getByRole("button", { name: "采纳第 2 镜" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    fireEvent.click(screen.getByRole("button", { name: "确认所选决定（1）" }));
    expect(await screen.findByText("已采纳")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "采纳第 1 镜" })).toBeEnabled();
    expect(world.calls.find((call) => call.path.endsWith("/apply"))?.body).toEqual({
      decisions: [{ item_id: "item-2", decision: "accepted" }],
      continue_after_apply: false,
    });
  });
  it("stops at a pending proposal without offering to cancel or continuing the turn", async () => {
    const world = setup({ restored: true });
    seedPending();
    world.setOutcome({ ...result, status: "awaiting_user" });
    render(world.view());
    await screen.findByTestId("director-agent-proposal");
    expect(screen.getByTestId("director-agent-status")).toHaveTextContent("等你确认");
    expect(screen.queryByTestId("director-agent-stop")).toBeNull();
    expect(posts(world)).toHaveLength(0);
  });

  it("reads a stored request across remount without sending it again", async () => {
    const world = setup();
    seedPending();
    const first = render(world.view());
    await screen.findByTestId("director-agent-refresh");
    await waitFor(() => expect(receiptReads(world).length).toBeGreaterThan(0));
    expect(screen.queryByRole("region", { name: "旧镜头未发草稿" })).not.toBeInTheDocument();
    first.unmount();
    world.calls.length = 0;
    render(world.view());
    // A reloaded panel keeps observing the stored receipt instead of sending the request again.
    await waitFor(() => expect(receiptReads(world).length).toBeGreaterThan(0));
    expect(screen.queryByRole("region", { name: "旧镜头未发草稿" })).not.toBeInTheDocument();
    expect(posts(world)).toHaveLength(0);
    world.complete();
    fireEvent.click(await screen.findByTestId("director-agent-refresh"));
    await screen.findByTestId("director-agent-proposal");
    expect(posts(world)).toHaveLength(0);
  });

  it.each([400, 401, 403, 409, 422])(
    "preserves a historic pending identity when the receipt read returns HTTP %s",
    async (status) => {
      const world = setup({ receiptErrorStatus: status });
      seedPending();
      const first = render(world.view());
      expect(await screen.findByRole("alert")).toBeVisible();
      expect(screen.getByTestId("director-agent-status")).toHaveTextContent("提交结果待核对");
      expect(posts(world)).toHaveLength(0);
      first.unmount();
      world.calls.length = 0;
      render(world.view());
      // The failed read does not drop the pending identity: the reload reads it again.
      await waitFor(() => expect(receiptReads(world).length).toBeGreaterThan(0));
      expect(screen.queryByRole("region", { name: "旧镜头未发草稿" })).not.toBeInTheDocument();
      expect(posts(world)).toHaveLength(0);
    },
  );

  it("keeps a historic unknown-submission receipt without replaying its POST", async () => {
    const world = setup();
    seedPending();
    world.unknown();
    render(world.view());
    await waitFor(() =>
      expect(screen.getByTestId("director-agent-status")).toHaveTextContent("提交状态待核实"),
    );
    expect(posts(world)).toHaveLength(0);
    // An unresolved submission stays pending: the draft is not offered as a new send,
    expect(screen.queryByRole("region", { name: "旧镜头未发草稿" })).not.toBeInTheDocument();
    world.calls.length = 0;
    fireEvent.click(screen.getByTestId("director-agent-refresh"));
    // and a manual status check only re-reads the same receipt.
    await waitFor(() => expect(receiptReads(world).length).toBeGreaterThan(0));
    expect(posts(world)).toHaveLength(0);
  });

  it("marks a cancelled turn that still shows an in-flight submission for review", async () => {
    const world = setup();
    seedPending();
    world.setOutcome({
      ...result,
      status: "cancelled",
      proposal_ids: [],
      stop_reason: "user_stop",
      transport_status: "submission_started",
    });
    render(world.view());
    await waitFor(() =>
      expect(screen.getByTestId("director-agent-status")).toHaveTextContent("提交状态待核实"),
    );
    expect(posts(world)).toHaveLength(0);
  });

  it("does not call an active in-flight submission indeterminate", async () => {
    const world = setup({ running: true });
    seedPending();
    render(world.view());
    await waitFor(() =>
      expect(screen.getByTestId("director-agent-status")).toHaveTextContent("导演分析中"),
    );
    expect(screen.getByTestId("director-agent-status")).not.toHaveTextContent("提交状态待核实");
  });

  it.each([
    ["context_limit", "请聚焦一个场景或镜头"],
    ["model_call_limit", "可以把想继续讨论的内容发给导演"],
    ["tool_call_limit", "可以继续核对下一项"],
    ["model_output_truncated", "请导演从上一段继续"],
    ["DIRECTOR_TOKEN_CONTEXT_LIMIT", "请聚焦一个场景或镜头"],
    ["DIRECTOR_MODEL_CONTEXT_UNKNOWN", "导演暂时连不上所选模型"],
    ["DIRECTOR_TOKEN_COUNTER_UNVERIFIED", "导演暂时连不上所选模型"],
    ["DIRECTOR_TOKEN_CONTENT_UNSUPPORTED", "所选模型读不了这份附件"],
    ["DIRECTOR_CONTEXT_CONTRACT_STALE", "所选模型的设置已更新"],
    ["DIRECTOR_TOKEN_COUNT_UNAVAILABLE", "导演暂时连不上所选模型"],
  ])("explains %s without replaying the request or clearing its draft", async (reason, advice) => {
    const world = setup({ restored: true });
    seedPending();
    world.setOutcome({ ...result, status: "failed", proposal_ids: [], stop_reason: reason });
    render(world.view());
    expect(await screen.findByRole("alert")).toHaveTextContent(advice);
    // Settling the failed turn keeps the stored draft offered as an unsent draft.
    expect(await screen.findByRole("region", { name: "旧镜头未发草稿" })).toHaveTextContent(
      "Historical instruction",
    );
    expect(world.calls.some((call) => call.method !== "GET")).toBe(false);
  });

  it("explains the scoped historical failure when there is no stored request", async () => {
    const world = setup({ restored: true });
    world.setOutcome({
      ...result,
      status: "failed",
      proposal_ids: [],
      stop_reason: "context_limit",
    });
    render(world.view());
    expect(await screen.findByRole("alert")).toHaveTextContent("请聚焦一个场景或镜头");
    expect(world.calls.some((call) => call.path.includes("/requests?"))).toBe(false);
    expect(world.calls.some((call) => call.method !== "GET")).toBe(false);
  });

  it.each<[NonNullable<AgentTurnResult["memory_status"]>, string]>([
    ["updated", "讨论记录已更新"],
    ["invalid", "本轮讨论记录未能更新。先前的讨论仍可查看"],
    ["missing", "本轮未更新讨论记录，可从对话历史回读"],
  ])("shows the actual %s memory result without another request", async (memoryStatus, text) => {
    const world = setup({ restored: true });
    seedPending();
    world.setOutcome({ ...result, proposal_ids: [], memory_status: memoryStatus });
    render(world.view());
    expect(await screen.findByText(new RegExp(text))).toBeInTheDocument();
    expect(world.calls.some((call) => call.method !== "GET")).toBe(false);
  });

  it("prioritizes an unknown submission over advice to send a smaller request", async () => {
    const world = setup({ restored: true });
    seedPending();
    world.setOutcome({
      ...result,
      status: "failed",
      proposal_ids: [],
      stop_reason: "context_limit",
      transport_status: "unknown_submission",
    });
    render(world.view());
    await waitFor(() =>
      expect(screen.getByTestId("director-agent-status")).toHaveTextContent("请勿重复发送"),
    );
    expect(screen.queryByText(/请聚焦一个场景或镜头/)).not.toBeInTheDocument();
    // The submission stays unresolved: the draft is not offered as a new send,
    expect(screen.queryByRole("region", { name: "旧镜头未发草稿" })).not.toBeInTheDocument();
    world.calls.length = 0;
    fireEvent.click(screen.getByTestId("director-agent-refresh"));
    // and a status check only re-reads the same receipt.
    await waitFor(() => expect(receiptReads(world).length).toBeGreaterThan(0));
    expect(posts(world)).toHaveLength(0);
  });

  it("blocks Apply on a dirty shot and supports explicit rejection", async () => {
    const world = setup({ restored: true, applyConflict: true });
    const rendered = render(world.view(true));
    await screen.findByTestId("director-agent-proposal");
    expect(screen.getByTestId("director-agent-apply")).toBeDisabled();
    expect(screen.getByTestId("director-agent-reject")).not.toBeDisabled();
    rendered.rerender(world.view(false));
    fireEvent.click(screen.getByTestId("director-agent-apply"));
    await screen.findByText(/未覆盖你的输入/);
    expect(world.applied).not.toHaveBeenCalled();
    expect(world.calls.find((call) => call.path.endsWith("/apply"))?.body).toEqual({
      decisions: [{ item_id: "item-1", decision: "accepted" }],
      continue_after_apply: false,
    });
  });

  it("renders a story command with a Chinese label, bounded parameters and an enabled accept", async () => {
    const world = setup({
      restored: true,
      items: [
        {
          id: "item-1",
          command: "story.upsert_shot",
          expected_target_version: 5,
          payload: {
            episode_number: 1,
            scene_number: 2,
            shot_number: 3,
            visual_description: "New bridge over the canal",
            duration_seconds: 4,
            director_state: { private_note: "never rendered" },
            _film_story_update: { raw_text: "private source" },
          },
        },
      ],
    });
    render(world.view());
    await screen.findByTestId("director-agent-proposal");
    expect(screen.getByText("新建或更新镜头")).toBeInTheDocument();
    const summary = screen.getByTestId("director-agent-payload");
    expect(summary).toHaveTextContent("镜头序号");
    expect(summary).toHaveTextContent("New bridge over the canal");
    expect(summary).not.toHaveTextContent("never rendered");
    expect(summary).not.toHaveTextContent("private source");
    const apply = screen.getByTestId("director-agent-apply");
    expect(apply).not.toBeDisabled();
    fireEvent.click(apply);
    await waitFor(() =>
      expect(world.calls.some((call) => call.path.endsWith("/apply"))).toBe(true),
    );
    expect(world.calls.find((call) => call.path.endsWith("/apply"))?.body).toEqual({
      decisions: [{ item_id: "item-1", decision: "accepted" }],
      continue_after_apply: false,
    });
  });

  it("renders a shot_reference command with an enabled accept path", async () => {
    const world = setup({
      restored: true,
      items: [
        {
          id: "item-1",
          command: "shot_reference.add",
          expected_target_version: null,
          payload: {
            shot_id: "shot-1",
            asset_id: "11111111-2222-3333-4444-555555555555",
            purpose: "character_reference",
          },
        },
      ],
    });
    render(world.view());
    await screen.findByTestId("director-agent-proposal");
    expect(screen.getByText("添加镜头参考")).toBeInTheDocument();
    const summary = screen.getByTestId("director-agent-payload");
    expect(summary).toHaveTextContent("character_reference");
    expect(summary).toHaveTextContent("11111111…");
    const apply = screen.getByTestId("director-agent-apply");
    expect(apply).not.toBeDisabled();
    fireEvent.click(apply);
    await waitFor(() =>
      expect(world.calls.some((call) => call.path.endsWith("/apply"))).toBe(true),
    );
    expect(world.calls.find((call) => call.path.endsWith("/apply"))?.body).toEqual({
      decisions: [{ item_id: "item-1", decision: "accepted" }],
      continue_after_apply: false,
    });
  });

  it("shows exact before and after speakers without applying on read", async () => {
    const world = setup({
      restored: true,
      items: [
        {
          id: "item-1",
          command: "shot.update_director_state",
          expected_target_version: 5,
          payload: {
            shot_id: "shot-1",
            dialogue_speaker_change: {
              before: [{ display_name: "小舟", version_number: 1 }],
              after: { display_name: "阿岚", version_number: 2 },
              dialogue: "灯已经挂好了。",
            },
          },
        },
      ],
    });
    render(world.view());
    await screen.findByTestId("director-agent-proposal");
    expect(screen.getByText("安排对白说话人")).toBeVisible();
    expect(screen.getByText("现在：小舟（角色版本 1）")).toBeVisible();
    expect(screen.getByText("建议改为：阿岚（角色版本 2）")).toBeVisible();
    expect(world.calls.some((call) => call.method === "POST")).toBe(false);
    fireEvent.click(screen.getByTestId("director-agent-apply"));
    await waitFor(() =>
      expect(world.calls.find((call) => call.path.endsWith("/apply"))?.body).toEqual({
        decisions: [{ item_id: "item-1", decision: "accepted" }],
        continue_after_apply: false,
      }),
    );
  });

  it("keeps a stale speaker choice on the current shot without requesting a new suggestion", async () => {
    const world = setup({
      items: [
        {
          id: "item-1",
          command: "shot.update_director_state",
          expected_target_version: 4,
          payload: {
            shot_id: "shot-1",
            dialogue_speaker_change: {
              before: [{ display_name: "小舟", version_number: 1 }],
              after: { display_name: "阿岚", version_number: 2 },
              dialogue: "灯已经挂好了。",
            },
          },
        },
      ],
    });
    const proposeAgain = vi.fn();
    render(
      <QueryClientProvider client={world.client}>
        <AgentProposalCard
          projectId="project-1"
          threadId="thread-1"
          proposalId="proposal-1"
          shot={shot}
          dirty={false}
          enabled
          queryPrefix={["speaker-approval-test"]}
          onReadRefresh={async () => {}}
          onApplied={world.applied}
          onRegenerate={proposeAgain}
        />
      </QueryClientProvider>,
    );
    await screen.findByTestId("director-agent-proposal");
    expect(screen.getByTestId("director-agent-apply")).toBeDisabled();
    expect(screen.getByTestId("director-agent-stale")).toHaveTextContent(
      "请在当前镜头重新选择说话人",
    );
    expect(screen.queryByRole("button", { name: "基于最新版本重新生成" })).not.toBeInTheDocument();
    expect(proposeAgain).not.toHaveBeenCalled();
    expect(world.calls.some((call) => call.method === "POST")).toBe(false);
  });

  it("keeps a stale shot-targeted item blocked until the shot is re-read", async () => {
    const world = setup({
      restored: true,
      items: [
        {
          id: "item-1",
          command: "shot.update_director_state",
          expected_target_version: 4,
          payload: { shot_id: "shot-1", director_state: { mood: "calm" } },
        },
      ],
    });
    render(world.view());
    await screen.findByTestId("director-agent-proposal");
    expect(screen.getByTestId("director-agent-apply")).toBeDisabled();
    expect(screen.getByTestId("director-agent-stale")).toHaveTextContent("镜头版本已变化");
    expect(screen.getByTestId("director-agent-reject")).not.toBeDisabled();
    expect(world.calls.some((call) => call.method === "POST")).toBe(false);
  });

  it("blocks a shot-targeted story command while the shot editor is dirty", async () => {
    const world = setup({
      restored: true,
      items: [
        {
          id: "item-1",
          command: "story.delete_shot",
          expected_target_version: 5,
          payload: { episode_number: 1, scene_number: 2, shot_number: 1 },
        },
      ],
    });
    render(world.view(true));
    await screen.findByTestId("director-agent-proposal");
    expect(screen.getByTestId("director-agent-apply")).toBeDisabled();
    expect(world.calls.some((call) => call.method === "POST")).toBe(false);
  });

  it("relies on backend version revalidation for another entity and shows its reason", async () => {
    const world = setup({
      restored: true,
      applyFailure: "scene version mismatch: proposal is stale",
      items: [
        {
          id: "item-1",
          command: "scene.update_design",
          expected_target_version: 7,
          payload: { scene_id: "scene-9", design_state: { palette: "dusk" } },
        },
      ],
    });
    render(world.view());
    await screen.findByTestId("director-agent-proposal");
    expect(screen.getByTestId("director-agent-unverified")).toHaveTextContent("后端核对");
    const apply = screen.getByTestId("director-agent-apply");
    expect(apply).not.toBeDisabled();
    fireEvent.click(apply);
    expect(await screen.findByRole("alert")).toHaveTextContent("scene version mismatch");
    expect(world.applied).not.toHaveBeenCalled();
  });

  it("bounds a large source payload instead of dumping it into the preview", async () => {
    const world = setup({
      restored: true,
      items: [
        {
          id: "item-1",
          command: "story.set_script_document",
          expected_target_version: null,
          payload: {
            filename: "draft.md",
            format: "md",
            raw_text: "SCENE 1. ".repeat(400),
            content_hash: "a".repeat(64),
          },
        },
      ],
    });
    render(world.view());
    await screen.findByTestId("director-agent-proposal");
    const summary = screen.getByTestId("director-agent-payload");
    expect(summary).toHaveTextContent("文件名");
    expect(summary).not.toHaveTextContent("SCENE 1.");
    expect(summary.textContent ?? "").not.toContain("a".repeat(64));
    expect((summary.textContent ?? "").length).toBeLessThan(200);
  });

  it("falls back to the raw command and only allows rejecting an unknown command", async () => {
    const world = setup({
      restored: true,
      items: [
        {
          id: "item-1",
          command: "shot.rotate_camera",
          expected_target_version: null,
          payload: { shot_id: "shot-1" },
        },
      ],
    });
    render(world.view());
    await screen.findByTestId("director-agent-proposal");
    expect(screen.getByText("shot.rotate_camera")).toBeInTheDocument();
    expect(screen.getByText("当前界面不支持此建议")).toBeInTheDocument();
    expect(screen.getByTestId("director-agent-apply")).toBeDisabled();
    expect(screen.getByTestId("director-agent-reject")).not.toBeDisabled();
  });

  it.each(["accepted", "rejected"])("uses the explicit %s proposal decision", async (decision) => {
    const world = setup({ restored: true });
    render(world.view());
    await screen.findByTestId("director-agent-proposal");
    fireEvent.click(
      screen.getByTestId(
        decision === "accepted" ? "director-agent-apply" : "director-agent-reject",
      ),
    );
    await waitFor(() =>
      expect(world.calls.some((call) => call.path.endsWith("/apply"))).toBe(true),
    );
    await waitFor(() =>
      expect(screen.queryByTestId("director-agent-proposal")).not.toBeInTheDocument(),
    );
    expect(world.applied).toHaveBeenCalledTimes(decision === "accepted" ? 1 : 0);
  });

  it("never exposes a cached previous user's recovery before fresh authentication", async () => {
    const world = setup();
    world.client.setQueryData(queryKeys.auth.currentUser(), { ...user, id: "old-user" });
    sessionStorage.setItem(
      agentPanelStorageKey("old-user", "workspace-1", "project-1", "shot-1"),
      JSON.stringify({
        draft: "PRIVATE OLD USER DRAFT",
        pending: { threadId: "other-thread", requestKey: "private-old-request" },
      }),
    );
    let confirm!: (response: Response) => void;
    const original = world.fetcher.getMockImplementation()!;
    world.fetcher.mockImplementation((input, init) =>
      String(input).includes("/auth/me")
        ? new Promise<Response>((resolve) => {
            confirm = resolve;
          })
        : original(input, init),
    );
    render(world.view());
    expect(screen.queryByText("PRIVATE OLD USER DRAFT")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("导演要求")).not.toBeInTheDocument();
    await waitFor(() => expect(confirm).toBeDefined());
    confirm(json(user));
    await screen.findByTestId("director-agent-panel");
    expect(world.calls.some((call) => call.path.includes("private-old-request"))).toBe(false);
    expect(world.calls.some((call) => call.method === "POST")).toBe(false);
  });

  it("reads a historical receipt only in its original shot and workspace", async () => {
    const world = setup();
    seedPending();
    const rendered = render(world.view(false, { ...shot, id: "shot-2" }));
    await screen.findByTestId("director-agent-panel");
    expect(world.calls.some((call) => call.path.includes("/requests?"))).toBe(false);
    rendered.rerender(world.view());
    await waitFor(() =>
      expect(world.calls.some((call) => call.path.includes("/requests?"))).toBe(true),
    );
    world.calls.length = 0;
    setSelectedWorkspaceId("workspace-2");
    await waitFor(() =>
      expect(world.calls.some((call) => call.path.includes("/director/turns?"))).toBe(true),
    );
    expect(
      world.calls.some((call) => call.path.includes("/requests?") || call.method === "POST"),
    ).toBe(false);
  });
  it("stops an existing Agent turn through its dedicated revision-gated endpoint", async () => {
    const world = setup({ running: true });
    render(world.view());
    fireEvent.click(await screen.findByTestId("director-agent-stop"));
    await waitFor(() =>
      expect(screen.getByTestId("director-agent-status")).toHaveTextContent("已停止"),
    );
    const writes = world.calls.filter((call) => call.method === "POST");
    expect(writes).toHaveLength(1);
    expect(writes[0].path).toBe("/api/v1/projects/project-1/director/agent/turns/turn-1/stop");
    expect(writes[0].body).toMatchObject({ expected_revision: 4 });
    expect(writes[0].body.request_key).toEqual(expect.any(String));
  });

  it("does not clear new dirty input when an earlier Apply finishes", async () => {
    const world = setup({ restored: true });
    const original = world.fetcher.getMockImplementation()!;
    let release!: () => void;
    const pending = new Promise<void>((resolve) => {
      release = resolve;
    });
    world.fetcher.mockImplementation(async (input, init) => {
      if (String(input).endsWith("/proposal-1/apply")) await pending;
      return original(input, init);
    });
    const rendered = render(world.view());
    fireEvent.click(await screen.findByTestId("director-agent-apply"));
    await waitFor(() => expect(screen.getByTestId("director-agent-apply")).toBeDisabled());
    rendered.rerender(world.view(true));
    release();
    await waitFor(() =>
      expect(screen.queryByTestId("director-agent-proposal")).not.toBeInTheDocument(),
    );
    expect(world.applied).not.toHaveBeenCalled();
  });

  it("encodes request identities as query data and never posts when reading a receipt", async () => {
    const world = setup({ restored: true });
    const requestKey = "request/with spaces?and=parameters#fragment";
    await getDirectorAgentRequest("project-1", "thread-1", requestKey);
    expect(world.calls).toHaveLength(1);
    expect(world.calls[0].method).toBe("GET");
    const url = new URL(world.calls[0].path, "https://test.invalid");
    expect(url.pathname).toBe("/api/v1/projects/project-1/director/threads/thread-1/requests");
    expect(url.searchParams.get("request_key")).toBe(requestKey);
  });
});
