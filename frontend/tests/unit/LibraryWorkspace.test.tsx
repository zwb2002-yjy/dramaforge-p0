import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { UiProvider } from "../../src/components/ui";
import { LibraryWorkspace } from "../../src/features/knowledge/LibraryWorkspace";
import { CitationLinks } from "../../src/features/knowledge/SourceExcerptDrawer";
import { setSelectedWorkspaceId } from "../../src/lib/navigationPreferences";
import { renderWithRouter } from "./renderWithRouter";

const item = {
  source_id: "doc",
  revision_id: "rev",
  scope: "institution",
  kind: "knowledge",
  title: "水乡志",
  tags: ["风俗"],
  permission: "ai_reference",
  status: "published",
  version: 2,
  permission_revision: 1,
  can_edit: true,
};
const hit = {
  ...item,
  chunk_id: "chunk",
  locator: { label: "第 12 页" },
  text: "居民在石桥下举行竞渡。",
  score: 0.92,
  content_hash: "a".repeat(64),
};
const json = (body: unknown, status = 200) =>
  Promise.resolve(
    new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } }),
  );
function display(node: React.ReactNode, path?: string) {
  setSelectedWorkspaceId("workspace");
  const content = (
    <UiProvider>
      <QueryClientProvider
        client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      >
        {node}
      </QueryClientProvider>
    </UiProvider>
  );
  return path ? renderWithRouter(content, path) : render(content);
}
afterEach(() => {
  vi.unstubAllGlobals();
  setSelectedWorkspaceId(null);
});

it("saves a draft without publishing and keeps its selected tags and internal-only permission", async () => {
  const writes: Record<string, unknown>[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://local.test");
      if (url.pathname.endsWith("/auth/csrf")) return json({ csrf_token: "local" });
      if (url.pathname.endsWith("/knowledge/entries") && init?.method === "POST") {
        writes.push(JSON.parse(String(init.body)));
        return json({ entry_id: "doc", revision_id: "rev" }, 201);
      }
      if (url.pathname.endsWith("/library/items"))
        return json({
          items: writes.length ? [{ ...item, status: "draft", permission: "internal_only" }] : [],
          total: writes.length,
          next_offset: null,
        });
      return json({ items: [], total: 0, next_offset: null });
    }),
  );
  display(<LibraryWorkspace scope="institution" />);
  fireEvent.click(await screen.findByRole("button", { name: "写条目" }));
  const dialog = await screen.findByRole("dialog");
  fireEvent.change(within(dialog).getByLabelText("标题"), { target: { value: "水乡志" } });
  fireEvent.change(within(dialog).getByLabelText("正文"), { target: { value: hit.text } });
  fireEvent.change(within(dialog).getByLabelText("标签"), { target: { value: "风俗，地方志" } });
  fireEvent.change(within(dialog).getByLabelText(/使用范围/), {
    target: { value: "internal_only" },
  });
  fireEvent.click(within(dialog).getByRole("button", { name: "保存草稿" }));
  await screen.findByText("草稿已保存。");
  expect(writes).toHaveLength(1);
  expect(writes[0]).toMatchObject({
    title: "水乡志",
    allow_ai: false,
    tags: ["风俗", "地方志"],
    body: { schema_version: 1, text: hit.text },
  });
  expect(writes[0]).toHaveProperty("operation", "save_draft");
  expect(await screen.findByLabelText("当前资料使用范围")).toHaveValue("internal_only");
});

it("opens the exact cited revision with the source hash and shows only its matching excerpt", async () => {
  const reads: URL[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL) => {
      reads.push(new URL(String(input), "http://local.test"));
      return json(hit);
    }),
  );
  display(
    <CitationLinks
      projectId="project"
      citations={[
        {
          doc_id: "doc",
          revision_id: "rev",
          chunk_id: "chunk",
          scope: "institution",
          kind: "knowledge",
          title: "水乡志",
          locator: "第 12 页",
          content_hash: hit.content_hash,
        },
      ]}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: /水乡志.*第 12 页/ }));
  const dialog = await screen.findByRole("dialog");
  await waitFor(() => expect(dialog.querySelector("mark")).toHaveTextContent(hit.text));
  expect(reads[0].pathname).toBe("/api/v1/library/chunks/chunk");
  expect(reads[0].searchParams.get("expected_hash")).toBe(hit.content_hash);
  expect(reads[0].searchParams.get("project_id")).toBe("project");
});

it("uploads dropped documents with the chosen restriction and searches their passages without a publication step", async () => {
  let uploaded = false;
  const calls: { method: string; url: URL }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://local.test");
      calls.push({ method: init?.method ?? "GET", url });
      if (url.pathname.endsWith("/auth/csrf")) return json({ csrf_token: "local" });
      if (url.pathname.endsWith("/library/originals")) {
        uploaded = true;
        return json(item, 201);
      }
      if (url.pathname.endsWith("/library/search")) return json([hit]);
      if (url.pathname.endsWith("/library/chunks/chunk")) return json(hit);
      return json({ items: uploaded ? [item] : [], total: uploaded ? 1 : 0, next_offset: null });
    }),
  );
  display(<LibraryWorkspace scope="institution" />);
  fireEvent.change(screen.getByLabelText("新上传资料"), { target: { value: "internal_only" } });
  fireEvent.drop(screen.getByRole("region", { name: "文化知识库" }), {
    dataTransfer: { files: [new File([hit.text], "水乡志.txt", { type: "text/plain" })] },
  });
  await screen.findByText("资料已保存。");
  const uploads = calls.filter((c) => c.method === "POST");
  expect(uploads).toHaveLength(1);
  expect(uploads[0].url.searchParams.get("filename")).toBe("水乡志.txt");
  expect(uploads[0].url.searchParams.get("permission")).toBe("internal_only");
  fireEvent.change(screen.getByRole("searchbox", { name: "搜索资料" }), {
    target: { value: "竞渡" },
  });
  fireEvent.click(screen.getByRole("button", { name: "搜索" }));
  fireEvent.click(await screen.findByRole("button", { name: /水乡志.*第 12 页/ }));
  await waitFor(() =>
    expect(screen.getByRole("dialog").querySelector("mark")).toHaveTextContent(hit.text),
  );
  expect(calls.some((c) => c.url.searchParams.get("q") === "竞渡")).toBe(true);
});

it.each(["backend", "gateway"] as const)(
  "continues after a %s file-size rejection, but waits for explicit keyed replay after a lost response",
  async (origin) => {
    const names = ["保留原件.txt", "超过大小限制.txt", "回执待核对.txt", "后续原件.txt"];
    const attempts: { filename: string; key: string; allowAi: string | null }[] = [];
    const accepted = new Map<string, typeof item>();
    let lostResponse = false;
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), "http://local.test");
        if (url.pathname.endsWith("/auth/csrf")) return json({ csrf_token: "local" });
        if (url.pathname === "/api/v1/projects/project/files" && init?.method === "POST") {
          const filename = url.searchParams.get("filename")!;
          const key = url.searchParams.get("request_key")!;
          attempts.push({ filename, key, allowAi: url.searchParams.get("allow_ai") });
          if (filename === names[1]) {
            return origin === "backend"
              ? json({ code: "SOURCE_TOO_LARGE", detail: "Source exceeds upload limit" }, 413)
              : Promise.resolve(
                  new Response("<h1>413 Request Entity Too Large</h1>", {
                    status: 413,
                    headers: { "Content-Type": "text/html" },
                  }),
                );
          }
          const entry = accepted.get(key) ?? {
            ...item,
            source_id: `file-${key}`,
            revision_id: `rev-${key}`,
            scope: "project",
            kind: "project_file",
            title: filename,
            permission: "internal_only",
            status: "parsed",
          };
          accepted.set(key, entry);
          if (filename === names[2] && !lostResponse) {
            lostResponse = true;
            return Promise.reject(new TypeError("上传回执连接中断"));
          }
          return json({ id: entry.source_id, revision_id: entry.revision_id }, 201);
        }
        if (url.pathname.endsWith("/library/items"))
          return json({ items: [...accepted.values()], total: accepted.size, next_offset: null });
        if (url.pathname.endsWith("/cloud-access"))
          return json({ allow_external_cloud: false, permission_revision: 1 });
        return json({ items: [], total: 0, next_offset: null });
      }),
    );
    display(<LibraryWorkspace scope="project" projectId="project" />, "/projects/project");
    fireEvent.change(screen.getByLabelText("新上传资料"), { target: { value: "internal_only" } });
    fireEvent.change(screen.getByLabelText("选择资料文件"), {
      target: { files: names.map((name) => new File(["合成原件"], name, { type: "text/plain" })) },
    });

    const retry = await screen.findByRole("button", { name: "重试剩余文件" });
    expect(attempts.map(({ filename }) => filename)).toEqual(names.slice(0, 3));
    expect(screen.getByText(names[1], { exact: true })).toBeVisible();
    expect(screen.getByText(/上传回执连接中断/u)).toBeVisible();
    expect(screen.getByText("已保存 1 份资料。")).toBeVisible();
    expect(accepted.size).toBe(2);

    // Editing the chooser for a future upload must not expand the saved jobs' permission.
    fireEvent.change(screen.getByLabelText("新上传资料"), { target: { value: "ai_reference" } });
    fireEvent.click(retry);
    await screen.findByText("已保存 3 份资料。");
    expect(attempts.map(({ filename }) => filename)).toEqual([
      ...names.slice(0, 3),
      ...names.slice(2),
    ]);
    expect(attempts[3]).toEqual(attempts[2]);
    expect(new Set(attempts.map(({ key }) => key)).size).toBe(names.length);
    expect(attempts.every(({ allowAi }) => allowAi === "false")).toBe(true);
    expect(accepted.size).toBe(3);
    expect(screen.getByText(names[1], { exact: true })).toBeVisible();
    expect(screen.queryByRole("button", { name: "重试剩余文件" })).not.toBeInTheDocument();
  },
);

it.each([
  [401, "UNAUTHORIZED"],
  [403, "FORBIDDEN"],
  [404, "NOT_FOUND"],
  [409, "CONFLICT"],
  [422, "VALIDATION_ERROR"],
] as const)("pauses the whole batch on non-size rejection %i %s", async (status, code) => {
  const attempts: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://local.test");
      if (url.pathname.endsWith("/auth/csrf")) return json({ csrf_token: "local" });
      if (url.pathname.endsWith("/library/originals") && init?.method === "POST") {
        attempts.push(url.searchParams.get("filename")!);
        return json({ code, detail: "未受理当前上传" }, status);
      }
      return json({ items: [], total: 0, next_offset: null });
    }),
  );
  display(<LibraryWorkspace scope="institution" />);
  fireEvent.change(screen.getByLabelText("选择资料文件"), {
    target: { files: [new File(["a"], "第一份.txt"), new File(["b"], "不能自动提交.txt")] },
  });
  await screen.findByRole("button", { name: "重试剩余文件" });
  expect(attempts).toEqual(["第一份.txt"]);
  expect(screen.queryByText("资料已保存。")).not.toBeInTheDocument();
});

it("edits the full version and preserves its source constraints when only the title changes", async () => {
  const writes: Record<string, unknown>[] = [];
  const fullText = "完整原文".repeat(180);
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://local.test");
      if (url.pathname.endsWith("/auth/csrf")) return json({ csrf_token: "local" });
      if (url.pathname.endsWith("/library/items"))
        return json({ items: [item], total: 1, next_offset: null });
      if (url.pathname.endsWith("/knowledge/entries/doc"))
        return json({ id: "doc", kind: "summary", current_revision_id: "rev" });
      if (url.pathname.endsWith("/entries/doc/revisions") && init?.method === "POST") {
        writes.push(JSON.parse(String(init.body)));
        return json({ entry_id: "doc", revision_id: "new-rev" }, 201);
      }
      if (url.pathname.endsWith("/entries/doc/revisions"))
        return json({
          items: [
            {
              id: "rev",
              shared_content_state: "complete",
              allowed_uses: ["research"],
              body: { schema_version: 1, text: fullText, evidence_note: "original" },
            },
          ],
          total: 1,
        });
      return json({ items: [hit], total: 1, next_offset: null });
    }),
  );
  display(<LibraryWorkspace scope="institution" />);
  fireEvent.click(await screen.findByRole("button", { name: "编辑条目" }));
  const editor = await screen.findByRole("dialog");
  const content = await within(editor).findByLabelText("正文");
  expect(content).toHaveValue(fullText);
  fireEvent.change(within(editor).getByLabelText("标题"), { target: { value: "修订题名" } });
  fireEvent.click(within(editor).getByRole("button", { name: "预览发布" }));
  expect(writes).toHaveLength(0);
  fireEvent.click(await screen.findByRole("button", { name: "确认发布" }));
  await waitFor(() => expect(writes).toHaveLength(1));
  expect(writes[0]).toMatchObject({
    expected_version: 2,
    title: "修订题名",
    body: { text: fullText, evidence_note: "original" },
  });
  expect(writes[0]).not.toHaveProperty("allow_ai");
  expect(writes[0]).toHaveProperty("allowed_uses", ["research"]);
  expect(writes[0]).not.toHaveProperty("source_links");
});

it("waits for explicit confirmation before publishing an entry", async () => {
  const writes: Record<string, unknown>[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const path = new URL(String(input), "http://local.test").pathname;
      if (path.endsWith("/auth/csrf")) return json({ csrf_token: "local" });
      if (path.endsWith("/knowledge/entries") && init?.method === "POST") {
        writes.push(JSON.parse(String(init.body)));
        return json({ entry_id: "doc", revision_id: "rev" }, 201);
      }
      return json({ items: [], total: 0, next_offset: null });
    }),
  );
  display(<LibraryWorkspace scope="institution" />);
  fireEvent.click(await screen.findByRole("button", { name: "写条目" }));
  const editor = await screen.findByRole("dialog", { name: "写知识条目" });
  fireEvent.change(within(editor).getByLabelText("标题"), { target: { value: "水乡志" } });
  fireEvent.change(within(editor).getByLabelText("正文"), { target: { value: hit.text } });
  fireEvent.click(within(editor).getByRole("button", { name: "预览发布" }));
  const confirm = await screen.findByRole("button", { name: "确认发布" });
  expect(writes).toHaveLength(0);
  fireEvent.click(confirm);
  await screen.findByText("条目已发布。");
  expect(writes).toEqual([expect.objectContaining({ operation: "publish", title: "水乡志" })]);
});
