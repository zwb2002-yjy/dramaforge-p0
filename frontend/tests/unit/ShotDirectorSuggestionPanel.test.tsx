import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ProductionFactsSse } from "../../src/components/sse/ProductionFactsSse";
import { ShotDirectorSuggestionPanel } from "../../src/features/director/ShotDirectorSuggestionPanel";
import type { DirectorTurnRead } from "../../src/features/director/suggestion-types";
import type { ShotLite } from "../../src/features/shots/api";
import { ProjectDirectorDraft } from "../fixtures/ProjectDirectorDraft";
import { directorTurnSummary } from "../fixtures/directorTurnSummary";

const SHOT: ShotLite = {
  id: "shot-1",
  project_id: "project-1",
  scene_id: "scene-1",
  shot_number: 1,
  shot_type: "medium",
  camera_move: "static",
  visual_description: "A turns",
  dialogue: "",
  duration_seconds: "3",
  status: "draft",
  sort_order: 1,
  version: 5,
  director_state: { action: { description: "turns" } },
  image_prompt: "old image prompt",
  video_prompt: "old video prompt",
  formal_keyframe_artifact_id: null,
  formal_video_artifact_id: null,
  formal_composite_artifact_id: null,
};

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function suggestion(baseShotVersion = 5) {
  return {
    base_shot_version: baseShotVersion,
    suggested_image_prompt: "new image prompt",
    suggested_video_prompt: "new video prompt",
    suggested_director_state: { action: { description: "new action" } },
    change_summary: "更克制并缓慢推进",
    director_evidence: {
      turn_id: "11111111-1111-4111-8111-111111111111",
      request_key: "suggestion:shot-1:test",
      context_hash: "a".repeat(64),
      output_hash: "b".repeat(64),
      slot: "planning.storyboard",
      model_id: "litellm/script-quality",
      model_binding_ref: "production-model-profile:p@1:planning.storyboard",
      actual_model: "upstream/director-v1",
      transport_status: "succeeded",
      token_usage: { total_tokens: 42 },
      reported_cost: "0.0042",
      cost_status: "reported",
      currency: "USD",
      schema_repair_count: 0,
    },
  };
}

function directorTurn(
  task: "shot_director_suggestion",
  output: Record<string, unknown>,
  overrides: Partial<DirectorTurnRead> = {},
): DirectorTurnRead {
  return {
    id: "11111111-1111-4111-8111-111111111111",
    project_id: "project-1",
    workspace_id: "workspace-1",
    actor_id: "actor-1",
    thread_id: null,
    turn_kind: "workflow",
    origin_agent_turn_id: null,
    scope_type: "shot",
    scope_entity_id: "shot-1",
    request_key: `${task}:shot-1:test`,
    context_hash: "a".repeat(64),
    input_versions: { shot: 5 },
    intent_snapshot: { user_instruction: "让情绪更克制，镜头缓慢推进" },
    model_resolution: {
      slot: "planning.storyboard",
      model_id: "litellm/script-quality",
      model_binding_ref: "production-model-profile:p@1:planning.storyboard",
    },
    transport_record_id: "provider-request-1",
    transport_status: "succeeded",
    engine_version: "python:director-workflow-steps-v1",
    state_schema_version: "director-workflow-steps-v1",
    runtime_execution_id: "44444444-4444-4444-8444-444444444444",
    runtime_revision: 2,
    request_summary: { task, max_steps: 4 },
    response_summary: { actual_model: "upstream/director-v1" },
    source_evidence_redacted: false,
    token_usage: { total_tokens: 42 },
    reported_cost: "0.0042",
    cost_status: "reported",
    currency: "USD",
    schema_repair_count: 1,
    output_hash: "b".repeat(64),
    output_snapshot: output,
    status: "awaiting_user",
    wait_reason: "proposal_decision",
    revision: 3,
    proposal_id: null,
    dispatched_command_key: null,
    node_run_ids: [],
    step_count: 1,
    deadline: "2026-09-09T00:00:00Z",
    last_error: null,
    created_at: "2026-09-08T00:00:00Z",
    updated_at: "2026-09-08T00:00:00Z",
    ...overrides,
  };
}

const suggestionOutput = () => {
  const output = { ...suggestion() } as Record<string, unknown>;
  delete output.director_evidence;
  return output;
};

function renderPanel(
  onApplyDraft = vi.fn(),
  dirty = false,
  withWorkspaceStream = false,
): ReturnType<typeof render> {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      {withWorkspaceStream && <ProductionFactsSse workspaceId="workspace-1" />}
      <ProjectDirectorDraft projectId="project-1">
        <ShotDirectorSuggestionPanel
          projectId="project-1"
          shot={SHOT}
          dirty={dirty}
          onApplyDraft={onApplyDraft}
        />
      </ProjectDirectorDraft>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("ShotDirectorSuggestionPanel", () => {
  it("stops a runtime-bound turn before its first checkpoint", async () => {
    const calls: Array<{ url: string; method: string; body?: Record<string, unknown> }> = [];
    const turn = directorTurn(
      "shot_director_suggestion",
      {},
      {
        status: "queued",
        wait_reason: "director_worker",
        engine_version: "python:director-workflow-steps-v1",
        state_schema_version: "director-workflow-steps-v1",
        runtime_execution_id: "44444444-4444-4444-8444-444444444444",
        runtime_revision: null,
      },
    );
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      const body = init?.body
        ? (JSON.parse(String(init.body)) as Record<string, unknown>)
        : undefined;
      calls.push({ url, method, body });
      if (url.endsWith("/auth/csrf")) return Promise.resolve(json({ csrf_token: "csrf" }));
      if (url.includes("/director/turns?"))
        return Promise.resolve(json([directorTurnSummary(turn)]));
      if (url.endsWith(`/runtime/turns/${turn.id}/stop`)) {
        return Promise.resolve(json({ ...turn, status: "cancelled", wait_reason: "user_stopped" }));
      }
      return Promise.resolve(json({}));
    });
    renderPanel();

    fireEvent.click(await screen.findByTestId("stop-director-turn"));
    await waitFor(() => {
      const stop = calls.find((call) => call.url.endsWith(`/runtime/turns/${turn.id}/stop`));
      expect(stop?.method).toBe("POST");
      expect(stop?.body).toEqual({
        request_id: expect.stringMatching(/^[0-9a-f-]{36}$/),
        expected_runtime_revision: null,
        expected_turn_revision: turn.revision,
      });
      expect(calls.some((call) => call.url.includes("/director/agent/"))).toBe(false);
    });
  });

  it("stops an Agent turn through its own control and then reads the durable turn", async () => {
    const calls: Array<{ url: string; method: string; body?: Record<string, unknown> }> = [];
    let turn = directorTurn(
      "shot_director_suggestion",
      {},
      {
        turn_kind: "agent",
        thread_id: "55555555-5555-4555-8555-555555555555",
        status: "thinking",
        wait_reason: null,
        engine_version: "python:director-agent-loop-v1",
        state_schema_version: "director-agent-loop-v1",
      },
    );
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      const body = init?.body
        ? (JSON.parse(String(init.body)) as Record<string, unknown>)
        : undefined;
      calls.push({ url, method, body });
      if (url.endsWith("/auth/csrf")) return Promise.resolve(json({ csrf_token: "csrf" }));
      if (url.includes("/director/turns?"))
        return Promise.resolve(json([directorTurnSummary(turn)]));
      if (url.endsWith(`/agent/turns/${turn.id}/stop`)) {
        turn = { ...turn, status: "cancelled", wait_reason: "user_stop", revision: 4 };
        return Promise.resolve(
          json({
            turn_id: turn.id,
            thread_id: turn.thread_id,
            status: "cancelled",
            assistant_message_id: null,
            proposal_ids: [],
            stop_reason: "user_stop",
            usage: {},
            model_calls: 1,
            tool_calls: 0,
            version: 4,
          }),
        );
      }
      if (url.endsWith(`/director/turns/${turn.id}`)) return Promise.resolve(json(turn));
      return Promise.resolve(json({}));
    });
    renderPanel();

    fireEvent.click(await screen.findByTestId("stop-director-turn"));
    await waitFor(() => {
      const index = calls.findIndex((call) => call.url.endsWith(`/agent/turns/${turn.id}/stop`));
      expect(index).toBeGreaterThanOrEqual(0);
      expect(calls[index]?.method).toBe("POST");
      expect(calls[index]?.body).toEqual({
        expected_revision: 3,
        request_key: expect.stringMatching(/^[0-9a-f-]{36}$/),
      });
      expect(calls.slice(index + 1)).toContainEqual({
        url: `/api/v1/projects/project-1/director/turns/${turn.id}`,
        method: "GET",
        body: undefined,
      });
      expect(calls.some((call) => call.url.includes("/director/runtime/"))).toBe(false);
    });
  });

  it("requests the selected shot, renders old/new diff, and applies only to draft", async () => {
    const calls: Array<{ url: string; method: string; body?: Record<string, unknown> }> = [];
    let generated = false;
    const turn = directorTurn("shot_director_suggestion", suggestionOutput(), {
      engine_version: "python:director-workflow-steps-v1",
      state_schema_version: "director-workflow-steps-v1",
      runtime_execution_id: "44444444-4444-4444-8444-444444444444",
      runtime_revision: 2,
    });
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      const body = init?.body
        ? (JSON.parse(String(init.body)) as Record<string, unknown>)
        : undefined;
      calls.push({ url, method, body });
      if (url.endsWith("/auth/csrf")) return Promise.resolve(json({ csrf_token: "csrf" }));
      if (url.includes("/director/turns?"))
        return Promise.resolve(json(generated ? [directorTurnSummary(turn)] : []));
      if (url.endsWith(`/turns/${turn.id}`)) return Promise.resolve(json(turn));
      if (url.endsWith(`/runtime/turns/${turn.id}/decision`)) {
        return Promise.resolve(
          json({
            ...turn,
            revision: 4,
            response_summary: { user_decision: { decision: "accept" } },
          }),
        );
      }
      if (url.endsWith("/suggestion")) {
        generated = true;
        return Promise.resolve(json(suggestion()));
      }
      return Promise.resolve(json({}));
    });
    const onApplyDraft = vi.fn();
    renderPanel(onApplyDraft);

    fireEvent.change(screen.getByLabelText("给导演的想法"), {
      target: { value: "让情绪更克制，镜头缓慢推进" },
    });
    fireEvent.click(screen.getByTestId("request-shot-director-suggestion"));

    expect(await screen.findByTestId("shot-director-suggestion-proposal")).toBeInTheDocument();
    expect(screen.getByTestId("suggestion-old-image-prompt")).toHaveTextContent("old image prompt");
    expect(screen.getByTestId("suggestion-new-image-prompt")).toHaveTextContent("new image prompt");
    expect(screen.getByTestId("suggestion-old-video-prompt")).toHaveTextContent("old video prompt");
    expect(screen.getByTestId("suggestion-new-video-prompt")).toHaveTextContent("new video prompt");
    expect(screen.getByTestId("suggestion-change-summary")).toHaveTextContent("更克制");
    expect(screen.getByTestId("suggestion-model-evidence")).toHaveTextContent(
      "upstream/director-v1",
    );
    expect(screen.getByTestId("suggestion-model-evidence")).toHaveTextContent("11111111");
    expect(screen.getByTestId("suggestion-model-evidence")).toHaveTextContent("自动格式修复 0/1");

    const request = calls.find((call) => call.url.endsWith("/suggestion"));
    expect(request?.method).toBe("POST");
    expect(request?.url).toBe("/api/v1/projects/project-1/director/shots/shot-1/suggestion");
    expect(request?.body).toEqual({
      scene_id: "scene-1",
      shot_id: "shot-1",
      expected_shot_version: 5,
      user_instruction: "让情绪更克制，镜头缓慢推进",
      request_key: expect.stringMatching(/^suggestion:shot-1:[0-9a-f-]{36}$/),
    });

    const apply = screen.getByTestId("apply-shot-director-suggestion");
    await waitFor(() => expect(apply).toBeEnabled());
    fireEvent.click(apply);
    await waitFor(() =>
      expect(onApplyDraft).toHaveBeenCalledWith(SHOT, {
        image_prompt: "new image prompt",
        video_prompt: "new video prompt",
        director_state: { action: { description: "new action" } },
        suggestion: { turn_id: turn.id, output_hash: turn.output_hash },
      }),
    );
    expect(calls.some((call) => call.url.endsWith("/design"))).toBe(false);
    expect(calls.some((call) => call.url.endsWith("/execution-plan"))).toBe(false);
    expect(screen.getByTestId("apply-shot-director-suggestion")).toBeDisabled();
    expect(screen.getByTestId("discard-shot-director-suggestion")).toBeDisabled();
    const decision = calls.find((call) => call.url.endsWith("/decision"));
    expect(decision?.url).toContain(`/director/runtime/turns/${turn.id}/decision`);
    expect(decision?.body).toEqual({
      expected_revision: 3,
      expected_runtime_revision: 2,
      signal_id: expect.stringMatching(/^[0-9a-f-]{36}$/),
      decision: "accept",
      accepted_operation_indices: [0],
    });
  });

  it.each(["new", "restored"] as const)(
    "enables a %s suggestion after its own committed checkpoint event",
    async (entry) => {
      const waiting = directorTurn("shot_director_suggestion", suggestionOutput(), {
        runtime_revision: null,
        revision: 5,
      });
      const ready = { ...waiting, runtime_revision: 2, revision: 6 };
      const previous = { ...ready, id: "previous-turn", status: "completed" };
      let current = waiting;
      let generated = entry === "restored";
      let readOnlyPreviousTurn = false;
      const decisions: unknown[] = [];
      const readVersions: Array<number | null> = [];
      const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
        const url = String(input);
        if (url.endsWith("/auth/csrf")) return Promise.resolve(json({ csrf_token: "csrf" }));
        if (url.includes("/director/turns?")) {
          if (generated && entry === "new" && current === waiting) {
            readOnlyPreviousTurn = true;
            return Promise.resolve(json([directorTurnSummary(previous)]));
          }
          return Promise.resolve(json(generated ? [directorTurnSummary(current)] : []));
        }
        if (url.endsWith("/suggestion")) {
          generated = true;
          return Promise.resolve(json(suggestion()));
        }
        if (url.endsWith(`/director/turns/${waiting.id}`)) {
          readVersions.push(current.runtime_revision);
          return Promise.resolve(json(current));
        }
        if (url.endsWith("/decision")) {
          decisions.push(JSON.parse(String(init?.body)));
          return Promise.resolve(
            json({ ...current, wait_reason: "runtime_decision_pending" }, 202),
          );
        }
        return Promise.resolve(json({}));
      });
      const stream = new EventTarget();
      vi.stubGlobal(
        "EventSource",
        class {
          addEventListener = stream.addEventListener.bind(stream);
          removeEventListener = stream.removeEventListener.bind(stream);
          close() {}
        },
      );
      const onApplyDraft = vi.fn();
      renderPanel(onApplyDraft, false, true);
      act(() => stream.dispatchEvent(new Event("open")));
      if (entry === "new") {
        fireEvent.change(screen.getByLabelText("给导演的想法"), {
          target: { value: "保持镜头稳定" },
        });
        fireEvent.click(screen.getByTestId("request-shot-director-suggestion"));
      }

      await screen.findByText("正在准备这条建议，完成后可采纳或丢弃。");
      if (entry === "new") await waitFor(() => expect(readOnlyPreviousTurn).toBe(true));
      const apply = screen.getByTestId("apply-shot-director-suggestion");
      const discard = screen.getByTestId("discard-shot-director-suggestion");
      expect(apply).toBeDisabled();
      expect(discard).toBeDisabled();
      fireEvent.click(apply);
      fireEvent.click(discard);
      expect(readVersions).toEqual(entry === "new" ? [] : [null]);
      expect(decisions).toEqual([]);

      current = ready;
      act(() => {
        stream.dispatchEvent(
          new MessageEvent("production.facts.v1", {
            data: JSON.stringify({
              topic: "production.facts.v1",
              workspace_id: "workspace-1",
              project_id: SHOT.project_id,
              payload: {
                project_id: SHOT.project_id,
                notice: { kind: "director_turn_changed", turn_id: waiting.id, shot_id: SHOT.id },
              },
            }),
          }),
        );
      });
      await waitFor(() =>
        expect(screen.getByTestId("apply-shot-director-suggestion")).toBeEnabled(),
      );
      expect(screen.getByTestId("discard-shot-director-suggestion")).toBeEnabled();
      if (entry === "restored") expect(readVersions.at(-1)).toBe(2);
      else expect(readVersions).toEqual([]);
      expect(decisions).toEqual([]);
      expect(onApplyDraft).not.toHaveBeenCalled();

      fireEvent.click(screen.getByTestId("apply-shot-director-suggestion"));
      await waitFor(() => expect(onApplyDraft).toHaveBeenCalledTimes(1));
      expect(readVersions.at(-1)).toBe(2);
      if (entry === "new") expect(readVersions).toEqual([2]);
      expect(decisions).toMatchObject([
        { expected_revision: 6, expected_runtime_revision: 2, decision: "accept" },
      ]);
      expect(
        fetchMock.mock.calls.filter(([input]) => String(input).endsWith("/suggestion")),
      ).toHaveLength(entry === "new" ? 1 : 0);
    },
  );

  it("keeps decisions disabled for another turn or a failed status read and allows rereading", async () => {
    const matching = directorTurn("shot_director_suggestion", suggestionOutput());
    const previous = { ...matching, id: "previous-turn", status: "completed" };
    let generated = false;
    let round: "previous" | "error" | "matching" = "previous";
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.endsWith("/auth/csrf")) return Promise.resolve(json({ csrf_token: "csrf" }));
      if (url.endsWith("/suggestion")) {
        generated = true;
        return Promise.resolve(json(suggestion()));
      }
      if (url.includes("/director/turns?")) {
        if (!generated) return Promise.resolve(json([]));
        if (round === "error") return Promise.resolve(json({ detail: "读取失败" }, 503));
        return Promise.resolve(
          json([directorTurnSummary(round === "previous" ? previous : matching)]),
        );
      }
      return Promise.resolve(json({}));
    });
    renderPanel();
    fireEvent.change(screen.getByLabelText("给导演的想法"), { target: { value: "保持镜头稳定" } });
    fireEvent.click(screen.getByTestId("request-shot-director-suggestion"));

    const reread = await screen.findByRole("button", { name: "重新读取建议状态" });
    const apply = screen.getByTestId("apply-shot-director-suggestion");
    const discard = screen.getByTestId("discard-shot-director-suggestion");
    expect(apply).toBeDisabled();
    expect(discard).toBeDisabled();
    round = "error";
    fireEvent.click(reread);
    await screen.findByTestId("director-sync-error");
    expect(apply).toBeDisabled();
    expect(discard).toBeDisabled();

    round = "matching";
    fireEvent.click(screen.getByRole("button", { name: "重新读取建议状态" }));
    await waitFor(() => expect(apply).toBeEnabled());
    expect(discard).toBeEnabled();
    expect(fetchMock.mock.calls.some(([input]) => String(input).endsWith("/decision"))).toBe(false);
  });

  it("blocks requests while the Shot Design draft is dirty", () => {
    const fetchMock = vi.spyOn(globalThis, "fetch");
    renderPanel(vi.fn(), true);
    fireEvent.change(screen.getByLabelText("给导演的想法"), { target: { value: "要求" } });
    expect(screen.getByTestId("request-shot-director-suggestion")).toBeDisabled();
    expect(screen.getByTestId("suggestion-dirty-guard")).toHaveTextContent("先保存或撤销");
    expect(
      fetchMock.mock.calls.some(
        ([input, init]) => String(input).endsWith("/suggestion") && init?.method === "POST",
      ),
    ).toBe(false);
  });

  it("blocks applying a stale proposal and surfaces the backend error", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.includes("/director/turns?")) return Promise.resolve(json([]));
      if (url.endsWith("/auth/csrf")) return Promise.resolve(json({ csrf_token: "csrf" }));
      if (url.endsWith("/suggestion")) return Promise.resolve(json(suggestion(4)));
      return Promise.resolve(json({}));
    });
    renderPanel();
    fireEvent.change(screen.getByLabelText("给导演的想法"), { target: { value: "要求" } });
    fireEvent.click(screen.getByTestId("request-shot-director-suggestion"));
    await screen.findByTestId("suggestion-stale-guard");
    expect(screen.getByTestId("apply-shot-director-suggestion")).toBeDisabled();

    vi.restoreAllMocks();
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.includes("/director/turns?")) return Promise.resolve(json([]));
      if (url.endsWith("/auth/csrf")) return Promise.resolve(json({ csrf_token: "csrf" }));
      if (url.endsWith("/suggestion")) {
        return Promise.resolve(
          json({ detail: "导演服务暂不可用", code: "DIRECTOR_SUGGESTION_FAILED" }, 422),
        );
      }
      return Promise.resolve(json({}));
    });
    // A new render keeps the test focused on the user-visible server message.
    renderPanel();
    fireEvent.change(screen.getAllByLabelText("给导演的想法").at(-1)!, {
      target: { value: "要求" },
    });
    fireEvent.click(screen.getAllByTestId("request-shot-director-suggestion").at(-1)!);
    expect(await screen.findByText(/导演服务暂不可用/)).toBeInTheDocument();
  });

  it("rehydrates the persisted output and next checkpoint without generating again", async () => {
    const turn = directorTurn("shot_director_suggestion", suggestionOutput(), {
      response_summary: {
        actual_model: "upstream/director-v1",
        coordination: {
          current_action: {
            action: "review_suggestion",
            reason: "The persisted suggestion is waiting for a user decision.",
          },
        },
      },
    });
    const calls: Array<{ url: string; method: string }> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      calls.push({ url, method: init?.method ?? "GET" });
      if (url.includes("/director/turns?"))
        return Promise.resolve(json([directorTurnSummary(turn)]));
      if (url.endsWith(`/director/turns/${turn.id}`)) return Promise.resolve(json(turn));
      return Promise.resolve(json({}));
    });

    renderPanel();
    expect(await screen.findByTestId("shot-director-suggestion-proposal")).toBeInTheDocument();
    expect(screen.getByTestId("director-current-understanding")).toHaveTextContent("让情绪更克制");
    // The checkpoint is named in creative language; the runtime action key stays
    // out of the ordinary creative surface.
    expect(screen.getByTestId("director-next-action")).not.toHaveTextContent("review_suggestion");
    expect(screen.getByTestId("director-next-action")).toHaveTextContent("下一步");
    expect(screen.getByTestId("suggestion-new-image-prompt")).toHaveTextContent("new image prompt");
    expect(calls.some((call) => call.method === "POST")).toBe(false);
  });

  it("refreshes read-only state and stops only through runtime controls", async () => {
    const waiting = directorTurn(
      "shot_director_suggestion",
      {},
      {
        status: "awaiting_execution",
        wait_reason: "production_fact",
        revision: 6,
        runtime_revision: 2,
        output_hash: null,
        node_run_ids: ["run-1"],
      },
    );
    let current = waiting;
    const calls: Array<{ url: string; method: string; body?: Record<string, unknown> }> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      calls.push({
        url,
        method,
        body: init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : undefined,
      });
      if (url.includes("/director/turns?"))
        return Promise.resolve(json([directorTurnSummary(current)]));
      if (url.endsWith("/auth/csrf")) return Promise.resolve(json({ csrf_token: "csrf" }));
      if (url.endsWith(`/turns/${waiting.id}`) && method === "GET") {
        current = { ...current, revision: 7 };
        return Promise.resolve(json(current));
      }
      if (url.endsWith(`/runtime/turns/${waiting.id}/stop`)) {
        current = { ...current, status: "cancelled", revision: 8 };
        return Promise.resolve(json(current));
      }
      return Promise.resolve(json({}));
    });
    renderPanel();
    await screen.findByTestId("director-current-turn");

    fireEvent.click(screen.getByTestId("refresh-director-turn"));
    await waitFor(() =>
      expect(
        calls.some((call) => call.url.endsWith(`/turns/${waiting.id}`) && call.method === "GET"),
      ).toBe(true),
    );
    expect(calls.some((call) => call.url.endsWith("/resume"))).toBe(false);

    fireEvent.click(screen.getByTestId("stop-director-turn"));
    await waitFor(() =>
      expect(
        calls.find((call) => call.url.endsWith(`/runtime/turns/${waiting.id}/stop`))?.body,
      ).toEqual({
        request_id: expect.stringMatching(/^[0-9a-f-]{36}$/),
        expected_runtime_revision: 2,
        expected_turn_revision: 7,
      }),
    );
  });

  it("does not touch the draft when the durable decision fails", async () => {
    const turn = directorTurn("shot_director_suggestion", suggestionOutput());
    let generated = false;
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.includes("/director/turns?"))
        return Promise.resolve(json(generated ? [directorTurnSummary(turn)] : []));
      if (url.endsWith("/auth/csrf")) return Promise.resolve(json({ csrf_token: "csrf" }));
      if (url.endsWith("/suggestion")) {
        generated = true;
        return Promise.resolve(json(suggestion()));
      }
      if (url.endsWith(`/turns/${turn.id}`)) return Promise.resolve(json(turn));
      if (url.endsWith(`/runtime/turns/${turn.id}/decision`)) {
        return Promise.resolve(
          json({ detail: "turn revision conflict", code: "DIRECTOR_TURN_REVISION_CONFLICT" }, 409),
        );
      }
      return Promise.resolve(json({}));
    });
    const onApplyDraft = vi.fn();
    renderPanel(onApplyDraft);
    fireEvent.change(screen.getByLabelText("给导演的想法"), { target: { value: "要求" } });
    fireEvent.click(screen.getByTestId("request-shot-director-suggestion"));
    await screen.findByTestId("shot-director-suggestion-proposal");
    const apply = screen.getByTestId("apply-shot-director-suggestion");
    await waitFor(() => expect(apply).toBeEnabled());
    fireEvent.click(apply);
    expect(await screen.findByText(/保存建议决定失败/)).toBeInTheDocument();
    expect(onApplyDraft).not.toHaveBeenCalled();
  });

  it("makes a local preview non-applicable when polling observes a stale turn", async () => {
    const staleTurn = directorTurn("shot_director_suggestion", suggestionOutput(), {
      status: "stale",
      wait_reason: "autonomy_changed",
      revision: 4,
    });
    let generated = false;
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.includes("/director/turns?")) {
        return Promise.resolve(json(generated ? [directorTurnSummary(staleTurn)] : []));
      }
      if (url.endsWith("/auth/csrf")) return Promise.resolve(json({ csrf_token: "csrf" }));
      if (url.endsWith("/suggestion")) {
        generated = true;
        return Promise.resolve(json(suggestion()));
      }
      return Promise.resolve(json({}));
    });
    renderPanel();
    fireEvent.change(screen.getByLabelText("给导演的想法"), { target: { value: "要求" } });
    fireEvent.click(screen.getByTestId("request-shot-director-suggestion"));
    expect(await screen.findByText(/该导演轮次已变为 stale/)).toBeInTheDocument();
    expect(screen.getByTestId("apply-shot-director-suggestion")).toBeDisabled();
    expect(screen.getByTestId("discard-shot-director-suggestion")).toBeDisabled();
  });

  it("shows a sync warning without fabricating a failed business state", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      json({ detail: "network unavailable", code: "HTTP_ERROR" }, 503),
    );
    renderPanel();
    expect(await screen.findByTestId("director-sync-error")).toHaveTextContent("状态待同步");
    expect(screen.queryByText("已停止（失败）")).not.toBeInTheDocument();
  });
});
