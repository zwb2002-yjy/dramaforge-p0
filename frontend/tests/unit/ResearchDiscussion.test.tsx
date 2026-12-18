import { useState } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import {
  AttachToProjectDirector,
  StudioSelection,
  type StudioAttachment,
} from "../../src/components/workstation/StudioSelection";
import { ResearchPanel } from "../../src/features/research/ResearchPanel";
import { CreativeDirectionPanel } from "../../src/features/script/CreativeDirectionPanel";
import { UiProvider } from "../../src/components/ui";
import { selectValue } from "./selectValue";

const project = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const result = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const revision = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";
const hash = "b".repeat(64);
function Workbench() {
  const [attachment, showAttachment] = useState<StudioAttachment | null>(null);
  return (
    <StudioSelection.Provider
      value={{
        attachment,
        showAttachment,
        media: null,
        show: () => {},
      }}
    >
      <AttachToProjectDirector.Provider value={showAttachment}>
        <ResearchPanel projectId={project} />
      </AttachToProjectDirector.Provider>
      <CreativeDirectionPanel projectId={project} />
    </StudioSelection.Provider>
  );
}
afterEach(() => {
  vi.unstubAllGlobals();
  sessionStorage.clear();
});
it.each([
  { case: "public title", title: "研究来源未允许本次导演解读" },
  { case: "private diagnostic", title: "内部诊断：私有来源正文及凭据不得展示" },
])(
  "previews only the selected research body, sends one typed identity, and retains the question after refusal ($case)",
  async ({ title }) => {
    const posts: Record<string, unknown>[] = [];
    const ref = { result_id: result, revision_id: revision, content_hash: hash };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const path = new URL(String(input), "http://local.test").pathname;
        let data: unknown = { items: [], total: 0 };
        let status = 200;
        if (path.endsWith("/research-results"))
          data = {
            items: [
              {
                id: result,
                current_revision_id: revision,
                kind: "person",
                version: 2,
                current: { summary: "桥匠" },
                project_id: project,
                archived_at: null,
              },
            ],
            total: 1,
          };
        if (path.endsWith("/research-revisions/" + revision))
          data = {
            id: revision,
            result_id: result,
            number: 1,
            content_hash: hash,
            verification: "unverified",
            body: { schema_version: 1, display_name: "张先生" },
            citations: [{ id: "source", quoted_text: "私有引文原句", source_available: true }],
          };
        if (path.endsWith("/files")) data = [];
        if (path.endsWith("/director/threads"))
          data = { id: "thread", scope_type: "project", scope_entity_id: project };
        if (path.endsWith("/threads/thread")) data = { messages: [] };
        if (path.endsWith("/auth/csrf")) data = { csrf_token: "test" };
        if (path.endsWith("/messages")) {
          posts.push(JSON.parse(String(init?.body)));
          status = 422;
          data = {
            title,
            details: { request_accepted: false, code: "RESEARCH_CONTEXT_SOURCE_RESTRICTED" },
          };
        }
        return new Response(JSON.stringify(data), {
          status,
          headers: { "Content-Type": "application/json" },
        });
      }),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <UiProvider>
        <QueryClientProvider client={client}>
          <Workbench />
        </QueryClientProvider>
      </UiProvider>,
    );
    fireEvent.click(await screen.findByRole("button", { name: "请导演解释" }));
    const preview = within(await screen.findByLabelText("将随消息发送的研究正文"));
    expect(preview.getByText("张先生")).toBeVisible();
    expect(preview.queryByText(/私有引文/)).toBeNull();
    expect(posts).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "请导演建议补充" }));
    const input = screen.getByRole("textbox", { name: "给导演的想法" });
    expect(input).toHaveValue("请建议这条研究还可以补充哪些内容，并指出需要核实的地方。");
    fireEvent.change(input, { target: { value: "我有自己的问题" } });
    fireEvent.click(screen.getByRole("button", { name: "请导演解释" }));
    expect(input).toHaveValue("我有自己的问题");
    fireEvent.click(screen.getByRole("button", { name: "发送给导演" }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]).toEqual({
      resume_policy: "manual",
      content: "我有自己的问题",
      intent: "conversation",
      utc_offset_minutes: 0 - new Date().getTimezoneOffset(),
      request_key: expect.any(String),
      research_ref: ref,
    });
    expect(
      await screen.findByText("这份资料尚未获准用于导演解读。请查看资料的使用权限。"),
    ).toBeVisible();
    expect(screen.queryByText(/内部诊断：私有来源正文及凭据不得展示/)).toBeNull();
    expect(input).toHaveValue("我有自己的问题");
    fireEvent.click(screen.getByRole("button", { name: "移除研究附件" }));
    expect(screen.queryByLabelText("将随消息发送的研究正文")).toBeNull();
  },
);

it("shows complete selected originals and the destination, without sending before explicit chat confirmation", async () => {
  const ref = { result_id: result, revision_id: revision, content_hash: hash };
  const fingerprint = "0".repeat(64);
  const texts = ["地方志：古桥初建写作1893年。", "访谈：只记复建，初建年份不详。"];
  const excluded = "没有选的另一段，不得提交。";
  const files = texts.map((_, i) => ({
    id: `file-${i}`,
    revision_id: `rev-${i}`,
    current_extraction_id: `extract-${i}`,
    filename: `资料${i + 1}.txt`,
    project_id: project,
    status: "parsed",
    source_available: true,
    content_version: 1,
    version: 1,
  }));
  const chunks = files.map((file, i) => ({
    source_id: file.id,
    revision_id: file.revision_id,
    chunk_id: `chunk-${i}`,
    content_hash: String(i + 1).repeat(64),
    chunk_index: 0,
    locator: { section: `第 ${i + 1} 段`, spans: [{ fragment_id: `part-${i}` }] },
    title: file.filename,
    scope: "project",
    kind: "project_file",
    text: texts[i],
  }));
  const passages = chunks.map(({ source_id, revision_id, chunk_id, content_hash }) => ({
    doc_id: source_id,
    revision_id,
    chunk_id,
    content_hash,
  }));
  const previews: unknown[] = [];
  const turns: unknown[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = new URL(String(input), "http://local.test").pathname;
      let data: unknown = { items: [], total: 0 };
      let status = 200;
      if (path.endsWith("/auth/csrf")) data = { csrf_token: "test" };
      if (path.endsWith("/research-results"))
        data = {
          items: [
            {
              id: result,
              current_revision_id: revision,
              kind: "summary",
              version: 2,
              current: { summary: "双原件对照" },
              project_id: project,
              archived_at: null,
            },
          ],
          total: 1,
        };
      if (path.endsWith("/research-revisions/" + revision))
        data = {
          id: revision,
          result_id: result,
          number: 1,
          content_hash: hash,
          body: { schema_version: 1, text: "旧研究正文，不随选段发送。" },
          citations: files.map((file, i) => ({
            id: `citation-${i}`,
            filename: file.filename,
            file_version: 1,
            source_available: true,
            file_revision_id: file.revision_id,
            source_fragment_id: `part-${i}`,
            quoted_text: texts[i],
          })),
        };
      if (path.endsWith("/files")) data = files;
      const chunk = chunks.find(({ revision_id }) => path.endsWith(`/${revision_id}/chunks`));
      if (chunk)
        data = {
          items: [chunk, { ...chunk, chunk_id: "excluded", chunk_index: 1, text: excluded }],
          total: 2,
          next_offset: null,
        };
      if (path.endsWith("/research-excerpt-preview")) {
        previews.push(JSON.parse(String(init?.body)));
        data = {
          destination_host: "model.example.invalid",
          destination_revision_id: "frozen-destination",
          processing_location: "external",
          model_id: "text-test",
          preview_fingerprint: fingerprint,
          passages: passages.map((item, i) => ({
            citation: { ...item, title: files[i].filename, locator: `第 ${i + 1} 段` },
            text: texts[i],
          })),
        };
      }
      if (path.endsWith("/director/threads"))
        data = { id: "thread", scope_type: "project", scope_entity_id: project };
      if (path.endsWith("/threads/thread")) data = { messages: [] };
      if (path.endsWith("/messages")) {
        turns.push(JSON.parse(String(init?.body)));
        status = 422;
        data = {
          title: "资料许可已变化，原文未发送。",
          details: { request_accepted: false, code: "RESEARCH_CONTEXT_SOURCE_RESTRICTED" },
        };
      }
      return new Response(JSON.stringify(data), {
        status,
        headers: { "Content-Type": "application/json" },
      });
    }),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <UiProvider>
      <QueryClientProvider client={client}>
        <Workbench />
      </QueryClientProvider>
    </UiProvider>,
  );
  fireEvent.click(await screen.findByRole("button", { name: "选原文让导演比较" }));
  const picker = await screen.findByRole("combobox", { name: "选择原文资料" });
  for (const file of files) {
    await selectValue(picker, file.id);
    fireEvent.click(await screen.findByRole("button", { name: "选取第 1 段" }));
  }
  expect(previews).toHaveLength(0);
  expect(turns).toHaveLength(0);
  fireEvent.click(screen.getByRole("button", { name: "预览发送的原文" }));
  const active = within(await screen.findByLabelText("本次发送的完整原文"));
  expect(active.getByText(/model\.example\.invalid/)).toBeVisible();
  expect(active.getByText(texts[0])).toBeVisible();
  expect(active.getByText(texts[1])).toBeVisible();
  expect(active.queryByText(excluded)).toBeNull();
  expect(previews).toEqual([{ research_ref: ref, excerpts: { passages } }]);
  fireEvent.click(screen.getByRole("button", { name: "用这些原文向导演提问" }));
  expect(turns).toHaveLength(0);
  const composer = within(await screen.findByLabelText("将随消息发送的原文"));
  expect(composer.queryByText("旧研究正文，不随选段发送。")).toBeNull();
  fireEvent.click(composer.getByRole("button", { name: "核对原文和接收方" }));
  const outgoing = within(await composer.findByLabelText("本次发送的完整原文"));
  expect(outgoing.getByText(texts[0])).toBeVisible();
  expect(outgoing.getByText(texts[1])).toBeVisible();
  expect(outgoing.queryByText(excluded)).toBeNull();
  expect(screen.queryByRole("button", { name: "根据这份研究制定制作方案" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "发送给导演" }));
  await waitFor(() => expect(turns).toHaveLength(1));
  expect(turns[0]).toMatchObject({
    intent: "conversation",
    research_ref: { ...ref, excerpts: { passages, preview_fingerprint: fingerprint } },
  });
  for (const text of [...texts, excluded]) expect(JSON.stringify(turns[0])).not.toContain(text);
  expect(
    await screen.findByText("这份资料尚未获准用于导演解读。请查看资料的使用权限。"),
  ).toBeVisible();
  expect(screen.queryByText("资料许可已变化，原文未发送。")).toBeNull();
  expect(screen.getByRole("textbox", { name: "给导演的想法" })).toHaveValue(
    (turns[0] as { content: string }).content,
  );
  expect(turns).toHaveLength(1);
});
