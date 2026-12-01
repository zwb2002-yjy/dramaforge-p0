import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { setSelectedWorkspaceId } from "../../src/lib/navigationPreferences";
import { UiProvider } from "../../src/components/ui";
import { CreativeDirectionPanel } from "../../src/features/script/CreativeDirectionPanel";

const PROJECT = "11111111-1111-4111-8111-111111111111";

function json(body: unknown, status = 200) {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    }),
  );
}

function renderPanel() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <UiProvider>
      <QueryClientProvider client={client}>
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
      await screen.findByText(unknownSubmission ? /模型提交结果未知/ : /请聚焦一个场景或镜头/);
      expect(composer).toHaveValue("保留古桥的完整历史依据");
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

  it("queues an explicit supplement behind the accepted round with a new request key", async () => {
    const messages: Array<Record<string, unknown>> = [];
    const thread = { id: "thread", scope_type: "project", scope_entity_id: PROJECT };
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) return json({ id: "owner" });
        if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf" });
        if (url.includes("/threads?")) return json(thread);
        if (url.endsWith("/threads/thread/messages")) {
          const body = JSON.parse(String(init?.body));
          messages.push(body);
          return json(
            {
              thread_id: "thread",
              turn_id: `turn-${messages.length}`,
              request_key: body.request_key,
              accepted_revision: 1,
              status: "queued",
            },
            202,
          );
        }
        if (url.includes("/requests?")) {
          const body = messages.at(-1)!;
          return json({
            acceptance: {
              thread_id: "thread",
              turn_id: `turn-${messages.length}`,
              request_key: body.request_key,
            },
            turn: {
              turn_id: `turn-${messages.length}`,
              thread_id: "thread",
              status: "queued",
              version: 1,
              queued_reason: messages.length > 1 ? "waiting_predecessor" : null,
            },
          });
        }
        return json({ ...thread, messages: [] });
      }),
    );
    renderPanel();
    const composer = screen.getByRole("textbox", { name: "给导演的想法" });
    fireEvent.change(composer, { target: { value: "先制定灯会故事" } });
    fireEvent.click(screen.getByRole("button", { name: "发送给导演" }));
    const supplement = await screen.findByRole("button", { name: "补充要求，当前轮结束后处理" });
    fireEvent.change(composer, { target: { value: "补充一下，只用一个人物" } });
    fireEvent.click(supplement);
    await waitFor(() => expect(messages).toHaveLength(2));
    expect(messages[0]).toMatchObject({ content: "先制定灯会故事", intent: "conversation" });
    expect(messages[1]).toMatchObject({
      content: "补充一下，只用一个人物",
      intent: "supplement",
      predecessor_turn_id: "turn-1",
    });
    expect(messages[1].request_key).not.toBe(messages[0].request_key);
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
    fireEvent.click(screen.getByRole("button", { name: "选方向 2 为草稿" }));
    expect(screen.getByLabelText("创作方向")).toHaveValue(options[1].direction);
    expect(posts).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "保存创作方向" }));
    await waitFor(() =>
      expect(posts).toEqual([
        {
          expected_profile_version: 3,
          direction: options[1].direction,
          comparison: { options, selected_index: 1, source_message_id: "response" },
        },
      ]),
    );
    first.unmount();
    renderPanel();
    await openDirectionTool();
    fireEvent.click(await screen.findByRole("button", { name: "比较故事方向" }));
    expect(await screen.findByRole("group", { name: "方向 2（已选）" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "查看原讨论与依据" }));
    expect(await screen.findByText("知识版本 · fixed-knowledge-version")).toBeInTheDocument();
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
          return json({ thread_id: THREAD, status: "queued" }, 202);
        }
        if (url.pathname.endsWith("/requests"))
          return json({ turn: { status: "completed", transport_status: "succeeded" } });
        if (url.pathname.endsWith(THREAD))
          return json({
            ...ref,
            messages: completed ? [{ id: "answer", role: "assistant", content: assistant }] : [],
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
    const retry = await screen.findByRole("button", { name: "按原请求键重发原要求与附件" });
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
});
