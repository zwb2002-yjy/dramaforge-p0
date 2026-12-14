import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { UiProvider } from "../../src/components/ui";
import {
  StudioSelection,
  StudioSubjectContext,
  type StudioSubject,
  type StudioMedia,
  type StudioAttachment,
} from "../../src/components/workstation/StudioSelection";
import { CreativeDirectionPanel } from "../../src/features/script/CreativeDirectionPanel";
import { setSelectedWorkspaceId } from "../../src/lib/navigationPreferences";

const projectId = "11111111-1111-4111-8111-111111111111";
const threadId = "77777777-7777-4777-8777-777777777777";
const questionId = "88888888-8888-4888-8888-888888888888";
const draftKey = `df.project.director.${projectId}.owner.studio.draft`;
const delivery = {
  goal: "旧版灯会",
  source_thread_id: threadId,
  base: { master_run_id: "original", plan_id: "plan", plan_hash: "a".repeat(64), plan_revision: 4 },
};
const path = `/api/v1/projects/${projectId}/director/threads/${threadId}/messages`;
const editor = () => screen.getByRole("textbox", { name: "给导演的想法" });
const button = (name: string) => screen.getByRole("button", { name });
const change = (value: string) => fireEvent.change(editor(), { target: { value } });
const choose = () => screen.findByRole("button", { name: "明确收束" });
function shot(id = "5", scene = "2", version = 4): StudioSubject {
  return {
    label: `第${id}镜`,
    context: {
      episode_id: "one",
      selected_refs: [
        { kind: "scene", id: scene },
        { kind: "shot", id },
      ],
    },
    expectedVersions: { [`shot:${id}`]: version, [`scene:${scene}`]: 3 },
  };
}

beforeEach(() => setSelectedWorkspaceId("studio"));
afterEach(() => {
  setSelectedWorkspaceId(null);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  sessionStorage.clear();
});

function setup(attachment: StudioAttachment | null = null) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const ref = { id: threadId, scope_type: "project", scope_entity_id: projectId };
  const writes: string[] = [];
  const sent: Record<string, unknown>[] = [];
  const accepted: Record<string, unknown>[] = [];
  const lookups: string[] = [];
  const showAttachment = vi.fn();
  const state = {
    disconnected: false,
    disconnectBeforeAcceptance: false,
    lookupError: false,
    stale: false,
    hasQuestion: true,
    items: [] as Record<string, unknown>[],
    forgotten: 0,
    issue: "",
    waitForAcceptance: undefined as Promise<void> | undefined,
  };
  const messages = () => [
    ...(state.hasQuestion
      ? [
          {
            role: "assistant",
            id: questionId,
            turn_id: "ask",
            context: shot().context,
            content: "结尾怎么处理？",
            question: { options: ["留下悬念", "明确收束"] },
          },
        ]
      : []),
    ...accepted.flatMap((body, index) => [
      { id: `input-${index}`, role: "user", turn_id: `answer-${index}`, content: body.content },
      {
        id: `output-${index}`,
        role: "assistant",
        turn_id: `answer-${index}`,
        content: `已答复 ${index + 1}`,
      },
    ]),
  ];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://local.test");
      const route = url.pathname;
      if (init?.method && init.method !== "GET") writes.push(route);
      if (route.endsWith("/auth/me")) return Response.json({ id: "owner" });
      if (route.endsWith("/auth/csrf")) {
        if (state.disconnected) throw new TypeError("server unreachable");
        return Response.json({ csrf_token: "csrf" });
      }
      if (!route.includes(projectId)) return Response.json(null);
      if (route.endsWith("/threads")) return Response.json(ref);
      if (route.endsWith(`/threads/${threadId}`)) {
        const older = url.searchParams.has("offset");
        return Response.json({
          ...ref,
          offset: older ? 0 : 20,
          limit: 20,
          has_previous: !older,
          has_more: older,
          messages: older ? [{ ...messages()[0], id: "old", content: "历史问题" }] : messages(),
          memory: { items: state.items, forgotten_in_last_update: state.forgotten },
        });
      }
      if (route.includes("/director/turns/")) {
        const id = route.split("/").at(-1);
        return Response.json({
          id,
          thread_id: threadId,
          project_id: projectId,
          status: "completed",
          request_key: id === "ask" ? "asked" : accepted.at(-1)?.request_key,
          input_versions: shot().expectedVersions,
          output_snapshot: {},
        });
      }
      if (route === path) {
        const body = JSON.parse(String(init?.body));
        sent.push(body);
        await state.waitForAcceptance;
        if (state.disconnectBeforeAcceptance) throw new TypeError("disconnected before acceptance");
        let index = accepted.findIndex((row) => row.request_key === body.request_key);
        const replayed = index >= 0;
        if (!replayed && state.stale)
          return Response.json(
            { code: "STALE", details: { request_accepted: false } },
            { status: 409 },
          );
        if (!replayed) index = accepted.push(body) - 1;
        return Response.json(
          {
            thread_id: threadId,
            turn_id: `answer-${index}`,
            request_key: body.request_key,
            master_run_id: body.intent === "create_goal" ? "successor" : null,
          },
          { status: replayed ? 200 : 202 },
        );
      }
      if (route.endsWith("/requests")) {
        const key = url.searchParams.get("request_key")!;
        const index = accepted.findIndex((row) => row.request_key === key);
        const submitted = sent.some((row) => row.request_key === key);
        if (submitted) lookups.push(key);
        if (submitted && state.lookupError) throw new TypeError("receipt read failed");
        if (submitted && index < 0)
          return Response.json({ code: "AGENT_REQUEST_NOT_FOUND" }, { status: 404 });
        const turn = { turn_id: index < 0 ? "ask" : `answer-${index}`, thread_id: threadId };
        return Response.json({
          acceptance: { ...turn, request_key: key },
          turn: {
            ...turn,
            status: "completed",
            transport_status: "succeeded",
            ...(state.issue && { memory_status: "invalid", memory_issue: state.issue }),
          },
        });
      }
      if (route.endsWith("/plans")) return Response.json([]);
      return Response.json({});
    }),
  );
  const view = (subject = shot(), project = projectId, media: StudioMedia | null = null) => (
    <UiProvider>
      <QueryClientProvider client={client}>
        <StudioSubjectContext.Provider value={subject}>
          <StudioSelection.Provider value={{ media, attachment, showAttachment, show: vi.fn() }}>
            <CreativeDirectionPanel projectId={project} projectWorkspaceId="studio" />
          </StudioSelection.Provider>
        </StudioSubjectContext.Provider>
      </QueryClientProvider>
    </UiProvider>
  );
  return { client, state, view, writes, sent, accepted, lookups, showAttachment };
}

const hash = "b".repeat(64);
const attachments: StudioAttachment[] = [
  {
    label: "图片附件",
    part: {
      kind: "file",
      file_revision_id: "file",
      source_fragment_id: "fragment",
      expected_content_hash: hash,
    },
  },
  {
    label: "研究附件",
    prompt: "讨论研究",
    body: { text: "研究原文" },
    research_ref: { result_id: "result", revision_id: "revision", content_hash: hash },
  },
  {
    label: "知识附件",
    prompt: "讨论资料",
    body: { text: "知识原文" },
    knowledge_ref: { reference_id: "reference", revision_id: "revision", content_hash: hash },
  },
];

it.each(attachments)(
  "sends only the bound choice and keeps $label, the identical draft and its scope",
  async (attachment) => {
    const { view, sent, writes, showAttachment } = setup(attachment);
    render(view());
    const option = await choose();
    change("明确收束");
    fireEvent.click(button("全片"));
    act(() => {
      option.click();
      option.click();
    });
    await screen.findByText("已答复 1");
    await waitFor(() => expect(button("全片")).toBeEnabled());
    expect(editor()).toHaveValue("明确收束");
    expect(button("全片")).toHaveAttribute("aria-pressed", "true");
    expect(showAttachment).not.toHaveBeenCalled();
    expect(screen.getByText(attachment.label)).toBeVisible();
    expect(writes).toEqual([path]);
    expect(sent).toEqual([
      {
        question_message_id: questionId,
        intent: "conversation",
        content: "明确收束",
        resume_policy: "manual",
        request_key: expect.any(String),
        utc_offset_minutes: 0 - new Date().getTimezoneOffset(),
        ui_context: shot().context,
        expected_versions: shot().expectedVersions,
      },
    ]);
  },
);

it("requires the explicit new-plan action even after restoring a delivered film draft", async () => {
  sessionStorage.setItem(`${draftKey}.delivered-film-base`, JSON.stringify(delivery));
  sessionStorage.setItem(draftKey, "把片头缩短");
  const { view, sent, writes } = setup();
  render(view());
  fireEvent.click(await choose());
  await screen.findByText("已答复 1");
  await waitFor(() => expect(button("发送给导演")).toBeEnabled());
  expect(editor()).toHaveValue("把片头缩短");
  expect(screen.queryByRole("group", { name: "本条记忆范围" })).toBeNull();
  fireEvent.keyDown(editor(), { key: "Enter" });
  await screen.findByText("已答复 2");
  await waitFor(() => expect(editor()).toHaveValue(""));
  expect(sent.map((body) => body.intent)).toEqual(["conversation", "conversation"]);
  for (const body of sent) {
    expect(body).not.toHaveProperty("delivered_film_base");
    expect(body).not.toHaveProperty("master_run_id");
  }
  expect(sent[1]).not.toHaveProperty("question_message_id");
  change("从旧版修改片头");
  fireEvent.click(button("按这版制定新方案"));
  await waitFor(() => expect(screen.queryByRole("group", { name: "已交付修改依据" })).toBeNull());
  expect(sent[2]).toMatchObject({ intent: "create_goal", delivered_film_base: delivery.base });
  expect(sent[2]).not.toHaveProperty("ui_context");
  expect(sent[2]).not.toHaveProperty("memory_scope");
  expect(writes).toEqual([path, path, path]);
});

it("does not answer history, another shot, a new version, another episode or another project", async () => {
  const { view, writes } = setup();
  const panel = render(view());
  await choose();
  change("只改第五镜");
  fireEvent.click(button("查看更早的对话"));
  await screen.findByText("历史问题");
  expect(screen.queryByRole("group", { name: "选择一个回答" })).toBeNull();
  fireEvent.click(button("返回最新对话"));
  await choose();
  for (const subject of [
    shot("6"),
    shot("5", "2", 5),
    { ...shot(), context: { ...shot().context, episode_id: "two" } },
  ]) {
    panel.rerender(view(subject));
    expect(screen.queryByRole("group", { name: "选择一个回答" })).toBeNull();
    expect(editor()).toHaveValue("只改第五镜");
  }
  panel.rerender(view(shot(), "other-project"));
  expect(editor()).toHaveValue("");
  expect(screen.queryByText("结尾怎么处理？")).toBeNull();
  panel.rerender(view());
  expect(editor()).toHaveValue("只改第五镜");
  await waitFor(() => expect(button("明确收束")).toBeEnabled());
  expect(writes).toEqual([]);
});

it("retires a refused stale question even if the transcript read still contains it", async () => {
  const { view, state, writes } = setup();
  state.stale = true;
  render(view());
  const choice = await choose();
  change("保留草稿");
  fireEvent.click(choice);
  await screen.findByText(/问题或讨论对象已更新/);
  expect(editor()).toHaveValue("保留草稿");
  expect(screen.queryByRole("group", { name: "选择一个回答" })).toBeNull();
  expect(writes).toEqual([path]);
});

it("only reads the original answer key across a lost response, reload and delayed acceptance", async () => {
  const { view, state, sent, accepted, lookups, writes } = setup();
  state.disconnectBeforeAcceptance = true;
  const panel = render(view());
  const option = await choose();
  change("明确收束");
  fireEvent.click(option);
  await screen.findByText(/暂未查到回答回执/);
  expect(screen.queryByRole("button", { name: "继续发送原消息" })).toBeNull();
  panel.unmount();
  render(view());
  const refresh = await screen.findByRole("button", { name: "重新读取本次回执" });
  expect(editor()).toHaveValue("明确收束");
  accepted.push(sent[0]); // The original request reaches admission after the missing read.
  fireEvent.click(refresh);
  await screen.findByText("已答复 1");
  await waitFor(() => expect(button("发送给导演")).toBeEnabled());
  expect(editor()).toHaveValue("明确收束");
  expect(lookups.length).toBeGreaterThan(1);
  expect(new Set(lookups)).toEqual(new Set([sent[0].request_key]));
  expect(writes).toEqual([path]);
});

it("explicitly replays an unaccepted answer after reload and repeated missing receipts", async () => {
  const attachment = attachments[1];
  const { client, view, state, sent, accepted, lookups, writes, showAttachment } =
    setup(attachment);
  state.disconnectBeforeAcceptance = true;
  const panel = render(view());
  const choice = await choose();
  change("继续修改的草稿");
  fireEvent.click(choice);
  await screen.findByRole("button", { name: "重试原回答" });
  expect(accepted).toEqual([]);

  panel.unmount();
  client.clear();
  render(view());
  await screen.findByRole("button", { name: "重试原回答" });
  for (let i = 0; i < 2; i++) {
    const reads = lookups.length;
    await act(async () => {
      fireEvent.click(button("重新读取本次回执"));
    });
    expect(lookups.length).toBeGreaterThan(reads);
    await screen.findByRole("button", { name: "重试原回答" });
  }
  expect(writes).toEqual([path]);
  expect(button("发送给导演")).toBeDisabled();
  expect(await choose()).toBeDisabled();
  change("重连后改过的草稿");
  const changedOffset = new Date().getTimezoneOffset() + 60;
  vi.spyOn(Date.prototype, "getTimezoneOffset").mockReturnValue(changedOffset);
  state.disconnectBeforeAcceptance = false;
  const resend = button("重试原回答");
  act(() => {
    resend.click();
    resend.click();
  });
  await screen.findByText("已答复 1");
  await waitFor(() => expect(button("发送给导演")).toBeEnabled());
  expect(writes).toEqual([path, path]);
  expect(sent[1]).toEqual(sent[0]);
  expect(accepted).toEqual([sent[0]]);
  expect(new Set(lookups)).toEqual(new Set([sent[0].request_key]));
  expect(editor()).toHaveValue("重连后改过的草稿");
  expect(screen.getByText(attachment.label)).toBeVisible();
  expect(showAttachment).not.toHaveBeenCalled();
});

it("keeps an unresolved answer scoped and pending when a replay cannot reach the POST", async () => {
  const { view, state, sent, accepted, writes } = setup();
  state.disconnectBeforeAcceptance = true;
  const panel = render(view());
  const choice = await choose();
  change("原项目的草稿");
  fireEvent.click(choice);
  await screen.findByRole("button", { name: "重试原回答" });

  for (const target of [shot("6"), shot("5", "2", 5)]) {
    panel.rerender(view(target));
    expect(screen.queryByRole("button", { name: "重试原回答" })).toBeNull();
    expect(button("发送给导演")).toBeDisabled();
  }
  panel.rerender(view(shot("6"), "another-project"));
  expect(screen.queryByRole("button", { name: "重试原回答" })).toBeNull();
  panel.rerender(view());
  await screen.findByRole("button", { name: "重试原回答" });
  expect(editor()).toHaveValue("原项目的草稿");
  state.lookupError = true;
  fireEvent.click(button("重新读取本次回执"));
  await screen.findByText(/暂未确认本次消息的处理状态/);
  expect(screen.queryByRole("button", { name: "重试原回答" })).toBeNull();

  state.lookupError = false;
  fireEvent.click(button("重新读取本次回执"));
  state.disconnected = true;
  fireEvent.click(await screen.findByRole("button", { name: "重试原回答" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("原回答仍待核对");
  expect(button("发送给导演")).toBeDisabled();
  expect(await choose()).toBeDisabled();
  expect(editor()).toHaveValue("原项目的草稿");
  expect(writes).toEqual([path]);
  expect(sent).toHaveLength(1);
  expect(accepted).toEqual([]);
});

it("reuses an acceptance that becomes durable after a missing receipt", async () => {
  const { view, state, sent, accepted, writes } = setup();
  state.disconnectBeforeAcceptance = true;
  render(view());
  fireEvent.click(await choose());
  const resend = await screen.findByRole("button", { name: "重试原回答" });
  accepted.push(sent[0]); // The original admission wins the race with the replay.
  state.disconnectBeforeAcceptance = false;
  fireEvent.click(resend);
  await screen.findByText("已答复 1");
  await waitFor(() => expect(screen.queryByRole("button", { name: "重试原回答" })).toBeNull());
  expect(writes).toEqual([path, path]);
  expect(sent[1]).toEqual(sent[0]);
  expect(accepted).toEqual([sent[0]]);
});

it("sends one explicit reference per ordinary message from the main composer", async () => {
  const { view, state, sent, writes } = setup();
  state.hasQuestion = false;
  const panel = render(view());
  await screen.findByRole("button", { name: "查看更早的对话" });
  const rows = [
    ["全片", "project", "全片不要苦情结尾"],
    ["本集", "episode", "这一集用倒叙"],
    ["本场", "scene", "第 2 场只留脚步声"],
    ["仅此镜", "shot", "第 5 镜单独加钟声"],
  ];
  for (const [index, [label, scope, text]] of rows.entries()) {
    change(text);
    fireEvent.click(button(label));
    expect(button(label)).toHaveAttribute("aria-pressed", "true");
    fireEvent.keyDown(editor(), { key: "Enter", shiftKey: true });
    fireEvent.keyDown(editor(), { key: "Enter", isComposing: true });
    fireEvent.keyDown(editor(), { key: "Enter", repeat: true });
    expect(sent).toHaveLength(index);
    fireEvent.keyDown(editor(), { key: "Enter" });
    await waitFor(() => expect(editor()).toHaveValue(""));
    expect(sent[index]).toMatchObject({
      content: text,
      memory_scope: scope,
      intent: "conversation",
      ui_context: shot().context,
      expected_versions: shot().expectedVersions,
    });
    expect(sent[index]).not.toHaveProperty("question_message_id");
    expect(button(label)).toHaveAttribute("aria-pressed", "false");
  }
  change("试着再轻松一点");
  fireEvent.click(button("仅此镜"));
  panel.rerender(view(shot("6")));
  expect(button("仅此镜")).toHaveAttribute("aria-pressed", "false");
  expect(editor()).toHaveValue("试着再轻松一点");
  fireEvent.click(button("发送给导演"));
  await waitFor(() => expect(editor()).toHaveValue(""));
  expect(sent[4]).not.toHaveProperty("memory_scope");
  expect(sent[4].ui_context).toEqual(shot("6").context);
  expect(writes).toEqual(Array(5).fill(path));
  panel.rerender(view({ label: "项目", context: {} }));
  expect(
    within(screen.getByRole("group", { name: "本条记忆范围" })).getAllByRole("button"),
  ).toEqual([button("全片")]);
});

it("explains active, stale and unscoped records across scenes and prepares a confirmed forget request", async () => {
  const { view, state, sent, writes } = setup();
  state.hasQuestion = false;
  const note = { source_thread_id: threadId, status: "active", evidence_message_ids: ["source"] };
  state.items = [
    {
      ...note,
      id: "global",
      scope_type: "project",
      scope_entity_id: projectId,
      quotes: ["不要苦情结尾"],
    },
    { ...note, id: "sound", scope_type: "scene", scope_entity_id: "2", quotes: ["只留脚步声"] },
    {
      ...note,
      id: "bell",
      scope_type: "shot",
      scope_entity_id: "5",
      quotes: ["单独加钟声"],
      exception_to: "sound",
    },
    {
      ...note,
      id: "prior",
      status: "stale",
      stale_reason: "entity_or_profile_version",
      quotes: ["旧稿"],
    },
    { ...note, id: "legacy", quotes: ["旧的偏好"] },
  ];
  const panel = render(view());
  fireEvent.click(await screen.findByRole("button", { name: "对话记忆" }));
  expect(screen.getByText("失效原因 · 相关对象或创作档案的版本已变化")).toBeVisible();
  expect(screen.getAllByText(/范围待确认/)).toHaveLength(2);
  expect(screen.getByText("局部例外 · 只留脚步声")).toBeVisible();
  panel.rerender(view(shot("6")));
  expect(screen.getByText("不要苦情结尾")).toBeVisible();
  expect(screen.getByText("只留脚步声")).toBeVisible();
  expect(screen.queryByText("单独加钟声")).toBeNull();
  panel.rerender(view(shot("1", "3")));
  expect(screen.getByText("不要苦情结尾")).toBeVisible();
  expect(screen.queryByText("只留脚步声")).toBeNull();
  expect(button("其他对象的记忆（2）")).toBeVisible();
  panel.rerender(view());
  const bell = within(screen.getByText("单独加钟声").closest("li")!);
  fireEvent.click(bell.getByRole("button", { name: "记忆出处" }));
  expect(bell.getByText("原消息：source")).toBeVisible();
  fireEvent.click(bell.getByRole("button", { name: "起草纠正" }));
  expect(editor()).toHaveValue("请纠正仅此镜的创作参考「单独加钟声」，改为：");
  expect(bell.getByRole("button", { name: "起草遗忘请求" })).toBeDisabled();
  change("");
  fireEvent.click(bell.getByRole("button", { name: "起草遗忘请求" }));
  expect(writes).toEqual([]);
  panel.rerender(view(shot("6")));
  expect(button("发送给导演")).toBeDisabled();
  fireEvent.keyDown(editor(), { key: "Enter" });
  expect(writes).toEqual([]);
  panel.rerender(view());
  expect(editor()).toHaveValue("请忘记仅此镜的创作参考「单独加钟声」。");
  state.items = state.items.filter((item) => item.id !== "bell");
  state.forgotten = 1;
  fireEvent.click(button("发送给导演"));
  await screen.findByText("上次更新已忘记 1 条记忆。");
  expect(screen.queryByText("单独加钟声")).toBeNull();
  expect(sent[0]).toMatchObject({
    content: "请忘记仅此镜的创作参考「单独加钟声」。",
    intent: "conversation",
    ui_context: shot().context,
  });
  expect(sent[0]).not.toHaveProperty("memory_scope");
  expect(writes).toEqual([path]);
});

it.each([
  ["memory_budget_exceeded", "记忆容量不足", "先忘记不再需要的记忆，或明确说出要替换哪一条"],
  ["scope_unconfirmed", "尚未确认适用范围", "指定记忆范围"],
  ["exception_unconfirmed", "尚未确认例外", "对哪条原规则破例"],
])(
  "explains %s against the actual user message and keeps the answer",
  async (issue, reason, action) => {
    const { view, state, writes } = setup();
    state.hasQuestion = false;
    state.issue = issue;
    render(view());
    await screen.findByRole("button", { name: "查看更早的对话" });
    fireEvent.click(await screen.findByRole("button", { name: "仅此镜" }));
    change("这一镜可以有一声钟响");
    fireEvent.click(button("发送给导演"));
    await screen.findByText("已答复 1");
    const notice = await screen.findByRole("alert");
    expect(notice).toHaveTextContent(reason);
    expect(notice).toHaveTextContent(action);
    expect(notice).toHaveTextContent("未保存");
    expect(notice).toHaveTextContent("本轮原话「这一镜可以有一声钟响」");
    expect(screen.getByText("已答复 1")).toBeVisible();
    expect(writes).toEqual([path]);
  },
);

it("localizes unconfirmed scope and changed exception parents without offering stale actions", async () => {
  const { view, state, writes } = setup();
  const note = { source_thread_id: threadId, status: "stale", evidence_message_ids: ["origin"] };
  state.items = [
    { ...note, id: "legacy", quotes: ["旧的偏好"], stale_reason: "scope_unconfirmed" },
    {
      ...note,
      id: "exception",
      scope_type: "shot",
      scope_entity_id: "5",
      quotes: ["只响一次"],
      stale_reason: "exception_parent_changed",
      exception_to: "previous",
    },
  ];
  render(view());
  fireEvent.click(await screen.findByRole("button", { name: "对话记忆" }));
  expect(screen.getByText("失效原因 · 适用范围尚未确认")).toBeVisible();
  expect(screen.getByText("失效原因 · 例外所依据的原规则已变化")).toBeVisible();
  expect(screen.queryByRole("button", { name: "起草纠正" })).toBeNull();
  expect(writes).toEqual([]);
});

it("does not queue an offline choice for automatic delivery after reconnect", async () => {
  const { view, writes, state } = setup();
  render(view());
  const choice = await choose();
  const online = vi.spyOn(navigator, "onLine", "get").mockReturnValue(false);
  state.disconnected = true;
  change("继续修改的草稿");
  fireEvent.click(choice);
  expect(await screen.findByRole("alert")).toHaveTextContent("回答尚未发送");
  state.disconnected = false;
  online.mockRestore();
  await act(async () => {
    window.dispatchEvent(new Event("online"));
  });
  expect(writes).toEqual([]);
  expect(editor()).toHaveValue("继续修改的草稿");
});

it("can answer on a reachable local installation without internet access", async () => {
  const { view, writes } = setup();
  render(view());
  const choice = await choose();
  vi.spyOn(navigator, "onLine", "get").mockReturnValue(false);
  fireEvent.click(choice);
  await screen.findByText("已答复 1");
  expect(writes).toEqual([path]);
});

it("cannot settle an old project's choice into the new project's composer", async () => {
  const { view, state, writes, showAttachment } = setup();
  let accept!: () => void;
  state.waitForAcceptance = new Promise<void>((resolve) => {
    accept = resolve;
  });
  const panel = render(view());
  fireEvent.click(await choose());
  await waitFor(() => expect(writes).toEqual([path]));
  panel.rerender(view(shot("6"), "another-project"));
  change("明确收束");
  await act(async () => {
    accept();
  });
  expect(editor()).toHaveValue("明确收束");
  expect(screen.queryByText("已答复 1")).toBeNull();
  expect(showAttachment).not.toHaveBeenCalled();
  expect(writes).toEqual([path]);
  panel.rerender(view());
  await screen.findByText("已答复 1");
  expect(writes).toEqual([path]);
});

it("keeps an attached player image pending without adding its artifact to a text question", async () => {
  const { view, sent, writes } = setup();
  render(
    view(shot(), projectId, {
      id: "picture",
      shotId: "5",
      url: "/fixture/picture",
      contentHash: hash,
      player: { current: null },
      video: false,
    }),
  );
  const option = await choose();
  change("稍后讨论这张图片");
  fireEvent.click(button("附上这张图片"));
  const preview = screen.getByRole("img", { name: "将随消息发送的画面" });
  expect(button("发送给导演")).toBeDisabled();
  fireEvent.click(option);
  await screen.findByText("已答复 1");
  expect(screen.getByRole("img", { name: "将随消息发送的画面" })).toBe(preview);
  expect(sent[0]).toMatchObject({
    question_message_id: questionId,
    intent: "conversation",
    content: "明确收束",
  });
  expect(sent[0].ui_context).toEqual(shot().context);
  expect(sent[0]).not.toHaveProperty("media_parts");
  expect(editor()).toHaveValue("稍后讨论这张图片");
  fireEvent.load(preview);
  await waitFor(() => expect(button("发送给导演")).toBeEnabled());
  expect(writes).toEqual([path]);
});
