import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { setSelectedWorkspaceId } from "../../src/lib/navigationPreferences";
import { UiProvider } from "../../src/components/ui";
import { CreativeDirectionPanel } from "../../src/features/script/CreativeDirectionPanel";

const PROJECT = "project-A";
const GOAL = "target-A";
const WORKSPACE = "workspace-A";
const THREAD = "project-thread";
const DRAFT = "第二集灯廊的旁白不要改，先核对字幕。";

function json(body: unknown, status = 200) {
  return Promise.resolve(
    new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } }),
  );
}

function mount(projectId = PROJECT, workspaceId = WORKSPACE) {
  setSelectedWorkspaceId(workspaceId);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <UiProvider>
      <QueryClientProvider client={client}>
        <CreativeDirectionPanel projectId={projectId} projectWorkspaceId={workspaceId} />
      </QueryClientProvider>
    </UiProvider>,
  );
}

function editor() {
  return screen.getByRole("textbox", { name: "给导演的想法" });
}

function send() {
  return screen.getByRole("button", { name: "发送给导演" });
}

function fixture() {
  const facts = {
    user: "owner-A",
    status: "paused",
    returnedProject: PROJECT,
    returnedThread: THREAD,
    returningError: false,
    otherTurn: false,
  };
  const writes: Array<{ path: string; body: Record<string, unknown> }> = [];
  const goalReads: string[] = [];
  const threadsRead: string[] = [];
  const paths = "/api/v1/projects/" + PROJECT + "/director";
  const state = () => ({
    id: GOAL,
    project_id: facts.returnedProject,
    source_thread_id: facts.returnedThread,
    goal: "两集灯会短片",
    status: facts.status,
    desired_state: "pause",
    current_plan_id: "plan-A",
    revision: 4,
    available_actions: ["replan"],
    progress: {},
  });
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://local.test");
      const { pathname: path } = url;
      const nowProject = path.split("/")[4];
      const thread = { id: THREAD, scope_type: "project", scope_entity_id: nowProject };
      if (init?.method === "POST") {
        writes.push({ path, body: JSON.parse(String(init.body)) });
        return json(
          {
            thread_id: THREAD,
            turn_id: "new-turn",
            request_key: writes.at(-1)?.body.request_key,
            status: "queued",
          },
          202,
        );
      }
      if (path.endsWith("/auth/me")) return json({ id: facts.user });
      if (path.endsWith("/auth/csrf")) return json({ csrf_token: "test" });
      if (path.endsWith("/threads")) return json(thread);
      if (path.endsWith("/threads/" + THREAD)) {
        threadsRead.push(path);
        return json({
          ...thread,
          offset: 0,
          total: facts.otherTurn ? 1 : 0,
          messages: facts.otherTurn
            ? [{ id: "other-message", turn_id: "turn-B", role: "user", content: "另一项制作" }]
            : [],
        });
      }
      if (path === paths + "/master-runs") return json({ items: [state()], total: 1 });
      if (path === paths + "/master-runs/" + GOAL) {
        goalReads.push(path);
        return facts.returningError ? json({ detail: "not found" }, 404) : json(state());
      }
      if (path.endsWith("/plans")) return json([]);
      if (path.endsWith("/turns/turn-B"))
        return json({
          id: "turn-B",
          thread_id: THREAD,
          status: "thinking",
          request_key: "turn-B-key",
        });
      if (path.endsWith("/requests") && url.searchParams.get("request_key") === "turn-B-key")
        return json({
          acceptance: { thread_id: THREAD, turn_id: "turn-B", request_key: "turn-B-key" },
          turn: {
            thread_id: THREAD,
            turn_id: "turn-B",
            status: "thinking",
            master_run_id: "target-B",
          },
        });
      if (path.endsWith("/requests"))
        return json({ turn: { status: "completed", transport_status: "succeeded" } });
      return json(null);
    }),
  );
  return { facts, writes, goalReads, threadsRead };
}

async function selectGoalAndDraft() {
  const view = mount();
  fireEvent.click(screen.getByRole("button", { name: "持续目标" }));
  const goals = screen.getByRole("region", { name: "项目持续目标" });
  fireEvent.click(await within(goals).findByRole("button", { name: "继续讨论这个目标" }));
  expect(await screen.findByText("继续讨论 · 两集灯会短片")).toBeVisible();
  fireEvent.change(editor(), { target: { value: DRAFT } });
  expect(editor()).toHaveValue(DRAFT);
  return view;
}

afterEach(() => {
  vi.unstubAllGlobals();
  sessionStorage.clear();
  setSelectedWorkspaceId(null);
});

it("restores the exact goal discussion and draft on remount, never submitting until the owner sends", async () => {
  const { writes, goalReads } = fixture();
  const first = await selectGoalAndDraft();
  const before = goalReads.length;
  first.unmount();
  mount();
  expect(await screen.findByText("继续讨论 · 两集灯会短片")).toBeVisible();
  await waitFor(() => expect(send()).toBeEnabled());
  expect(goalReads.length).toBeGreaterThan(before);
  expect(editor()).toHaveValue(DRAFT);
  expect(writes).toEqual([]);
  fireEvent.click(send());
  await waitFor(() => expect(writes).toHaveLength(1));
  expect(writes[0]).toMatchObject({
    body: {
      content: DRAFT,
      intent: "continue_goal",
      purpose: "discussion",
      resume_policy: "manual",
      master_run_id: GOAL,
    },
  });
});

it.each(["cancelled", "failed", "succeeded", "missing", "foreign-project", "foreign-thread"])(
  "keeps a %s goal's draft unsent until deliberately exiting goal discussion",
  async (kind) => {
    const { facts, writes } = fixture();
    const first = await selectGoalAndDraft();
    first.unmount();
    if (kind === "missing") facts.returningError = true;
    else if (kind === "foreign-project") facts.returnedProject = "project-B";
    else if (kind === "foreign-thread") facts.returnedThread = "thread-B";
    else facts.status = kind;

    const view = mount();
    const status =
      kind === "missing"
        ? "暂时无法读取原目标，草稿已保留。"
        : kind.startsWith("foreign")
          ? "无法核对原目标所在的项目对话，草稿已保留。"
          : "这项制作目标已结束。草稿已保留，退出目标讨论后可以继续。";
    expect(await screen.findByText(status)).toBeVisible();
    expect(send()).toBeDisabled();
    expect(editor()).toHaveValue(DRAFT);
    expect(screen.queryByRole("button", { name: "制定完整制作方案" })).not.toBeInTheDocument();
    fireEvent.keyDown(editor(), { key: "Enter" });
    expect(writes).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "退出目标讨论" }));
    expect(editor()).toHaveValue(DRAFT);
    expect(editor()).toHaveFocus();
    expect(writes).toEqual([]);
    view.unmount();
    mount();
    await waitFor(() => expect(send()).toBeEnabled());
    expect(editor()).toHaveValue(DRAFT);
    expect(screen.queryByRole("button", { name: "退出目标讨论" })).not.toBeInTheDocument();
    fireEvent.click(send());
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0].body).toMatchObject({ intent: "conversation", content: DRAFT });
    expect(writes[0].body).not.toHaveProperty("master_run_id");
  },
);

it("does not restore the goal or draft for another account, project or workspace", async () => {
  const { facts, writes, goalReads, threadsRead } = fixture();
  const first = await selectGoalAndDraft();
  first.unmount();
  const before = goalReads.length;
  for (const [project, workspace, actor] of [
    [PROJECT, WORKSPACE, "owner-B"],
    ["project-B", WORKSPACE, "owner-A"],
    [PROJECT, "workspace-B", "owner-A"],
  ]) {
    facts.user = actor;
    const beforeThread = threadsRead.length;
    const view = mount(project, workspace);
    await waitFor(() => expect(threadsRead.length).toBeGreaterThan(beforeThread));
    await waitFor(() => expect(editor()).toBeEnabled());
    expect(editor()).toHaveValue("");
    expect(screen.queryByRole("button", { name: "退出目标讨论" })).not.toBeInTheDocument();
    expect(goalReads).toHaveLength(before);
    view.unmount();
  }
  facts.user = "owner-A";
  mount();
  expect(await screen.findByText("继续讨论 · 两集灯会短片")).toBeVisible();
  expect(editor()).toHaveValue(DRAFT);
  expect(writes).toEqual([]);
});

it("keeps the restored draft out of an active turn that belongs to a different goal", async () => {
  const { facts, writes } = fixture();
  const first = await selectGoalAndDraft();
  first.unmount();
  facts.otherTurn = true;
  mount();
  expect(
    await screen.findByText("导演正在处理另一轮消息，结束后可继续发送这份目标草稿。"),
  ).toBeVisible();
  expect(editor()).toHaveValue(DRAFT);
  expect(send()).toBeDisabled();
  expect(screen.queryByRole("button", { name: "在本轮插话" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "按这条要求调整制作方案" })).not.toBeInTheDocument();
  fireEvent.keyDown(editor(), { key: "Enter" });
  expect(writes).toEqual([]);
});
