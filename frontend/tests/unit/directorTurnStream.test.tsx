import { act, renderHook } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { useDirectorTurnStream } from "../../src/features/director/useDirectorTurnStream";
import {
  publishDirectorWorkspaceEvent,
  setWorkspaceEventsConnected,
  WORKSPACE_RECOVERY_INTERVAL_MS,
} from "../../src/lib/workspaceEvents";

afterEach(() => {
  setWorkspaceEventsConnected("ws", false);
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("recovers via the workspace connection and rejects stale project or actor events", async () => {
  vi.useFakeTimers();
  const get = vi.fn(async () =>
    Response.json({
      turn_id: "turn",
      status: "thinking",
      sequence: 4,
      text: "已有",
      proposal_ids: [],
      model_usage: { prompt_tokens: 20, completion_tokens: 4, currency: "USD" },
    }),
  );
  vi.stubGlobal("fetch", get);
  const read = vi.fn();
  const hook = renderHook(
    ({ projectId }) =>
      useDirectorTurnStream({
        projectId,
        workspaceId: "ws",
        userId: "owner",
        turnId: "turn",
        active: true,
        read,
      }),
    { initialProps: { projectId: "p1" } },
  );
  function delta(sequence: number, text: string, overrides: Record<string, string> = {}) {
    publishDirectorWorkspaceEvent(
      "ws",
      new MessageEvent("director.turn.v1", {
        data: JSON.stringify({
          workspace_id: "ws",
          project_id: "p1",
          actor_id: "owner",
          turn_id: "turn",
          kind: "token_delta",
          sequence,
          text,
          ...overrides,
        }),
      }),
    );
  }
  await act(async () => {
    setWorkspaceEventsConnected("ws", true);
    delta(4, "重复");
    delta(5, "新增");
    delta(6, "另一个人", { actor_id: "different" });
    delta(6, "另一个工作区", { workspace_id: "other" });
    vi.advanceTimersByTime(WORKSPACE_RECOVERY_INTERVAL_MS * 2);
  });
  expect(hook.result.current?.text).toBe("已有新增");
  expect(hook.result.current?.modelUsage?.prompt_tokens).toBe(20);
  await act(async () => {
    publishDirectorWorkspaceEvent(
      "ws",
      new MessageEvent("director.turn.v1", {
        data: JSON.stringify({
          workspace_id: "ws",
          project_id: "p1",
          actor_id: "owner",
          turn_id: "turn",
          kind: "metrics",
          sequence: 6,
          context: {
            usage: {
              prompt_tokens: 31,
              completion_tokens: 7,
              reported_cost: "0.03",
              currency: "USD",
            },
          },
        }),
      }),
    );
  });
  expect(hook.result.current?.modelUsage).toEqual({
    prompt_tokens: 31,
    completion_tokens: 7,
    reported_cost: "0.03",
    currency: "USD",
  });
  expect(read).not.toHaveBeenCalled();
  await act(async () => {
    setWorkspaceEventsConnected("ws", false);
    vi.advanceTimersByTime(WORKSPACE_RECOVERY_INTERVAL_MS);
  });
  expect(read.mock.calls).toEqual([["fallback"]]);
  expect(hook.result.current?.text).toBe("已有新增");
  await act(async () => {
    hook.rerender({ projectId: "p2" });
    delta(6, "上一项目");
  });
  expect(hook.result.current).toBeNull();
  hook.unmount();
});
