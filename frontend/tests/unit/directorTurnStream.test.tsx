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

it("keeps the newest operations of a running turn and their counts across a snapshot", async () => {
  vi.useFakeTimers();
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({
        turn_id: "turn",
        status: "thinking",
        sequence: 0,
        text: null,
        proposal_ids: [],
      }),
    ),
  );
  const read = vi.fn();
  const hook = renderHook(() =>
    useDirectorTurnStream({
      projectId: "p1",
      workspaceId: "ws",
      userId: "owner",
      turnId: "turn",
      active: true,
      read,
    }),
  );
  function event(sequence: number, kind: string, data: Record<string, unknown>) {
    publishDirectorWorkspaceEvent(
      "ws",
      new MessageEvent("director.turn.v1", {
        data: JSON.stringify({
          workspace_id: "ws",
          project_id: "p1",
          actor_id: "owner",
          turn_id: "turn",
          kind,
          sequence,
          ...data,
        }),
      }),
    );
  }
  await act(async () => {
    setWorkspaceEventsConnected("ws", true);
  });
  expect(hook.result.current).toMatchObject({ rows: [], toolSteps: 0, modelSteps: 0 });
  await act(async () => {
    event(1, "thinking_step", { step: 1, message: "导演正在整理思路" });
    event(2, "tool_call", { step: 1, tool_name: "scene_get", status: "running" });
    event(3, "tool_call", { step: 2, tool_name: "shots_list", status: "running" });
    event(4, "tool_result", { step: 1, tool_name: "scene_get", status: "completed" });
    event(5, "tool_call", { step: 3, tool_name: "history_search", status: "running" });
    event(6, "tool_result", { step: 2, tool_name: "shots_list", status: "failed" });
    event(7, "thinking_step", { step: 2 });
    event(8, "tool_call", { step: 4, tool_name: "knowledge_search", status: "running" });
    event(9, "tool_call", { step: 5, tool_name: "episode_get", status: "running" });
  });
  // A long exploration stays readable: only the newest operations are listed, all are counted.
  expect(hook.result.current).toMatchObject({
    toolSteps: 5,
    modelSteps: 2,
    message: "正在读取分集",
    rows: [
      { step: 2, label: "查看镜头", status: "failed" },
      { step: 3, label: "检索之前的对话", status: "running" },
      { step: 4, label: "检索项目资料", status: "running" },
      { step: 5, label: "读取分集", status: "running" },
    ],
  });
  await act(async () => {
    // A snapshot carries no operations and must not erase what this browser watched.
    event(0, "state_changed", {});
    vi.advanceTimersByTime(1000);
  });
  expect(hook.result.current).toMatchObject({
    toolSteps: 5,
    modelSteps: 2,
    rows: [
      { step: 2, label: "查看镜头", status: "failed" },
      { step: 3, label: "检索之前的对话", status: "running" },
      { step: 4, label: "检索项目资料", status: "running" },
      { step: 5, label: "读取分集", status: "running" },
    ],
  });
  expect(read).toHaveBeenCalledWith("state");
  hook.unmount();
});

it("shows a browser that just opened what the Director is doing", async () => {
  vi.useFakeTimers();
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({
        turn_id: "turn",
        status: "thinking",
        sequence: 0,
        text: null,
        proposal_ids: [],
        operations: [
          { step: 9, tool_name: "episode_get", status: "completed" },
          { step: 10, tool_name: "shots_list", status: "running" },
        ],
      }),
    ),
  );
  const hook = renderHook(() =>
    useDirectorTurnStream({
      projectId: "p1",
      workspaceId: "ws",
      userId: "owner",
      turnId: "turn",
      active: true,
      read: vi.fn(),
    }),
  );
  await act(async () => {
    setWorkspaceEventsConnected("ws", true);
  });
  // No event was watched in this browser; the snapshot alone restores the work.
  expect(hook.result.current).toMatchObject({
    toolSteps: 10,
    modelSteps: 0,
    message: "正在查看镜头",
    rows: [
      { step: 9, label: "读取分集", status: "done" },
      { step: 10, label: "查看镜头", status: "running" },
    ],
  });
  hook.unmount();
});
