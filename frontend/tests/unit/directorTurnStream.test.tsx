import { act, renderHook } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { useDirectorTurnStream } from "../../src/features/director/useDirectorTurnStream";

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("polls only while disconnected and closes the old subscription when the project changes", () => {
  vi.useFakeTimers();
  const sources: Stream[] = [];
  class Stream extends EventTarget {
    onopen: (() => void) | null = null;
    onerror: (() => void) | null = null;
    close = vi.fn();
    constructor() {
      super();
      sources.push(this);
    }
  }
  vi.stubGlobal("EventSource", Stream);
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
  const first = sources[0];
  act(() => {
    first.onopen?.();
    vi.advanceTimersByTime(9000);
  });
  expect(read).not.toHaveBeenCalled();
  act(() => {
    first.onerror?.();
    vi.advanceTimersByTime(3000);
  });
  expect(read.mock.calls).toEqual([["fallback"]]);
  act(() => {
    first.onopen?.();
    vi.advanceTimersByTime(6000);
  });
  expect(read).toHaveBeenCalledTimes(1);
  hook.rerender({ projectId: "p2" });
  expect(first.close).toHaveBeenCalledOnce();
  act(() => {
    first.dispatchEvent(
      new MessageEvent("token_delta", {
        data: JSON.stringify({ turn_id: "turn", text: "old session" }),
        lastEventId: "12",
      }),
    );
  });
  expect(hook.result.current).toBeNull();
  hook.unmount();
  expect(sources[1].close).toHaveBeenCalledOnce();
});
