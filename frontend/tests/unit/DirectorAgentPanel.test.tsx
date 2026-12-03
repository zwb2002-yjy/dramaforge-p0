import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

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
  unknown_acknowledged: false,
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

function setup({
  restored = false,
  receiptErrorStatus,
  applyConflict = false,
  running = false,
  applyStale = false,
  applyLost = false,
}: {
  restored?: boolean;
  receiptErrorStatus?: number;
  applyConflict?: boolean;
  running?: boolean;
  applyStale?: boolean;
  applyLost?: boolean;
} = {}) {
  const calls: { path: string; method: string; body: Record<string, unknown> }[] = [];
  const known = restored || running;
  let outcome: typeof result | null = running
    ? { ...result, status: "thinking", proposal_ids: [] }
    : restored
      ? { ...result }
      : null;
  let currentProposal = structuredClone(proposal);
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
      const accepted = decisions[0].decision === "accepted";
      currentProposal = {
        ...currentProposal,
        status: "applied",
        items: currentProposal.items.map((item) => ({
          ...item,
          status: accepted ? "accepted" : "rejected",
        })),
      };
      if (applyLost) throw new TypeError("Apply receipt was lost after commit");
      return json({
        accepted: accepted ? ["item-1"] : [],
        rejected: accepted ? [] : ["item-1"],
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
describe("DirectorAgentPanel", () => {
  it("reads an existing discussion and loads diagnostics only when opened", async () => {
    const world = setup({ restored: true });
    render(world.view());
    await screen.findByText("Review this proposal.");
    await screen.findByTestId("director-agent-proposal");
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

  it("reads a stored request across remount without sending it again", async () => {
    const world = setup();
    const key = seedPending();
    const first = render(world.view());
    await screen.findByTestId("director-agent-refresh");
    await waitFor(() =>
      expect(world.calls.some((call) => call.path.includes("/requests?"))).toBe(true),
    );
    expect(screen.queryByRole("region", { name: "旧镜头未发草稿" })).not.toBeInTheDocument();
    first.unmount();
    render(world.view());
    expect(JSON.parse(sessionStorage.getItem(key)!).pending.requestKey).toBe("saved-request");
    world.complete();
    fireEvent.click(await screen.findByTestId("director-agent-refresh"));
    await screen.findByTestId("director-agent-proposal");
    expect(world.calls.some((call) => call.method === "POST")).toBe(false);
  });

  it.each([400, 401, 403, 409, 422])(
    "preserves a historic pending identity when the receipt read returns HTTP %s",
    async (status) => {
      const world = setup({ receiptErrorStatus: status });
      const key = seedPending();
      render(world.view());
      await screen.findByRole("alert");
      expect(JSON.parse(sessionStorage.getItem(key)!).pending.requestKey).toBe("saved-request");
      expect(world.calls.some((call) => call.method === "POST")).toBe(false);
    },
  );

  it("keeps a historic unknown-submission receipt without replaying its POST", async () => {
    const world = setup();
    const key = seedPending();
    world.unknown();
    render(world.view());
    await waitFor(() =>
      expect(screen.getByTestId("director-agent-status")).toHaveTextContent("提交状态待核实"),
    );
    expect(JSON.parse(sessionStorage.getItem(key)!).pending.requestKey).toBe("saved-request");
    expect(world.calls.some((call) => call.method === "POST")).toBe(false);
  });

  it.each([
    ["context_limit", "请聚焦一个场景或镜头"],
    ["model_call_limit", "请把要求拆成较小步骤"],
    ["tool_call_limit", "请指定要查看的场景、镜头或制作问题"],
    ["model_output_truncated", "请要求缩短回复或分步生成方案"],
    ["DIRECTOR_TOKEN_CONTEXT_LIMIT", "输入与预留回复超过模型窗口"],
    ["DIRECTOR_MODEL_CONTEXT_UNKNOWN", "缺少模型的窗口或输出上限"],
    ["DIRECTOR_TOKEN_COUNTER_UNVERIFIED", "严格窗口计数尚未核验"],
    ["DIRECTOR_TOKEN_CONTENT_UNSUPPORTED", "目前只支持文本"],
    ["DIRECTOR_CONTEXT_CONTRACT_STALE", "窗口配置或部署已变化"],
    ["DIRECTOR_TOKEN_COUNT_UNAVAILABLE", "本轮尚未提交生成"],
  ])("explains %s without replaying the request or clearing its draft", async (reason, advice) => {
    const world = setup({ restored: true });
    const key = seedPending();
    world.setOutcome({ ...result, status: "failed", proposal_ids: [], stop_reason: reason });
    render(world.view());
    expect(await screen.findByRole("alert")).toHaveTextContent(advice);
    expect(JSON.parse(sessionStorage.getItem(key)!).draft).toBe("Historical instruction");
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
    ["invalid", "本轮讨论记录未能更新；先前有效记录保留"],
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
    const key = seedPending();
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
    expect(JSON.parse(sessionStorage.getItem(key)!).pending.requestKey).toBe("saved-request");
    expect(world.calls.some((call) => call.method !== "GET")).toBe(false);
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
