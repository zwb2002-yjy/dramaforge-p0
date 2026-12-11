import { QueryClient, QueryClientProvider, QueryObserver } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ProductionFactsSse } from "../../src/components/sse/ProductionFactsSse";
import { setSelectedWorkspaceId } from "../../src/lib/navigationPreferences";

type Listener = (event: Event) => void;

class FakeEventSource {
  static readonly instances: FakeEventSource[] = [];
  readonly url: string;
  readonly withCredentials: boolean;
  private readonly listeners = new Map<string, Set<Listener>>();
  closed = false;

  constructor(url: string, init?: EventSourceInit) {
    this.url = url;
    this.withCredentials = init?.withCredentials ?? false;
    FakeEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: EventListenerOrEventListenerObject): void {
    const callback =
      typeof listener === "function" ? listener : (event: Event) => listener.handleEvent(event);
    const listeners = this.listeners.get(type) ?? new Set<Listener>();
    listeners.add(callback);
    this.listeners.set(type, listeners);
  }

  removeEventListener(type: string, listener: EventListenerOrEventListenerObject): void {
    const callback =
      typeof listener === "function" ? listener : (event: Event) => listener.handleEvent(event);
    this.listeners.get(type)?.delete(callback);
  }

  close(): void {
    this.closed = true;
  }

  emit(type: string, data: string): void {
    const event = new MessageEvent(type, { data });
    for (const listener of this.listeners.get(type) ?? []) listener(event);
  }
}

describe("ProductionFactsSse", () => {
  beforeEach(() => {
    window.localStorage.clear();
    FakeEventSource.instances.length = 0;
    Object.defineProperty(globalThis, "EventSource", {
      configurable: true,
      value: FakeEventSource,
      writable: true,
    });
  });

  afterEach(() => {
    window.history.replaceState({}, "", "/");
    vi.restoreAllMocks();
  });

  it("exposes a lost connection, checks the session once and reconciles committed facts after reconnection", async () => {
    window.history.replaceState({}, "", "/projects/p1/production");
    const client = new QueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    const fetcher = vi.spyOn(globalThis, "fetch").mockResolvedValue(Response.json({ id: "me" }));
    const rendered = render(
      <QueryClientProvider client={client}>
        <ProductionFactsSse workspaceId="w1" />
      </QueryClientProvider>,
    );
    const original = FakeEventSource.instances[0]!;
    act(() => {
      original.emit("error", "");
      original.emit("error", "");
    });
    await screen.findByText(/制作状态连接中断/);
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0]?.[0]).toBe("/api/v1/auth/me");
    fireEvent.click(screen.getByRole("button", { name: "重新连接" }));
    expect(original.closed).toBe(true);
    expect(FakeEventSource.instances[1]?.url).toBe(original.url);
    act(() => original.emit("open", ""));
    expect(invalidate).not.toHaveBeenCalled();
    act(() => FakeEventSource.instances[1]!.emit("open", ""));
    expect(screen.queryByText(/制作状态连接中断/)).not.toBeInTheDocument();
    expect(invalidate).toHaveBeenCalledTimes(1);
    const options = invalidate.mock.calls[0]?.[0];
    expect(options?.type).toBe("active");
    const affected = (key: string[]) => options?.predicate?.({ queryKey: key } as never);
    expect(affected(["production-run-history", "p1"])).toBe(true);
    expect(affected(["workspace-projects", "w1"])).toBe(true);
    expect(affected(["workspace-projects", "other"])).toBe(false);
    expect(affected(["production-run-history", "other"])).toBe(false);
    expect(affected(["edit-session", "p1"])).toBe(false);
    rendered.unmount();
  });

  it("coalesces Director events and refreshes active work on the shared disconnect timer", () => {
    vi.useFakeTimers();
    window.history.replaceState({}, "", "/projects/p1/production");
    const client = new QueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    const fetcher = vi.spyOn(globalThis, "fetch").mockResolvedValue(Response.json({ id: "me" }));
    const keys = {
      turn: ["director-turns", "p1", "shot", "s1"],
      film: ["edit-final-films", "p1", "e1"],
      goals: ["director-goals", "p1", "page"],
      other: ["director-turns", "p2", "shot", "s2"],
    };
    client.setQueryData(keys.turn, [{ status: "thinking" }]);
    client.setQueryData(keys.film, [{ status: "completed" }]);
    client.setQueryData(keys.goals, { items: [{ status: "running" }] });
    client.setQueryData(keys.other, [{ status: "thinking" }]);
    const view = render(
      <QueryClientProvider client={client}>
        <ProductionFactsSse workspaceId="w1" />
      </QueryClientProvider>,
    );
    const source = FakeEventSource.instances[0]!;
    const affected = (key: string[]) => {
      const query = client.getQueryCache().find({ queryKey: key });
      if (!query) throw new Error("Expected a registered query");
      return invalidate.mock.lastCall?.[0]?.predicate?.(query);
    };
    try {
      act(() => {
        source.emit("open", "");
        for (let index = 0; index < 2; index++) {
          source.emit(
            "director.turn.v1",
            JSON.stringify({ kind: "state_changed", workspace_id: "w1", project_id: "p1" }),
          );
        }
        vi.advanceTimersByTime(5000);
      });
      expect(invalidate).toHaveBeenCalledTimes(1);
      expect(affected(keys.turn)).toBe(true);
      expect(affected(keys.goals)).toBe(false);
      expect(affected(keys.other)).toBe(false);
      act(() => {
        source.emit("error", "");
        vi.advanceTimersByTime(5000);
      });
      expect(fetcher).toHaveBeenCalledTimes(1);
      expect(invalidate).toHaveBeenCalledTimes(2);
      expect(affected(keys.turn)).toBe(true);
      expect(affected(keys.goals)).toBe(true);
      expect(affected(keys.film)).toBe(false);
      expect(affected(keys.other)).toBe(false);
    } finally {
      view.unmount();
      vi.useRealTimers();
    }
  });

  it("subscribes with workspace scope and invalidates queries for the event project", async () => {
    setSelectedWorkspaceId("stale-workspace");
    const queryClient = new QueryClient();
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    const view = render(
      <QueryClientProvider client={queryClient}>
        <ProductionFactsSse workspaceId="workspace-1" />
      </QueryClientProvider>,
    );

    const source = FakeEventSource.instances[0];
    expect(source?.url).toBe("/api/v1/events/stream?workspace_id=workspace-1");
    expect(new URL(source!.url, "http://test").searchParams.getAll("workspace_id")).toEqual([
      "workspace-1",
    ]);
    expect(source?.withCredentials).toBe(true);

    source?.emit(
      "production.facts.v1",
      JSON.stringify({
        topic: "production.facts.v1",
        project_id: "project-1",
        payload: { project_id: "project-1" },
      }),
    );

    await waitFor(() => expect(invalidate).toHaveBeenCalledTimes(1));
    expect(invalidate.mock.calls[0]?.[1]).toEqual({ cancelRefetch: false });
    const options = invalidate.mock.calls[0]?.[0];
    expect(options).toEqual(expect.objectContaining({ predicate: expect.any(Function) }));
    const predicate = options && "predicate" in options ? options.predicate : undefined;
    expect(predicate?.({ queryKey: ["production-summary", "project-1"] } as never)).toBe(true);
    expect(predicate?.({ queryKey: ["production-summary", "project-2"] } as never)).toBe(false);

    view.unmount();
    expect(source?.closed).toBe(true);
  });
  it("rechecks production facts after a stale read already in flight", async () => {
    const client = new QueryClient();
    const key = ["production-summary", "project-1"];
    client.setQueryData(key, "cached");
    let resolveStale!: (value: string) => void;
    const stale = new Promise<string>((resolve) => {
      resolveStale = resolve;
    });
    const queryFn = vi.fn().mockReturnValueOnce(stale).mockResolvedValue("fresh");
    const observer = new QueryObserver(client, { queryKey: key, queryFn, refetchOnMount: false });
    const unsubscribe = observer.subscribe(() => undefined);
    const view = render(
      <QueryClientProvider client={client}>
        <ProductionFactsSse workspaceId="workspace-1" />
      </QueryClientProvider>,
    );
    try {
      const read = observer.refetch();
      FakeEventSource.instances[0]!.emit(
        "production.facts.v1",
        JSON.stringify({
          topic: "production.facts.v1",
          project_id: "project-1",
          payload: { project_id: "project-1" },
        }),
      );
      await waitFor(() => expect(client.getQueryState(key)?.isInvalidated).toBe(true));
      expect(queryFn).toHaveBeenCalledTimes(1);
      resolveStale("stale");
      await read;
      await waitFor(() => expect(client.getQueryData(key)).toBe("fresh"));
      expect(queryFn).toHaveBeenCalledTimes(2);
    } finally {
      resolveStale("stale");
      unsubscribe();
      view.unmount();
      client.clear();
    }
  });

  it("coalesces bursts and does not refresh settings, scripts, drafts or another shot", async () => {
    const client = new QueryClient();
    const entries = [
      ["production-summary", "p1"],
      ["project-model-profile", "p1"],
      ["script-workspace", "p1"],
      ["edit-session", "p1", "cut"],
      ["shot-workbench", "p1", "s1"],
      ["shot-workbench", "p1", "s2"],
      ["production-summary", "p2"],
    ];
    for (const key of entries) client.setQueryData(key, {});
    client.setQueryData(["scene-workspace", "p1", "scene1"], { shots: [{ id: "s1" }] });
    client.setQueryData(["scene-workspace", "p1", "scene2"], { shots: [{ id: "s2" }] });
    const invalidate = vi.spyOn(client, "invalidateQueries");
    render(
      <QueryClientProvider client={client}>
        <ProductionFactsSse workspaceId="w1" />
      </QueryClientProvider>,
    );
    const source = FakeEventSource.instances[0]!;
    act(() => {
      for (let index = 0; index < 50; index++)
        source.emit(
          "production.facts.v1",
          JSON.stringify({
            topic: "production.facts.v1",
            workspace_id: "w1",
            project_id: "p1",
            payload: { project_id: "p1", notice: { kind: "execution_changed", shot_id: "s1" } },
          }),
        );
    });
    await waitFor(() => expect(invalidate).toHaveBeenCalledTimes(1));
    for (const key of [entries[0], entries[4], ["scene-workspace", "p1", "scene1"]]) {
      expect(client.getQueryState(key!)?.isInvalidated).toBe(true);
    }
    for (const key of [
      entries[1],
      entries[2],
      entries[3],
      entries[5],
      entries[6],
      ["scene-workspace", "p1", "scene2"],
    ]) {
      expect(client.getQueryState(key!)?.isInvalidated).toBe(false);
    }
  });

  it("invalidates formal projections only when Formal actually changes", async () => {
    const client = new QueryClient();
    const key = ["opencut-manifest", "p1"];
    client.setQueryData(key, {});
    const invalidate = vi.spyOn(client, "invalidateQueries");
    render(
      <QueryClientProvider client={client}>
        <ProductionFactsSse workspaceId="w1" />
      </QueryClientProvider>,
    );
    const source = FakeEventSource.instances[0]!;
    const emit = (kind: string) =>
      source.emit(
        "production.facts.v1",
        JSON.stringify({
          topic: "production.facts.v1",
          project_id: "p1",
          payload: { notice: { kind, shot_id: "s1" } },
        }),
      );
    emit("execution_changed");
    await waitFor(() => expect(invalidate).toHaveBeenCalledTimes(1));
    expect(client.getQueryState(key)?.isInvalidated).toBe(false);
    emit("formal_selected");
    await waitFor(() => expect(invalidate).toHaveBeenCalledTimes(2));
    expect(client.getQueryState(key)?.isInvalidated).toBe(true);
  });

  it("discards pending notices on a workspace switch and ignores invalid envelopes", async () => {
    const client = new QueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    const view = (id: string) => (
      <QueryClientProvider client={client}>
        <ProductionFactsSse workspaceId={id} />
      </QueryClientProvider>
    );
    const rendered = render(view("w1"));
    const old = FakeEventSource.instances[0]!;
    old.emit(
      "production.facts.v1",
      JSON.stringify({ topic: "production.facts.v1", project_id: "p1" }),
    );
    rendered.rerender(view("w2"));
    const current = FakeEventSource.instances[1]!;
    current.emit("production.facts.v1", "bad-json");
    current.emit(
      "production.facts.v1",
      JSON.stringify({
        topic: "production.facts.v1",
        workspace_id: "w1",
        project_id: "p1",
      }),
    );
    current.emit(
      "production.facts.v1",
      JSON.stringify({
        topic: "production.facts.v1",
        project_id: "p1",
        payload: { project_id: "p2" },
      }),
    );
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 200));
    });
    expect(old.closed).toBe(true);
    expect(invalidate).not.toHaveBeenCalled();
  });
});
