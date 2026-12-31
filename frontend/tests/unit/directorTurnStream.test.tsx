import { act, renderHook } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import {
  DIRECTOR_SILENCE_RECOVERY_MS,
  useDirectorTurnStream,
} from "../../src/features/director/useDirectorTurnStream";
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
            usage_advisory: {
              code: "long_turn_usage",
              message:
                "本轮已累计 110000 token、1 次模型调用，超过软提醒阈值；本轮会继续，不会中断。",
              prompt_tokens: 60000,
              completion_tokens: 50000,
              total_tokens: 110000,
              model_calls: 1,
              token_limit: 100000,
              model_call_limit: 20,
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
  expect(hook.result.current?.usageAdvisory?.total_tokens).toBe(110000);
  expect(hook.result.current?.usageAdvisory?.message).toContain("不会中断");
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

function publish(
  turnId: string,
  sequence: number,
  kind: string,
  fields: Record<string, unknown> = {},
) {
  publishDirectorWorkspaceEvent(
    "ws",
    new MessageEvent("director.turn.v1", {
      data: JSON.stringify({
        workspace_id: "ws",
        project_id: "p1",
        actor_id: "owner",
        turn_id: turnId,
        sequence,
        kind,
        ...fields,
      }),
    }),
  );
}

it("orders buffered deltas once, reconciles an overlapping reconnect and stops at durable settlement", async () => {
  let release!: (snapshot: Response) => void;
  const running = { turn_id: "current", status: "thinking", proposal_ids: [] };
  const get = vi
    .fn()
    .mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          release = resolve;
        }),
    )
    .mockResolvedValueOnce(Response.json({ ...running, text: "旧", sequence: 1 }))
    .mockResolvedValueOnce(
      Response.json({ ...running, status: "awaiting_user", sequence: 0, proposal_ids: ["review"] }),
    );
  vi.stubGlobal("fetch", get);
  const read = vi.fn();
  const hook = renderHook(() =>
    useDirectorTurnStream({
      projectId: "p1",
      workspaceId: "ws",
      userId: "owner",
      turnId: "current",
      active: true,
      read,
    }),
  );
  await act(async () => {
    setWorkspaceEventsConnected("ws", true);
    publish("current", 4, "token_delta", { text: "尾" });
    publish("current", 4, "token_delta", { text: "重复" });
    publish("current", 3, "token_delta", { text: "中" });
    publish("current", 2, "token_delta", { text: "头" });
    setWorkspaceEventsConnected("ws", false);
    setWorkspaceEventsConnected("ws", true);
    release(
      Response.json({
        ...running,
        text: "头",
        sequence: 2,
        operations: [
          { step: 2, tool_name: "shot_get", status: "running" },
          { step: 1, tool_name: "scene_get", status: "completed" },
          { step: 1, tool_name: "scene_get", status: "completed" },
        ],
      }),
    );
  });
  expect(get).toHaveBeenCalledTimes(2);
  expect(hook.result.current).toMatchObject({
    text: "头中尾",
    message: "正在读取镜头",
    rows: [
      { step: 1, status: "done" },
      { step: 2, status: "running" },
    ],
  });
  await act(async () => {
    publish("current", 5, "proposal_ready", { proposal_ids: ["review", "review"] });
    publish("current", 5, "proposal_ready", { proposal_ids: ["review"] });
    publish("current", 0, "state_changed");
    publish("current", 6, "token_delta", { text: "迟到的文本" });
  });
  expect(hook.result.current).toMatchObject({
    text: "",
    finished: true,
    rows: [],
    message: "",
    proposalIds: ["review"],
  });
  expect(read.mock.calls).toEqual([["proposal"], ["state"], ["terminal"]]);
  act(() => {
    publish("current", 7, "token_delta", { text: "不再接收" });
  });
  expect(hook.result.current?.text).toBe("");
  hook.unmount();
});

it("ignores a late old snapshot, old turn deltas and resets partial output when the new turn settles", async () => {
  let finishOld!: (snapshot: Response) => void;
  const get = vi
    .fn()
    .mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finishOld = resolve;
        }),
    )
    .mockResolvedValueOnce(
      Response.json({
        turn_id: "next",
        status: "thinking",
        sequence: 1,
        text: "新",
        proposal_ids: [],
      }),
    )
    .mockResolvedValueOnce(
      Response.json({
        turn_id: "next",
        status: "completed",
        sequence: 0,
        text: "最终答复",
        proposal_ids: [],
      }),
    );
  vi.stubGlobal("fetch", get);
  const read = vi.fn();
  const hook = renderHook(
    ({ turnId }) =>
      useDirectorTurnStream({
        projectId: "p1",
        workspaceId: "ws",
        userId: "owner",
        turnId,
        active: true,
        read,
      }),
    { initialProps: { turnId: "old" } },
  );
  act(() => setWorkspaceEventsConnected("ws", true));
  await act(async () => hook.rerender({ turnId: "next" }));
  await act(async () => {
    finishOld(
      Response.json({
        turn_id: "old",
        status: "completed",
        sequence: 100,
        text: "历史回答",
        proposal_ids: ["old"],
      }),
    );
    publish("old", 2, "token_delta", { text: "旧" });
    publish("next", 2, "token_delta", { text: "轮次" });
  });
  expect(hook.result.current).toMatchObject({
    text: "新轮次",
    rows: [],
    proposalIds: [],
    finished: false,
  });
  expect(read).not.toHaveBeenCalled();
  await act(async () => {
    publish("next", 0, "state_changed");
  });
  expect(hook.result.current).toMatchObject({ text: "最终答复", finished: true });
  expect(read.mock.calls).toEqual([["state"], ["terminal"]]);
  hook.unmount();
});

it("recovers a terminal turn when the final SSE notification was lost", async () => {
  vi.useFakeTimers();
  const get = vi
    .fn()
    .mockResolvedValueOnce(
      Response.json({
        turn_id: "turn",
        status: "thinking",
        sequence: 2,
        text: "仍在处理",
        proposal_ids: [],
      }),
    )
    .mockResolvedValueOnce(
      Response.json({
        turn_id: "turn",
        status: "completed",
        sequence: 0,
        text: "最终答复",
        proposal_ids: [],
      }),
    );
  vi.stubGlobal("fetch", get);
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
  await act(async () => {
    setWorkspaceEventsConnected("ws", true);
  });
  expect(get).toHaveBeenCalledTimes(1);
  expect(hook.result.current).toMatchObject({ finished: false, text: "仍在处理" });
  await act(async () => {
    vi.advanceTimersByTime(DIRECTOR_SILENCE_RECOVERY_MS - 1);
  });
  expect(get).toHaveBeenCalledTimes(1);
  await act(async () => {
    vi.advanceTimersByTime(1);
  });
  expect(get).toHaveBeenCalledTimes(2);
  expect(hook.result.current).toMatchObject({ finished: true, text: "最终答复" });
  expect(read).toHaveBeenCalledWith("terminal");
  await act(async () => {
    vi.advanceTimersByTime(DIRECTOR_SILENCE_RECOVERY_MS * 20);
  });
  expect(get).toHaveBeenCalledTimes(2);
  hook.unmount();
});

it("backs off repeated quiet checks and rechecks when the page becomes visible", async () => {
  vi.useFakeTimers();
  const running = {
    turn_id: "turn",
    status: "thinking",
    sequence: 1,
    text: "处理中",
    proposal_ids: [],
  };
  const get = vi.fn(async () => Response.json(running));
  vi.stubGlobal("fetch", get);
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
  expect(get).toHaveBeenCalledTimes(1);
  await act(async () => {
    vi.advanceTimersByTime(DIRECTOR_SILENCE_RECOVERY_MS);
  });
  expect(get).toHaveBeenCalledTimes(2);
  await act(async () => {
    vi.advanceTimersByTime(DIRECTOR_SILENCE_RECOVERY_MS * 2 - 1);
  });
  expect(get).toHaveBeenCalledTimes(2);
  await act(async () => {
    vi.advanceTimersByTime(1);
  });
  expect(get).toHaveBeenCalledTimes(3);

  let visibility: DocumentVisibilityState = "hidden";
  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    get: () => visibility,
  });
  await act(async () => {
    document.dispatchEvent(new Event("visibilitychange"));
  });
  expect(get).toHaveBeenCalledTimes(3);
  visibility = "visible";
  await act(async () => {
    document.dispatchEvent(new Event("visibilitychange"));
  });
  expect(get).toHaveBeenCalledTimes(4);
  hook.unmount();
});
