import { ProductionFactsSse } from "../../src/components/sse/ProductionFactsSse";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { setSelectedWorkspaceId } from "../../src/lib/navigationPreferences";
import { UiProvider } from "../../src/components/ui";
import {
  StudioSelection,
  StudioSubjectContext,
} from "../../src/components/workstation/StudioSelection";
import { DirectorWorkTrace } from "../../src/features/director/DirectorWorkTrace";
import { CreativeDirectionPanel } from "../../src/features/script/CreativeDirectionPanel";
import type { ShotLite } from "../../src/features/shots/api";
import { selectValue } from "./selectValue";

const PROJECT = "11111111-1111-4111-8111-111111111111";

function json(body: unknown, status = 200) {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    }),
  );
}

function renderPanel(withWorkspaceStream = false) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <UiProvider>
      <QueryClientProvider client={client}>
        {withWorkspaceStream && <ProductionFactsSse workspaceId="studio" />}
        <CreativeDirectionPanel projectId={PROJECT} />
      </QueryClientProvider>
    </UiProvider>,
  );
}

async function openDirectionTool() {
  fireEvent.click(screen.getByRole("button", { name: "创意助手工具" }));
  fireEvent.click(await screen.findByRole("menuitem", { name: "创作方向" }));
}

afterEach(() => {
  vi.unstubAllGlobals();
  sessionStorage.clear();
});

describe("CreativeDirectionPanel", () => {
  it("sends the exact chosen saved speaker through the single ordinary conversation", async () => {
    const thread = { id: "thread", scope_type: "project", scope_entity_id: PROJECT };
    const asset = "22222222-2222-4222-8222-222222222222";
    const version = "33333333-3333-4333-8333-333333333333";
    const shot: ShotLite = {
      id: "44444444-4444-4444-8444-444444444444",
      project_id: PROJECT,
      scene_id: "scene-A",
      shot_number: 1,
      shot_type: "",
      camera_move: "",
      visual_description: "石桥",
      dialogue: "灯已经挂好了。",
      duration_seconds: "2",
      status: "draft",
      sort_order: 1,
      version: 4,
      director_state: {
        production_participations: [
          { asset_id: asset, asset_version_id: version, dialogue_role: "none" },
        ],
      },
      image_prompt: "",
      video_prompt: "",
      formal_keyframe_artifact_id: null,
      formal_video_artifact_id: null,
      formal_composite_artifact_id: null,
    };
    const writes: Record<string, unknown>[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const path = new URL(String(input), "http://local.test").pathname;
        if (path.endsWith("/auth/me")) return json({ id: "owner" });
        if (path.endsWith("/auth/csrf")) return json({ csrf_token: "csrf" });
        if (path.endsWith("/threads")) return json(thread);
        if (path.endsWith(`/assets/${asset}/versions`))
          return json([
            {
              id: "later-version",
              asset_id: asset,
              name: "不是已选版本",
              kind: "character",
              status: "formal",
              version_number: 3,
            },
            {
              id: version,
              asset_id: asset,
              name: "阿岚",
              kind: "character",
              status: "historical",
              version_number: 2,
            },
          ]);
        if (path.endsWith("/threads/thread/messages")) {
          const body = JSON.parse(String(init?.body));
          writes.push(body);
          return json(
            {
              thread_id: thread.id,
              turn_id: "casting-turn",
              request_key: body.request_key,
              accepted_revision: 1,
              status: "queued",
            },
            202,
          );
        }
        if (path.endsWith("/threads/thread"))
          return json({ ...thread, offset: 0, limit: 20, total: 0, messages: [] });
        return json(null);
      }),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <UiProvider>
        <QueryClientProvider client={client}>
          <StudioSubjectContext.Provider
            value={{
              label: "已保存镜头",
              context: { selected_refs: [{ kind: "shot", id: shot.id }] },
              expectedVersions: { [`shot:${shot.id}`]: shot.version },
              pending: false,
            }}
          >
            <CreativeDirectionPanel
              projectId={PROJECT}
              shotScope={{ shot, dirty: false, onApplied: vi.fn() }}
            />
          </StudioSubjectContext.Provider>
        </QueryClientProvider>
      </UiProvider>,
    );
    fireEvent.click(await screen.findByRole("button", { name: "安排这句对白的说话人" }));
    const choose = await screen.findByRole("button", { name: "阿岚（角色版本 2）" });
    expect(writes).toHaveLength(0);
    expect(screen.queryByText("不是已选版本")).not.toBeInTheDocument();
    fireEvent.click(choose);
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      intent: "conversation",
      content: "为当前这句对白安排我选中的说话人。",
      resume_policy: "manual",
      ui_context: {
        selected_refs: [
          { kind: "shot", id: shot.id },
          { kind: "asset", id: asset },
        ],
      },
      expected_versions: { [`shot:${shot.id}`]: shot.version },
    });
  });

  it("sends reviewed frames only on message submit and links the result to the same positions", async () => {
    const thread = { id: "thread", scope_type: "project", scope_entity_id: PROJECT };
    const parts = [250, 1250].map((frame_time_ms) => ({
      kind: "artifact" as const,
      artifact_id: "take-A",
      expected_content_hash: "a".repeat(64),
      transform: { frame_time_ms, max_edge: 560 },
    }));
    const context = {
      selected_refs: [
        { kind: "shot", id: "shot-A" },
        { kind: "artifact", id: "take-A" },
      ],
    };
    const writes: Record<string, unknown>[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const path = new URL(String(input), "http://local.test").pathname;
        if (path.endsWith("/auth/me")) return json({ id: "owner" });
        if (path.endsWith("/auth/csrf")) return json({ csrf_token: "csrf" });
        if (path.endsWith("/threads")) return json(thread);
        if (path.endsWith("/threads/thread/messages")) {
          const body = JSON.parse(String(init?.body));
          writes.push(body);
          return json(
            {
              thread_id: thread.id,
              turn_id: "review-turn",
              request_key: body.request_key,
              accepted_revision: 1,
              status: "queued",
            },
            202,
          );
        }
        if (path.endsWith("/requests")) {
          return json({
            acceptance: { request_key: writes[0]?.request_key },
            turn: { status: "completed", transport_status: "succeeded" },
          });
        }
        if (path.endsWith("/threads/thread")) {
          return json({
            ...thread,
            offset: 0,
            limit: 20,
            total: writes.length ? 1 : 0,
            messages: writes.length
              ? [
                  {
                    id: "review-reply",
                    turn_id: "review-turn",
                    role: "assistant",
                    content: "证据 2 有画面差异；其余画面、音频和字幕未检查。",
                    context,
                    media_parts: parts,
                    frame_review: true,
                  },
                ]
              : [],
          });
        }
        return json(null);
      }),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <UiProvider>
        <QueryClientProvider client={client}>
          <StudioSelection.Provider
            value={{
              media: null,
              attachment: {
                label: "本次审片",
                frameReview: { shotId: "shot-A", shotVersion: 4, parts },
              },
              show: vi.fn(),
              showAttachment: vi.fn(),
            }}
          >
            <CreativeDirectionPanel projectId={PROJECT} />
          </StudioSelection.Provider>
        </QueryClientProvider>
      </UiProvider>,
    );
    expect(await screen.findByLabelText("将随消息发送的审片画面")).toBeVisible();
    expect(writes).toHaveLength(0);
    const composer = screen.getByRole("textbox", { name: "给导演的想法" });
    fireEvent.change(composer, { target: { value: "请比较这两帧" } });
    const send = screen.getByRole("button", { name: "发送给导演" });
    await waitFor(() => expect(send).toBeEnabled());
    fireEvent.click(send);
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      frame_review: true,
      intent: "conversation",
      media_parts: parts,
      ui_context: context,
      expected_versions: { "shot:shot-A": 4 },
    });
    const link = await screen.findByRole("link", { name: /查看证据 2/ });
    const location = new URL(link.getAttribute("href")!, "http://local.test");
    expect(location.searchParams.get("artifactId")).toBe("take-A");
    expect(location.searchParams.get("frameTimeMs")).toBe("1250");
    expect(location.searchParams.get("tool")).toBe("review");
  });

  it("discloses active and expired discussion memory and reports forgotten entries", async () => {
    const thread = { id: "thread", scope_type: "project", scope_entity_id: PROJECT };
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const path = new URL(String(input), "http://local.test").pathname;
        if (path.endsWith("/auth/me")) return json({ id: "owner" });
        if (path.endsWith("/threads")) return json(thread);
        if (path.endsWith("/threads/thread")) {
          return json({
            ...thread,
            messages: [],
            offset: 0,
            limit: 20,
            total: 0,
            has_more: false,
            has_previous: false,
            memory: {
              items: [
                { id: "a", status: "active", quotes: ["保留拱洞"], evidence_message_ids: ["m1"] },
                {
                  id: "b",
                  status: "stale",
                  quotes: ["原镜头用广角"],
                  evidence_message_ids: ["m2"],
                },
              ],
              forgotten_in_last_update: 1,
            },
          });
        }
        return json({});
      }),
    );
    renderPanel();
    fireEvent.click(await screen.findByRole("button", { name: /^对话记忆$/ }));
    expect(screen.getByText("保留拱洞")).toBeVisible();
    expect(screen.getByText("已过期，仅供回顾。", { exact: true })).toBeInTheDocument();
    expect(screen.getByText("上次更新已忘记 1 条记忆。")).toBeInTheDocument();
  });

  it("saves and removes a versioned personal creative skill on explicit clicks", async () => {
    const thread = { id: "thread", scope_type: "project", scope_entity_id: PROJECT };
    const quote = "喜欢低饱和画面";
    const preferenceId = "a".repeat(64);
    let skill: {
      version: number;
      status: string;
      quotes: string[];
      source_preference_id?: string;
    } | null = null;
    const mutations: unknown[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), "http://local.test");
        if (url.pathname.endsWith("/auth/me")) return json({ id: "owner" });
        if (url.pathname.endsWith("/auth/csrf")) return json({ csrf_token: "csrf" });
        if (url.pathname.endsWith("/threads")) return json(thread);
        if (url.pathname.endsWith("/personal-creative-skill")) {
          mutations.push([init?.method, init?.body, url.searchParams.get("expected_version")]);
          skill =
            init?.method === "PUT"
              ? {
                  version: 1,
                  status: "active",
                  quotes: [quote],
                  source_preference_id: preferenceId,
                }
              : { version: 2, status: "removed", quotes: [] };
          return json(skill);
        }
        if (url.pathname.endsWith("/threads/thread")) {
          return json({
            ...thread,
            messages: [],
            offset: 0,
            limit: 20,
            total: 0,
            has_more: false,
            has_previous: false,
            personal_creative_skill: skill,
            memory: {
              items: [
                {
                  id: preferenceId,
                  status: "active",
                  quotes: [quote],
                  evidence_message_ids: ["m1"],
                  personal_skill_eligible: true,
                },
              ],
              forgotten_in_last_update: 0,
            },
          });
        }
        return json({});
      }),
    );
    renderPanel();
    fireEvent.click(await screen.findByRole("button", { name: "对话记忆" }));
    expect(mutations).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "保存为项目个人创作技能" }));
    expect(await screen.findByText(/个人创作技能 · 第 1 版/)).toBeVisible();
    expect(mutations[0]).toEqual([
      "PUT",
      JSON.stringify({
        source_thread_id: thread.id,
        source_preference_id: preferenceId,
        expected_version: 0,
      }),
      null,
    ]);
    fireEvent.click(screen.getByRole("button", { name: "移除个人创作技能" }));
    await waitFor(() =>
      expect(screen.queryByText(/个人创作技能 · 第 1 版/)).not.toBeInTheDocument(),
    );
    expect(mutations[1]).toEqual(["DELETE", undefined, "1"]);
  });

  it("keeps the transcript at the newest message while content grows and leaves it alone otherwise", async () => {
    const observers: ManualResizeObserver[] = [];
    class ManualResizeObserver implements ResizeObserver {
      readonly targets = new Set<Element>();
      readonly callback: ResizeObserverCallback;
      disconnected = false;
      constructor(callback: ResizeObserverCallback) {
        this.callback = callback;
        observers.push(this);
      }
      observe(target: Element) {
        this.targets.add(target);
      }
      unobserve(target: Element) {
        this.targets.delete(target);
      }
      disconnect() {
        this.disconnected = true;
        this.targets.clear();
      }
    }
    vi.stubGlobal("ResizeObserver", ManualResizeObserver);
    const thread = { id: "thread", scope_type: "project", scope_entity_id: PROJECT };
    const messages = [{ id: "first", role: "assistant", content: "已有对话", turn_id: null }];
    const page = {
      ...thread,
      messages,
      offset: 0,
      limit: 20,
      total: 1,
      has_more: false,
      has_previous: false,
    };
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const path = new URL(String(input), "http://local.test").pathname;
        if (path.endsWith("/auth/me")) return json({ id: "owner" });
        if (path.endsWith("/threads")) return json(thread);
        return json(page);
      }),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const player: { current: HTMLVideoElement | null } = { current: null };
    const show = vi.fn();
    const view = (id: string, video = false) => (
      <UiProvider>
        <QueryClientProvider client={client}>
          <StudioSelection.Provider
            value={{
              media: {
                id,
                shotId: id,
                url: `/fixture/${id}`,
                video,
                player,
                contentHash: "a".repeat(64),
              },
              attachment: null,
              showAttachment: show,
              show,
            }}
          >
            <CreativeDirectionPanel projectId={PROJECT} />
          </StudioSelection.Provider>
        </QueryClientProvider>
      </UiProvider>
    );
    const rendered = render(view("image-one"));
    await screen.findByText("已有对话");
    const log = screen.getByRole("log", { name: "项目对话记录" });
    let contentHeight = 600;
    let viewportHeight = 200;
    let scrollTop = 0;
    Object.defineProperties(log, {
      scrollHeight: { configurable: true, get: () => contentHeight },
      clientHeight: { configurable: true, get: () => viewportHeight },
      scrollTop: {
        configurable: true,
        get: () => scrollTop,
        set: (value: number) => {
          scrollTop = value;
        },
      },
    });
    rendered.rerender(view("image-two"));
    expect(screen.getByRole("img", { name: "当前选中的画面" })).toHaveAttribute(
      "src",
      "/fixture/image-two",
    );
    // Selecting same-size media must not move the transcript the user is reading.
    expect(log.scrollTop).toBe(0);
    // jsdom reports no layout, so geometry can only arrive through observer entries.
    // The tracked content element is the one the transcript observes beside the log.
    const observer = observers.find((item) => item.targets.size === 2 && item.targets.has(log))!;
    const content = [...observer.targets].find((target) => target !== log)!;
    const resize = (nextContent: number, nextViewport = viewportHeight) => {
      contentHeight = nextContent;
      viewportHeight = nextViewport;
      const entries = [
        { target: log, height: viewportHeight },
        { target: content, height: contentHeight },
      ].map(
        ({ target, height }) =>
          ({
            target,
            contentRect: {
              x: 0,
              y: 0,
              top: 0,
              left: 0,
              right: 300,
              bottom: height,
              width: 300,
              height,
              toJSON: () => ({ width: 300, height }),
            },
            borderBoxSize: [{ inlineSize: 300, blockSize: height }],
            contentBoxSize: [{ inlineSize: 300, blockSize: height }],
            devicePixelContentBoxSize: [{ inlineSize: 300, blockSize: height }],
          }) satisfies ResizeObserverEntry,
      );
      act(() => observer.callback(entries, observer));
    };
    resize(600);
    expect(log.scrollTop).toBe(400);
    rendered.rerender(view("video-three", true));
    resize(600); // The same size again: a media selection render leaves the position alone.
    expect(log.scrollTop).toBe(400);
    resize(800); // A loaded media/context block genuinely changes the content's height.
    expect(log.scrollTop).toBe(600);
    fireEvent.wheel(log, { deltaY: -100 });
    log.scrollTop = 120;
    fireEvent.scroll(log);
    act(() => {
      client.setQueryData(["direction-thread", PROJECT, thread.id], {
        ...page,
        messages: [...messages, { id: "late", role: "assistant", content: "晚到的回复" }],
        total: 2,
      });
    });
    await screen.findByText("晚到的回复");
    resize(1000);
    resize(1000, 150);
    // Reading older messages keeps its place even though the content keeps growing.
    expect(log.scrollTop).toBe(120);
    log.scrollTop = 850;
    fireEvent.scroll(log); // Returning to the bottom resumes following real size changes.
    resize(1200);
    expect(log.scrollTop).toBe(1050);
    resize(1200, 250);
    expect(log.scrollTop).toBe(950);
    rendered.unmount();
    // No observable alternative in jsdom: a live observer would keep writing to the
    // detached list after the panel is gone.
    expect(observer.disconnected).toBe(true);
  });

  it.each([false, true])(
    "preserves the input after a context failure and prioritizes unknown submission=%s",
    async (unknownSubmission) => {
      const messages: Array<Record<string, unknown>> = [];
      const writes: string[] = [];
      const thread = { id: "thread", scope_type: "project", scope_entity_id: PROJECT };
      vi.stubGlobal(
        "fetch",
        vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
          const url = new URL(String(input), "http://local.test");
          if (init?.method === "POST") writes.push(url.pathname);
          if (url.pathname.endsWith("/auth/me")) return json({ id: "owner" });
          if (url.pathname.endsWith("/auth/csrf")) return json({ csrf_token: "csrf" });
          if (url.pathname.endsWith("/threads"))
            return json(init?.method === "POST" ? thread : null);
          if (url.pathname.endsWith("/threads/thread/messages")) {
            const body = JSON.parse(String(init?.body));
            messages.push(body);
            return json(
              {
                thread_id: thread.id,
                turn_id: "turn",
                request_key: body.request_key,
                status: "queued",
              },
              202,
            );
          }
          if (url.pathname.endsWith("/requests"))
            return json({
              acceptance: { request_key: messages.at(-1)?.request_key },
              turn: {
                status: "failed",
                stop_reason: "context_limit",
                transport_status: unknownSubmission ? "unknown_submission" : "succeeded",
              },
            });
          return json({ ...thread, messages: [] });
        }),
      );
      renderPanel();
      const composer = screen.getByRole("textbox", { name: "给导演的想法" });
      fireEvent.change(composer, { target: { value: "保留古桥的完整历史依据" } });
      fireEvent.click(screen.getByRole("button", { name: "发送给导演" }));
      await screen.findByText(
        unknownSubmission ? /模型还没有返回确定结果/ : /请聚焦一个场景或镜头/,
      );
      expect(composer).toHaveValue(unknownSubmission ? "" : "保留古桥的完整历史依据");
      expect(messages).toHaveLength(1);
      expect(messages[0]).toMatchObject({
        content: "保留古桥的完整历史依据",
        intent: "conversation",
      });
      expect(writes).toEqual([
        `/api/v1/projects/${PROJECT}/director/threads`,
        `/api/v1/projects/${PROJECT}/director/threads/thread/messages`,
      ]);
      if (unknownSubmission)
        expect(screen.queryByText(/请聚焦一个场景或镜头/)).not.toBeInTheDocument();
    },
  );

  it("shows a stopped film proposal's source-permission guidance and does not replay it", async () => {
    const thread = { id: "thread", scope_type: "project", scope_entity_id: PROJECT };
    const intent = "用这张静图做宣传片，配中文旁白";
    const writes: string[] = [];
    let requestKey = "";
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const path = new URL(String(input), "http://local.test").pathname;
        if (path.endsWith("/auth/me")) return json({ id: "owner" });
        if (path.endsWith("/auth/csrf")) return json({ csrf_token: "csrf" });
        if (path.endsWith("/threads"))
          return json(requestKey || init?.method === "POST" ? thread : null);
        const turn = {
          id: "turn",
          turn_id: "turn",
          thread_id: thread.id,
          status: "stale",
          wait_reason: "context_stale",
          stop_reason: "context_stale",
          transport_status: "succeeded",
          request_key: requestKey,
        };
        if (init?.method === "POST") {
          writes.push(path);
          expect(path.endsWith("/threads/thread/messages")).toBe(true);
          const body = JSON.parse(String(init.body));
          expect(body).toMatchObject({ intent: "create_goal", content: intent });
          requestKey = body.request_key;
          return json({ ...turn, status: "queued" }, 202);
        }
        if (path.endsWith("/director/turns/turn")) return json(turn);
        if (path.endsWith("/requests"))
          return json({
            acceptance: { request_key: requestKey, thread_id: thread.id, turn_id: turn.id },
            turn: {
              ...turn,
              proposal_ids: [],
              plan_id: null,
              retry_candidate: false,
              next_step: "请先核对资料版本和本次用途许可，再重新发起。",
            },
          });
        if (path.endsWith("/threads/thread"))
          return json({
            ...thread,
            messages: requestKey
              ? [{ id: "input", turn_id: turn.id, role: "user", content: intent }]
              : [],
          });
        return json(null);
      }),
    );
    const panel = renderPanel();
    const composer = screen.getByRole("textbox", { name: "给导演的想法" });
    fireEvent.change(composer, { target: { value: intent } });
    const makePlan = screen.getByRole("button", { name: "制定完整制作方案" });
    await waitFor(() => expect(makePlan).toBeEnabled());
    fireEvent.click(makePlan);

    const guidance = "无法核对本轮所用内容的版本或许可。请先核对资料及本次用途，再重新发起。";
    expect(await screen.findByText(guidance)).toHaveAttribute("role", "alert");
    expect(composer).toHaveValue(intent);
    expect(screen.queryByText(/要修改的内容已更新/)).not.toBeInTheDocument();
    panel.unmount();

    renderPanel();
    expect(await screen.findByText(guidance)).toHaveAttribute("role", "alert");
    expect(screen.queryByRole("button", { name: /重新发起/ })).not.toBeInTheDocument();
    expect(writes).toEqual([`/api/v1/projects/${PROJECT}/director/threads/thread/messages`]);
  });

  it("continues an unfinished plan in the same goal without confirming or creating another goal", async () => {
    const messages: Array<Record<string, unknown>> = [];
    const writes: string[] = [];
    const thread = { id: "thread", scope_type: "project", scope_entity_id: PROJECT };
    const goal = {
      id: "goal",
      project_id: PROJECT,
      source_thread_id: thread.id,
      goal: "两集灯会短片",
      status: "planning",
      desired_state: "run",
      current_plan_id: null,
      revision: 4,
      available_actions: [],
    };
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), "http://local.test");
        if (init?.method === "POST") writes.push(url.pathname);
        if (url.pathname.endsWith("/auth/me")) return json({ id: "owner" });
        if (url.pathname.endsWith("/auth/csrf")) return json({ csrf_token: "csrf" });
        if (url.pathname.endsWith("/threads")) return json(init?.method === "POST" ? thread : null);
        if (url.pathname.endsWith("/threads/thread/messages")) {
          const body = JSON.parse(String(init?.body));
          messages.push(body);
          return json(
            {
              thread_id: thread.id,
              turn_id: `turn-${messages.length}`,
              master_run_id: goal.id,
              request_key: body.request_key,
              accepted_revision: 1,
              status: "queued",
            },
            202,
          );
        }
        if (url.pathname.endsWith("/requests"))
          return json({
            acceptance: { request_key: messages.at(-1)?.request_key },
            turn: { status: "awaiting_user", transport_status: "succeeded" },
          });
        if (url.pathname.endsWith("/master-runs/goal")) return json(goal);
        if (url.pathname.endsWith("/plans")) return json([]);
        return json({ ...thread, messages: [] });
      }),
    );
    renderPanel();
    const composer = screen.getByRole("textbox", { name: "给导演的想法" });
    fireEvent.change(composer, { target: { value: "两集灯会短片" } });
    fireEvent.click(screen.getByRole("button", { name: "制定完整制作方案" }));
    const continuePlan = await screen.findByRole("button", { name: "按这条要求继续制定方案" });
    await waitFor(() => expect(composer).toHaveValue(""));
    fireEvent.change(composer, { target: { value: "每集五秒，先讲扎灯再讲游灯" } });
    fireEvent.click(continuePlan);
    await waitFor(() => expect(messages).toHaveLength(2));
    expect(messages[0].intent).toBe("create_goal");
    expect(messages[1]).toMatchObject({
      intent: "revise_goal",
      master_run_id: goal.id,
      expected_run_revision: 4,
      content: "每集五秒，先讲扎灯再讲游灯",
    });
    expect(messages[1].request_key).not.toBe(messages[0].request_key);
    expect(writes).toEqual([
      `/api/v1/projects/${PROJECT}/director/threads`,
      `/api/v1/projects/${PROJECT}/director/threads/thread/messages`,
      `/api/v1/projects/${PROJECT}/director/threads/thread/messages`,
    ]);
  });

  it("sends and retries an interjection with one identity on LAN HTTP", async () => {
    setSelectedWorkspaceId("studio");
    vi.stubGlobal("crypto", { getRandomValues: crypto.getRandomValues.bind(crypto) });
    const writes: Array<{ target: string; body: Record<string, unknown> }> = [];
    const thread = { id: "thread", scope_type: "project", scope_entity_id: PROJECT };
    let firstKey = "";
    let commandContent = "";
    let lostResponse = false;
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) return json({ id: "owner" });
        if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf" });
        if (url.includes("/threads?")) return json(thread);
        if (url.endsWith("/threads/thread/messages")) {
          const body = JSON.parse(String(init?.body));
          firstKey = body.request_key;
          writes.push({ target: "new-turn", body });
          return json({ thread_id: "thread", turn_id: "turn-1", request_key: firstKey }, 202);
        }
        if (url.endsWith("/agent/turns/turn-1/interjections")) {
          const body = JSON.parse(String(init?.body));
          expect((init?.headers as Record<string, string>)["X-Workspace-Id"]).toBe("studio");
          writes.push({ target: "turn-1", body });
          if (!lostResponse) {
            lostResponse = true;
            return Promise.reject(new TypeError("模拟网络断开"));
          }
          commandContent = body.content;
          return json(
            { turn_id: "turn-1", message_id: "command", sequence: 1, consumed: false },
            202,
          );
        }
        if (url.includes("/requests?")) {
          return json({
            acceptance: { thread_id: "thread", turn_id: "turn-1", request_key: firstKey },
            turn: { turn_id: "turn-1", thread_id: "thread", status: "thinking", version: 2 },
          });
        }
        return json({
          ...thread,
          messages: commandContent
            ? [
                {
                  id: "command",
                  role: "user",
                  turn_id: "turn-1",
                  content: commandContent,
                  interjection_status: "pending",
                },
              ]
            : [],
        });
      }),
    );
    const panel = renderPanel();
    try {
      const composer = screen.getByRole("textbox", { name: "给导演的想法" });
      fireEvent.change(composer, { target: { value: "先制定灯会故事" } });
      fireEvent.click(screen.getByRole("button", { name: "发送给导演" }));
      const interject = await screen.findByRole("button", { name: "在本轮插话" });
      fireEvent.change(composer, { target: { value: "补充一下，只用一个人物" } });
      fireEvent.click(interject);
      await screen.findByRole("alert");
      expect(composer).toHaveValue("补充一下，只用一个人物");
      fireEvent.click(interject);
      expect(await screen.findByText("运行中插话 · 等待导演读取")).toBeVisible();
      expect(composer).toHaveValue("");
      expect(writes).toHaveLength(3);
      expect(writes[0]).toMatchObject({
        target: "new-turn",
        body: { content: "先制定灯会故事", intent: "conversation" },
      });
      expect(writes[1]).toMatchObject({
        target: "turn-1",
        body: {
          content: "补充一下，只用一个人物",
          thread_id: "thread",
        },
      });
      expect(writes[1].body.request_key).toMatch(/^interject:[a-f0-9]{32}$/);
      expect(writes[1].body.request_key).not.toBe(firstKey);
      expect(writes[2]).toEqual(writes[1]);
    } finally {
      panel.unmount();
      setSelectedWorkspaceId(null);
    }
  });

  it("compares the director's alternatives and saves only after the owner chooses and confirms", async () => {
    const options = [
      { direction: "观察扎灯工序", reason: "由动作串起时间", cultural_basis: "合成访谈记录" },
      {
        direction: "从孩子视角游灯市",
        reason: "视角相对集中",
        cultural_basis: "灯市布置待核实，人物为虚构",
      },
    ];
    const content = options
      .map((o) => `方向：${o.direction}\n理由：${o.reason}\n文化依据：${o.cultural_basis}`)
      .join("\n\n");
    const posts: unknown[] = [];
    let saved: Record<string, unknown> = {
      profile_version: 3,
      direction: "已有方向",
      comparison: null,
    };
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith("/auth/csrf")) return json({ csrf_token: "test" });
        if (url.includes("/threads?"))
          return json({ id: "thread", scope_type: "project", scope_entity_id: PROJECT });
        if (url.includes("/threads/thread?"))
          return json({
            messages: [
              {
                id: "response",
                role: "assistant",
                content,
                citations: [
                  {
                    doc_id: "fixed-knowledge",
                    revision_id: "fixed-knowledge-version",
                    scope: "institution",
                    kind: "knowledge",
                    chunk_id: "fixed-chunk",
                    content_hash: "1".repeat(64),
                    title: "合成访谈",
                    locator: "第 3 段",
                  },
                ],
                knowledge_ref: {
                  reference_id: "project-reference",
                  revision_id: "fixed-knowledge-version",
                  content_hash: "1".repeat(64),
                },
              },
            ],
          });
        if (url.endsWith("/creative-direction") && init?.method === "POST") {
          const body = JSON.parse(String(init.body));
          posts.push(body);
          saved = { profile_version: 4, direction: body.direction, comparison: body.comparison };
        }
        return json(saved);
      }),
    );
    const first = renderPanel();
    fireEvent.click(await screen.findByRole("button", { name: "比较这组方向" }));
    expect(await screen.findByLabelText("方向 2 · 文化依据或待核实之处")).toHaveValue(
      options[1].cultural_basis,
    );
    expect(screen.getByLabelText("创作方向")).toHaveValue("已有方向");
    const option = within(screen.getByRole("group", { name: "方向 2" }));
    fireEvent.click(option.getByRole("button", { name: "逐点标注出处或创作" }));
    fireEvent.click(option.getByRole("button", { name: "增加表达点" }));
    expect(option.getByRole("button", { name: "选方向 2 为草稿" })).toBeDisabled();
    fireEvent.change(option.getByLabelText("方向 2 · 表达点 1"), {
      target: { value: "此处保留灯市入口" },
    });
    await selectValue(
      option.getByRole("combobox", { name: "方向 2 · 表达点 1 · 依据" }),
      `fixed-chunk:${"1".repeat(64)}`,
    );
    fireEvent.click(screen.getByRole("button", { name: "明确否决方向 1" }));
    expect(screen.getByRole("button", { name: "选方向 2 为草稿" })).toBeDisabled();
    fireEvent.change(screen.getByLabelText("方向 1 · 禁用词句"), {
      target: { value: "必去打卡" },
    });
    expect(screen.getByRole("button", { name: "选方向 1 为草稿" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "选方向 2 为草稿" }));
    expect(screen.getByLabelText("创作方向")).toHaveValue(options[1].direction);
    expect(posts).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "保存创作方向" }));
    await waitFor(() =>
      expect(posts).toEqual([
        {
          expected_profile_version: 3,
          direction: options[1].direction,
          comparison: {
            options: [
              options[0],
              {
                ...options[1],
                expression_points: [
                  {
                    phrase: "此处保留灯市入口",
                    kind: "cited",
                    citation: {
                      kind: "library",
                      source_kind: "knowledge",
                      scope: "institution",
                      doc_id: "fixed-knowledge",
                      revision_id: "fixed-knowledge-version",
                      chunk_id: "fixed-chunk",
                      content_hash: "1".repeat(64),
                    },
                  },
                ],
              },
            ],
            selected_index: 1,
            source_message_id: "response",
            rejections: [{ index: 0, forbidden_phrases: ["必去打卡"] }],
          },
        },
      ]),
    );
    first.unmount();
    renderPanel();
    await openDirectionTool();
    fireEvent.click(await screen.findByRole("button", { name: "比较故事方向" }));
    expect(await screen.findByRole("group", { name: "方向 2（已选）" })).toBeInTheDocument();
    expect(screen.getByRole("group", { name: "方向 1（明确否决）" })).toBeInTheDocument();
    expect(screen.getByLabelText("方向 1 · 禁用词句")).toHaveValue("必去打卡");
    fireEvent.click(screen.getByRole("button", { name: "查看原讨论与依据" }));
    expect(await screen.findByText("知识版本 · fixed-knowledge-version")).toBeInTheDocument();
    expect(
      within(screen.getByRole("region", { name: "方向来源" })).getByRole("button", {
        name: "《合成访谈》第 3 段",
      }),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("方向 1 · 叙事理由")).toHaveValue(options[0].reason);
    fireEvent.change(screen.getByLabelText("方向 1 · 叙事理由"), { target: { value: "" } });
    expect(screen.getByRole("button", { name: "选方向 2 为草稿" })).toBeDisabled();
    expect(posts).toHaveLength(1);
  });
  it("loads and saves the direction with the profile version", async () => {
    const posts: Array<{ url: string; body: unknown }> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
        if (init?.method === "POST") {
          posts.push({ url, body: JSON.parse(String(init.body)) });
          return json({ profile_version: 3, direction: "明代江南，克制含蓄。" });
        }
        return json({ profile_version: 2, direction: "旧方向" });
      }),
    );
    renderPanel();
    await openDirectionTool();
    const textarea = await screen.findByLabelText("创作方向");
    await waitFor(() => expect(textarea).toHaveValue("旧方向"));
    fireEvent.change(textarea, { target: { value: "明代江南，克制含蓄。" } });
    fireEvent.click(screen.getByRole("button", { name: "保存创作方向" }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]?.body).toEqual({
      expected_profile_version: 2,
      direction: "明代江南，克制含蓄。",
    });
    expect(await screen.findByRole("status")).toHaveTextContent("创作方向已保存。");
  });

  it("opens only on send, preserves newer typing, and restores replies in a fresh tab by reading", async () => {
    const THREAD = "66666666-6666-4666-8666-666666666666";
    const ref = { id: THREAD, scope_type: "project", scope_entity_id: PROJECT };
    const assistant = "以石桥与灯火为对景。";
    const posts: string[] = [];
    let opened = false,
      completed = false;
    let finish!: () => void;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), "http://local.test");
        if (url.pathname.endsWith("/auth/csrf")) return json({ csrf_token: "test" });
        if (init?.method === "POST") posts.push(url.pathname);
        if (url.pathname.endsWith("/director/threads")) {
          if (init?.method === "POST") opened = true;
          else expect(url.searchParams.get("scope_entity_id")).toBe(PROJECT);
          return json(opened ? ref : null);
        }
        if (url.pathname.endsWith("/messages")) {
          expect(JSON.parse(String(init?.body))).toMatchObject({
            content: "请解释画面",
            intent: "conversation",
          });
          await new Promise<void>((r) => {
            finish = r;
          });
          completed = true;
          return json(
            {
              thread_id: THREAD,
              turn_id: "turn",
              request_key: JSON.parse(String(init?.body)).request_key,
              status: "queued",
            },
            202,
          );
        }
        if (url.pathname.endsWith("/requests"))
          return json({
            acceptance: {
              thread_id: THREAD,
              turn_id: "turn",
              request_key: url.searchParams.get("request_key"),
            },
            turn: { turn_id: "turn", status: "completed", transport_status: "succeeded" },
          });
        if (url.pathname.endsWith(THREAD))
          return json({
            ...ref,
            messages: completed
              ? [{ id: "answer", turn_id: "turn", role: "assistant", content: assistant }]
              : [],
          });
        return json({ profile_version: 1, direction: "" });
      }),
    );
    const first = renderPanel();
    const input = screen.getByRole("textbox", { name: "给导演的想法" });
    fireEvent.change(input, { target: { value: "请解释画面" } });
    fireEvent.keyDown(input, { key: "Enter", isComposing: true });
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(posts).toHaveLength(0);
    fireEvent.keyDown(input, { key: "Enter" });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(posts).toHaveLength(2));
    fireEvent.change(input, { target: { value: "下一条意见" } });
    finish();
    expect(await screen.findByText(assistant)).toBeTruthy();
    expect(input).toHaveValue("下一条意见");
    fireEvent.click(screen.getByRole("button", { name: "回复操作" }));
    fireEvent.click(screen.getByRole("button", { name: "采用为方向草稿" }));
    await waitFor(() => expect(screen.getByLabelText("创作方向")).toHaveValue(assistant));
    first.unmount();
    sessionStorage.clear();
    renderPanel();
    expect(await screen.findByText(assistant)).toBeTruthy();
    expect(posts).toHaveLength(2);
  });

  it("points model configuration refusals to the project and keeps the composer usable", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/csrf")) return json({ csrf_token: "test" });
        if (url.endsWith("/messages"))
          return json(
            {
              title: "model unavailable",
              details: { code: "MODEL_PROFILE_NO_AVAILABLE_MODEL", request_accepted: false },
            },
            422,
          );
        if (url.endsWith("/director/threads"))
          return json({ id: "thread", scope_type: "project", scope_entity_id: PROJECT });
        if (url.includes("/threads?")) return json(null);
        return json({ messages: [] });
      }),
    );
    renderPanel();
    const input = screen.getByRole("textbox", { name: "给导演的想法" });
    fireEvent.change(input, { target: { value: "给灯会一个开场" } });
    const send = screen.getByRole("button", { name: "发送给导演" });
    fireEvent.click(send);
    expect(await screen.findByRole("link", { name: "配置项目模型" })).toHaveAttribute(
      "href",
      expect.stringContaining(PROJECT),
    );
    expect(send).toBeEnabled();
    expect(input).toHaveValue("给灯会一个开场");
  });

  it("observes an ambiguous submission without replay and reuses its key on explicit retry", async () => {
    const keys: string[] = [];
    const thread = {
      id: "original",
      scope_type: "project",
      scope_entity_id: PROJECT,
      messages: [],
    };
    let completed = false;
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith("/auth/csrf")) return json({ csrf_token: "test" });
        if (url.endsWith("/messages")) {
          keys.push(JSON.parse(String(init?.body)).request_key);
          if (keys.length === 1) throw new TypeError("连接中断");
          completed = true;
          return json({ thread_id: thread.id, request_key: keys[0], status: "queued" }, 202);
        }
        if (url.includes("/requests?"))
          return completed
            ? json({ turn: { status: "completed", transport_status: "succeeded" } })
            : json({ code: "AGENT_REQUEST_NOT_FOUND" }, 404);
        return json(thread);
      }),
    );
    renderPanel();
    fireEvent.change(screen.getByRole("textbox", { name: "给导演的想法" }), {
      target: { value: "草稿" },
    });
    const send = screen.getByRole("button", { name: "发送给导演" });
    fireEvent.click(send);
    const retry = await screen.findByRole("button", { name: "继续发送原消息" });
    expect(keys).toHaveLength(1);
    expect(send).toBeDisabled();
    fireEvent.click(retry);
    await waitFor(() => expect(keys).toEqual([keys[0], keys[0]]));
  });

  it("restores the user's draft when settings navigation reloads before account discovery", async () => {
    setSelectedWorkspaceId("workspace-1");
    const key = `df.project.director.${PROJECT}.user-1.workspace-1.draft`;
    sessionStorage.setItem(key, "走过石桥");
    let authorize!: () => void;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) {
          await new Promise<void>((r) => {
            authorize = r;
          });
          return json({ id: "user-1" });
        }
        if (url.includes("/threads?")) return json(null);
        return json({ messages: [] });
      }),
    );
    renderPanel();
    const composer = screen.getByRole("textbox", { name: "给导演的想法" });
    expect(composer).toHaveValue("");
    expect(sessionStorage.getItem(key)).toBe("走过石桥");
    authorize();
    await waitFor(() => expect(composer).toHaveValue("走过石桥"));
    fireEvent.change(composer, { target: { value: "走过石桥，看见灯会" } });
    await waitFor(() => expect(sessionStorage.getItem(key)).toBe("走过石桥，看见灯会"));
    setSelectedWorkspaceId(null);
  });

  it("keeps the save button disabled for a blank direction", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => json({ profile_version: 1, direction: "" })),
    );
    renderPanel();
    await openDirectionTool();
    const button = await screen.findByRole("button", { name: "保存创作方向" });
    expect(button).toBeDisabled();
  });

  it("places the director's suggested next step in the composer without submitting it", async () => {
    const thread = { id: "thread", scope_type: "project", scope_entity_id: PROJECT };
    const next = "继续核对第二场的镜头";
    const writes: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), "http://local.test");
        if (init?.method === "POST") writes.push(url.pathname);
        if (url.pathname.endsWith("/auth/me")) return json({ id: "owner" });
        if (url.pathname.endsWith("/threads")) return json(thread);
        if (url.pathname.endsWith("/director/turns/turn"))
          return json({
            id: "turn",
            thread_id: thread.id,
            request_key: "key",
            turn_kind: "agent",
            status: "completed",
          });
        if (url.pathname.endsWith("/requests"))
          return json({
            acceptance: { thread_id: thread.id, turn_id: "turn", request_key: "key" },
            turn: {
              turn_id: "turn",
              status: "completed",
              stop_reason: "tool_call_limit",
              next_step: next,
            },
          });
        return json({
          ...thread,
          messages: [{ id: "m", turn_id: "turn", role: "assistant", content: "已核对第一场。" }],
        });
      }),
    );
    renderPanel();
    const composer = screen.getByRole("textbox", { name: "给导演的想法" });
    fireEvent.change(composer, { target: { value: "保留原来的结尾" } });
    fireEvent.click(await screen.findByRole("button", { name: next }));
    expect(composer).toHaveValue("保留原来的结尾\n" + next);
    expect(writes).toEqual([]);
  });

  it("renders a partial answer before completion and restores the transcript after a reconnect", async () => {
    const connections: MockStream[] = [];
    class MockStream extends EventTarget {
      close = vi.fn();
      constructor(
        readonly url: string,
        readonly options: EventSourceInit,
      ) {
        super();
        connections.push(this);
      }
      emit(kind: string, sequence: number, data: Record<string, unknown>) {
        this.dispatchEvent(
          new MessageEvent("director.turn.v1", {
            data: JSON.stringify({
              kind,
              sequence,
              workspace_id: "studio",
              project_id: PROJECT,
              actor_id: "owner",
              turn_id: "turn",
              ...data,
            }),
          }),
        );
      }
    }
    vi.stubGlobal("EventSource", MockStream);
    const thread = { id: "thread", scope_type: "project", scope_entity_id: PROJECT };
    let done = false;
    let reconnect = false;
    let snapshots = 0;
    const writes: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), "http://local.test");
        if (init?.method === "POST") writes.push(url.pathname);
        if (url.pathname.endsWith("/auth/me")) return json({ id: "owner" });
        if (url.pathname.endsWith("/threads")) return json(thread);
        const status = done ? "completed" : "thinking";
        const turn = {
          id: "turn",
          turn_kind: "agent",
          status,
          thread_id: "thread",
          request_key: "key",
          revision: 3,
        };
        if (url.pathname.endsWith("/director/turns/turn/live")) {
          snapshots++;
          return json({
            turn_id: "turn",
            status,
            proposal_ids: [],
            sequence: reconnect ? 7 : 0,
            text: done ? "水乡的桥。" : reconnect ? "水乡的" : null,
          });
        }
        if (url.pathname.endsWith("/director/turns/turn")) return json(turn);
        if (url.pathname.endsWith("/requests"))
          return json({
            acceptance: { request_key: "key", thread_id: "thread", turn_id: "turn" },
            turn: {
              ...turn,
              turn_id: "turn",
              version: 3,
              model_calls: 1,
              tool_calls: 2,
              model_usage: { prompt_tokens: 40320, completion_tokens: null, currency: "USD" },
              execution_started_at: new Date(Date.now() - 4000).toISOString(),
              context_usage: {
                window_omitted_groups: 0,
                excluded_incomplete_turns: 0,
                retained_history_groups: 3,
                window_tokens: 64000,
                utilization: 0.63,
                tokens_per_byte: 0.25,
                calibration_samples: 12,
              },
            },
          });
        return json({
          ...thread,
          messages: [
            { id: "question", role: "user", turn_id: "turn", content: "讲讲水乡" },
            ...(done
              ? [{ id: "answer", role: "assistant", turn_id: "turn", content: "水乡的桥。" }]
              : []),
          ],
        });
      }),
    );
    setSelectedWorkspaceId("studio");
    try {
      const panel = renderPanel(true);
      await waitFor(() =>
        expect(connections[0]?.url).toBe("/api/v1/events/stream?workspace_id=studio"),
      );
      const stream = connections[0];
      expect(stream.options.withCredentials).toBe(true);
      act(() => stream.dispatchEvent(new Event("open")));
      await waitFor(() => expect(snapshots).toBe(1));
      act(() => {
        stream.emit("thinking_step", 1, { message: "正在阅读史料" });
        stream.emit("tool_call", 2, { step: 1, tool_name: "history_search" });
        stream.emit("tool_result", 3, {
          step: 1,
          tool_name: "history_search",
          status: "completed",
        });
        stream.emit("tool_call", 4, { step: 2, tool_name: "shots_list", status: "running" });
        stream.emit("token_delta", 5, { text: "水" });
        stream.emit("token_delta", 5, { text: "水" });
        stream.emit("token_delta", 6, { turn_id: "another-turn", text: "其他项目的内容" });
      });
      expect(screen.getByText("水")).toBeVisible();
      // The latest operation names what the Director is doing right now.
      expect(screen.getByText("正在查看镜头")).toBeVisible();
      expect(screen.queryByText("其他项目的内容")).not.toBeInTheDocument();
      // The running turn shows what the Director has done so far and how full its window is.
      const trace = screen.getByTestId("director-work-trace");
      expect(trace).toHaveTextContent("已思考 1 次，已操作 2 次");
      expect(trace).toHaveTextContent(/已用时 [4-6] 秒/);
      const operations = within(trace).getByRole("list", { name: "最近的操作" });
      expect(operations).toHaveTextContent(/检索之前的对话查看镜头 · 进行中/);
      expect(within(operations).getByText("查看镜头 · 进行中")).toHaveAttribute(
        "data-status",
        "running",
      );
      expect(screen.getByTestId("director-live-context-use")).toHaveTextContent(
        "上下文窗口已用 63%",
      );
      fireEvent.click(screen.getByRole("button", { name: "本轮上下文与用量" }));
      expect(screen.getByText(/服务商实报用量 · 输入 40320 token，输出 未知 token/)).toBeVisible();
      expect(screen.getByText(/最近 12 次文本调用校准输入估算/)).toBeVisible();
      expect(screen.queryByText(/服务商报告费用/)).toBeNull();
      reconnect = true;
      act(() => {
        stream.dispatchEvent(new Event("error"));
        stream.dispatchEvent(new Event("open"));
        stream.emit("token_delta", 7, { text: "旧内容" });
        stream.emit("token_delta", 8, { text: "桥" });
      });
      expect(await screen.findByText("水乡的桥")).toBeVisible();
      // A reconnect fills the answer from the public snapshot and keeps the watched operations.
      const restored = screen.getByTestId("director-work-trace");
      expect(restored).toHaveTextContent("已操作 2 次");
      expect(within(restored).getByRole("list", { name: "最近的操作" })).toHaveTextContent(
        /检索之前的对话查看镜头/,
      );
      done = true;
      act(() => stream.emit("state_changed", 0, {}));
      await waitFor(() => expect(screen.getAllByText("水乡的桥。")).toHaveLength(1));
      await waitFor(() => expect(screen.queryByLabelText("导演正在回复")).not.toBeInTheDocument());
      expect(stream.close).not.toHaveBeenCalled();
      expect(connections).toHaveLength(1);
      expect(writes).toEqual([]);
      panel.unmount();
    } finally {
      setSelectedWorkspaceId(null);
    }
  });

  it.each([
    ["failed", "unknown_submission"],
    ["cancelled", "submission_started"],
  ])(
    "reads %s receipts and starts a separate turn only after confirmation",
    async (status, transport) => {
      const writes: string[] = [];
      let statusReads = 0;
      let newKey = "";
      let recovered = false;
      const thread = { id: "thread", scope_type: "project", scope_entity_id: PROJECT };
      const turn = {
        id: "turn",
        thread_id: thread.id,
        request_key: "old-request",
        revision: 3,
        status,
        transport_status: transport,
        output_snapshot: {},
      };
      vi.stubGlobal(
        "fetch",
        vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
          const url = new URL(String(input), "http://local.test");
          if (url.pathname.endsWith("/auth/me")) return json({ id: "owner" });
          if (url.pathname.endsWith("/auth/csrf")) return json({ csrf_token: "csrf" });
          if (init?.method === "POST") {
            writes.push(url.pathname);
            expect(url.pathname).toMatch(/agent\/turns\/turn\/retry$/);
            const body = JSON.parse(String(init.body));
            expect(body.expected_revision).toBe(3);
            expect(body.confirm_unknown_submission).toBe(true);
            expect(body.request_key).not.toBe(turn.request_key);
            newKey = body.request_key;
            expect(sessionStorage.getItem(`df.project.director.${PROJECT}.pending-request`)).toBe(
              newKey,
            );
            if (status === "cancelled")
              return Promise.reject(new TypeError("connection lost after receipt"));
            return json({
              thread_id: thread.id,
              turn_id: "new-turn",
              request_key: body.request_key,
            });
          }
          if (url.pathname.endsWith("/threads")) return json(thread);
          if (url.pathname.endsWith("/director/turns/turn")) return json(turn);
          if (url.pathname.endsWith("/requests")) {
            statusReads++;
            if (newKey && url.searchParams.get("request_key") === newKey) {
              recovered = true;
              return json({
                acceptance: { thread_id: thread.id, request_key: newKey, turn_id: "new-turn" },
                turn: {
                  turn_id: "new-turn",
                  thread_id: thread.id,
                  status: "completed",
                  transport_status: "succeeded",
                },
              });
            }
            return json({
              acceptance: { thread_id: thread.id, request_key: turn.request_key },
              turn: {
                ...turn,
                turn_id: turn.id,
                retry_candidate: true,
                submission_check: "unverifiable",
              },
            });
          }
          return json({
            ...thread,
            messages: [{ id: "m", role: "user", turn_id: "turn", content: "核对拍摄进度" }],
          });
        }),
      );
      renderPanel();
      const refresh = await screen.findByRole("button", { name: "查看状态" });
      const before = statusReads;
      fireEvent.click(refresh);
      await waitFor(() => expect(statusReads).toBeGreaterThan(before));
      expect(writes).toEqual([]);
      fireEvent.change(screen.getByRole("textbox", { name: "给导演的想法" }), {
        target: { value: "核对拍摄进度" },
      });
      fireEvent.click(screen.getByRole("button", { name: "发送给导演" }));
      fireEvent.click(screen.getByRole("button", { name: "取消" }));
      expect(writes).toEqual([]);
      fireEvent.click(screen.getByRole("button", { name: "重新发起" }));
      fireEvent.click(screen.getByRole("button", { name: "确认重新发起" }));
      await waitFor(() => expect(recovered).toBe(true));
      await waitFor(() =>
        expect(writes).toEqual([`/api/v1/projects/${PROJECT}/director/agent/turns/turn/retry`]),
      );
    },
  );

  it("answers the Director's latest question with one tap and keeps the unsent draft", async () => {
    const THREAD = "77777777-7777-4777-8777-777777777777";
    const ref = { id: THREAD, scope_type: "project", scope_entity_id: PROJECT };
    const question = { options: ["留下悬念", "明确收束", "保持原样，只加快节奏"] };
    const asked = [
      { id: "q-user", turn_id: "ask-turn", role: "user", content: "帮我改第 3 集的结尾" },
      {
        id: "88888888-8888-4888-8888-888888888888",
        turn_id: "ask-turn",
        role: "assistant",
        content: "第 3 集结尾想要哪种处理？",
        question,
      },
    ];
    const sent: Array<Record<string, unknown>> = [];
    let answered = false;
    let finish!: () => void;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), "http://local.test");
        if (url.pathname.endsWith("/auth/me")) return json({ id: "owner" });
        if (url.pathname.endsWith("/auth/csrf")) return json({ csrf_token: "test" });
        if (url.pathname.endsWith("/director/threads")) return json(ref);
        if (url.pathname.endsWith("/messages")) {
          const body = JSON.parse(String(init?.body));
          sent.push(body);
          await new Promise<void>((resolve) => {
            finish = resolve;
          });
          answered = true;
          return json(
            { thread_id: THREAD, turn_id: "answer-turn", request_key: body.request_key },
            202,
          );
        }
        if (url.pathname.endsWith("/director/turns/ask-turn"))
          return json({
            id: "ask-turn",
            project_id: PROJECT,
            thread_id: THREAD,
            status: "completed",
            input_versions: {},
            request_key: "ask-key",
          });
        if (url.pathname.endsWith("/requests"))
          return json({
            acceptance: {
              request_key: url.searchParams.get("request_key"),
              thread_id: THREAD,
              turn_id: answered ? "answer-turn" : "ask-turn",
            },
            turn: {
              turn_id: answered ? "answer-turn" : "ask-turn",
              status: "completed",
              transport_status: "succeeded",
            },
          });
        if (url.pathname.endsWith(THREAD))
          return json({
            ...ref,
            messages: answered
              ? [
                  ...asked,
                  { id: "a-user", turn_id: "answer-turn", role: "user", content: "明确收束" },
                  { id: "a-answer", turn_id: "answer-turn", role: "assistant", content: "好的。" },
                ]
              : asked,
          });
        return json({ profile_version: 1, direction: "" });
      }),
    );
    renderPanel();
    const choices = await screen.findByRole("group", { name: "选择一个回答" });
    expect(
      within(choices)
        .getAllByRole("button")
        .map((button) => button.textContent),
    ).toEqual(question.options);
    const composer = screen.getByRole("textbox", { name: "给导演的想法" });
    fireEvent.change(composer, { target: { value: "另外把片头也缩短" } });
    fireEvent.click(within(choices).getByRole("button", { name: "明确收束" }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toMatchObject({
      content: "明确收束",
      intent: "conversation",
      question_message_id: asked[1].id,
      // The request carries the user's clock, so the Director reads dates in their day.
      utc_offset_minutes: 0 - new Date().getTimezoneOffset(),
    });
    // The answer is in flight: no second choice can be sent until it settles.
    expect(within(choices).getByRole("button", { name: "留下悬念" })).toBeDisabled();
    fireEvent.click(within(choices).getByRole("button", { name: "留下悬念" }));
    expect(sent).toHaveLength(1);
    finish();
    await screen.findByText("好的。");
    // An answered question keeps its text only; the draft was not sent or cleared.
    expect(screen.queryByRole("group", { name: "选择一个回答" })).not.toBeInTheDocument();
    expect(screen.getByText("第 3 集结尾想要哪种处理？")).toBeVisible();
    expect(composer).toHaveValue("另外把片头也缩短");
  });
});

it("points back to the running turn when progress stalls and clears the hint on a new delta", () => {
  vi.useFakeTimers();
  const view = (answerLength: number) => (
    <DirectorWorkTrace
      rows={[{ step: 1, label: "查看镜头", status: "done" }]}
      toolSteps={1}
      modelSteps={1}
      running
      startedAt={0}
      answerLength={answerLength}
    />
  );
  const panel = render(view(0));
  try {
    act(() => {
      vi.advanceTimersByTime(60_000);
    });
    expect(screen.getByText(/一分钟内没有新进度/)).toHaveTextContent(
      "重新打开项目后可继续查看本轮",
    );
    expect(screen.getByText("查看镜头")).toBeVisible();
    panel.rerender(view(1));
    expect(screen.queryByText(/一分钟内没有新进度/)).toBeNull();
  } finally {
    panel.unmount();
    vi.useRealTimers();
  }
});
