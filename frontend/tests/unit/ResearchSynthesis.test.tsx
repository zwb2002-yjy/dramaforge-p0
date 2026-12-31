import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { UiProvider } from "../../src/components/ui";
import {
  AttachToProjectDirector,
  type StudioAttachment,
} from "../../src/components/workstation/StudioSelection";
import { ResearchPanel } from "../../src/features/research/ResearchPanel";
import { selectValue } from "./selectValue";

const project = "p-cultural";
const result = "combined-result";
const revision = "combined-revision";
const hash = "b".repeat(64);
const draft = "县志记初建，访谈说复建；是否是同一事件仍待核对。";
const suggestion = "先分开记录初建和复建，不给出未经核实的年份。";
const pinned = { result_id: result, revision_id: revision, content_hash: hash };

const files = ["alpha1", "beta22"].map((id, index) => ({
  id,
  project_id: project,
  filename: "地方志.txt",
  content_version: 1,
  revision_id: "revision-" + id,
  current_extraction_id: "extraction-" + id,
  status: "parsed",
  source_available: true,
  version: 1,
  attempt: 1,
  order: index,
}));

const parts = files.map((file, index) => ({
  id: "part-" + file.id,
  extraction_id: file.current_extraction_id,
  file_revision_id: file.revision_id,
  locator: {
    kind: "paragraph",
    container_key: "text-lines",
    paragraph_start: index,
    paragraph_end: index + 1,
  },
  extraction_schema_version: 2,
  text_content: ["馆藏页：庙前古桥为初建。", "访问记录：后来又复建了桥。"][index],
  extraction_method: "native_text",
  ordinal: 0,
  source_available: true,
}));

function json(body: unknown) {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      headers: { "Content-Type": "application/json" },
    }),
  );
}

function setup(
  options: {
    manySources?: boolean;
    source?: { revision: string; extraction: string; fragment: string; offset?: number };
  } = {},
) {
  let created = false;
  const filler = options.manySources
    ? Array.from({ length: 104 }, (_, index) => ({
        ...files[0],
        id: `filler-${index}`,
        filename: `史料-${index}.txt`,
        revision_id: `revision-filler-${index}`,
        current_extraction_id: `extraction-filler-${index}`,
      }))
    : [];
  const targetFile = {
    ...files[0],
    id: "target-file",
    filename: "第105份资料.txt",
    revision_id: "revision-target",
    current_extraction_id: "extraction-target",
  };
  const targetPart = {
    ...parts[0],
    id: "part-target",
    extraction_id: "extraction-target",
    file_revision_id: "revision-target",
    text_content: "第105份资料原文。",
  };
  const allParts = options.manySources ? [...parts, targetPart] : parts;
  let sourceFiles = [
    ...(options.manySources ? [...filler, targetFile] : files),
    {
      ...files[0],
      id: "bad-file",
      revision_id: "bad",
      status: "failed",
      filename: "损坏文件.docx",
    },
  ];
  const writes: { path: string; body: Record<string, unknown> }[] = [];
  const requests: string[] = [];
  const attach = vi.fn<(selection: StudioAttachment) => void>();
  const citations = parts.map((part, i) => ({
    id: "cite-" + i,
    source_fragment_id: part.id,
    file_revision_id: part.file_revision_id,
    claim_key: "root",
    locator: part.locator,
    locator_override: null,
    source_available: true,
    quoted_text: part.text_content,
    filename: files[i].filename,
    file_version: 1,
    extraction_method: part.extraction_method,
    extraction_schema_version: 2,
  }));
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://local.test");
      const path = url.pathname;
      requests.push(`${init?.method ?? "GET"} ${url.pathname}${url.search}`);
      if (path.endsWith("/auth/csrf")) return json({ csrf_token: "test" });
      if (path.endsWith("/files")) {
        const limit = Number(url.searchParams.get("limit") ?? 50);
        const offset = Number(url.searchParams.get("offset") ?? 0);
        return json(sourceFiles.slice(offset, offset + limit));
      }
      const singleFile = path.match(/\/files\/([^/]+)$/);
      if (singleFile) {
        const item = sourceFiles.find((entry) => entry.id === decodeURIComponent(singleFile[1]));
        return item ? json(item) : Promise.resolve(new Response("{}", { status: 404 }));
      }
      const fragment = allParts.find((part) =>
        path.endsWith(`/extractions/${part.extraction_id}/fragments`),
      );
      if (fragment) return json({ items: [fragment], total: 1, limit: 8, offset: 0 });
      if (init?.method === "POST") {
        writes.push({ path, body: JSON.parse(String(init.body)) });
        if (path.endsWith("/research-results")) {
          created = true;
          return json({ result_id: result, revision_id: revision });
        }
        return json({ revision_id: "manually-saved-candidate" });
      }
      if (path.endsWith("/research-results"))
        return json({
          items: created
            ? [
                {
                  id: result,
                  current_revision_id: revision,
                  kind: "summary",
                  version: 1,
                  current: { summary: "综合对照" },
                  project_id: project,
                  archived_at: null,
                },
              ]
            : [],
          total: created ? 1 : 0,
        });
      if (path.endsWith("/research-revisions/" + revision))
        return json({
          id: revision,
          result_id: result,
          number: 1,
          content_hash: hash,
          verification: "unverified",
          origin: "user",
          body: { schema_version: 1, text: draft },
          citations,
        });
      if (path.endsWith("/director/threads"))
        return json({
          id: "thread",
          scope_type: "project",
          scope_entity_id: project,
        });
      if (path.endsWith("/threads/thread"))
        return json({
          messages: [
            {
              id: "other",
              role: "assistant",
              research_ref: { ...pinned, revision_id: "old" },
              content: "旧建议不得出现。",
            },
            {
              id: "other-hash",
              role: "assistant",
              research_ref: { ...pinned, content_hash: "wrong" },
              content: "正文身份不符。",
            },
            { id: "usr", role: "user", research_ref: pinned, content: "不是导演建议。" },
            { id: "matching", role: "assistant", research_ref: pinned, content: suggestion },
          ],
          offset: 0,
          limit: 20,
          has_previous: false,
        });
      return json({ items: [], total: 0 });
    }),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <UiProvider>
      <QueryClientProvider client={client}>
        <AttachToProjectDirector.Provider value={attach}>
          <ResearchPanel projectId={project} source={options.source} />
        </AttachToProjectDirector.Provider>
      </QueryClientProvider>
    </UiProvider>,
  );
  return {
    writes,
    attach,
    requests,
    replaceExtraction: () => {
      sourceFiles = sourceFiles.map((file) =>
        file.id === "alpha1" ? { ...file, current_extraction_id: "new-extraction" } : file,
      );
    },
  };
}

async function chooseTwoMaterials() {
  const creation = within(screen.getByLabelText("新建研究条目"));
  fireEvent.change(creation.getByLabelText("内容"), { target: { value: draft } });
  fireEvent.click(creation.getByRole("button", { name: "从资料添加引文" }));
  const picker = await creation.findByRole("combobox", { name: "选择引文资料" });
  for (const file of files) {
    await selectValue(picker, file.revision_id);
    fireEvent.click(await creation.findByRole("button", { name: "选用第 1 段" }));
  }
  expect(creation.getByText(/已选 2 份资料，2 条引文/)).toBeVisible();
  expect(creation.getByText(/资料 alpha1.*第 1 行/)).toBeVisible();
  expect(creation.getByText(/资料 beta22.*第 2 行/)).toBeVisible();
  return creation;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

it("saves distinct multi-file quotes and only brings the same-version director suggestion back as a draft", async () => {
  const { writes, attach } = setup();
  const creation = await chooseTwoMaterials();
  expect(writes).toHaveLength(0);
  fireEvent.click(creation.getByRole("button", { name: "保存研究条目" }));
  const ask = await screen.findByRole("button", { name: "请导演综合这条研究" });
  expect(writes[0].body).toMatchObject({
    kind: "summary",
    verification: "unverified",
    body: { text: draft },
    citations: parts.map((part) => ({
      source_fragment_id: part.id,
      file_revision_id: part.file_revision_id,
      claim_key: "root",
      quoted_text: part.text_content,
    })),
  });
  fireEvent.click(ask);
  expect(attach).toHaveBeenCalledOnce();
  expect(attach.mock.calls[0][0]).toMatchObject({ research_ref: pinned, body: { text: draft } });
  expect(JSON.stringify(attach.mock.calls[0][0])).not.toContain(parts[0].text_content);
  expect(writes).toHaveLength(1);

  fireEvent.click(screen.getByRole("button", { name: "取回导演建议" }));
  expect(await screen.findByText(suggestion)).toBeVisible();
  expect(screen.queryByText("旧建议不得出现。")).not.toBeInTheDocument();
  expect(screen.queryByText("正文身份不符。")).not.toBeInTheDocument();
  expect(screen.queryByText("不是导演建议。")).not.toBeInTheDocument();
  const correction = screen.getByLabelText("修正内容");
  fireEvent.change(correction, { target: { value: "先保留我的人工草稿。" } });
  expect(screen.getByRole("button", { name: "带入修正草稿" })).toBeDisabled();
  fireEvent.change(correction, { target: { value: "" } });
  fireEvent.click(screen.getByRole("button", { name: "带入修正草稿" }));
  expect(correction).toHaveValue(suggestion);
  expect(writes).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: "保存修正为新版本" }));
  await waitFor(() => expect(writes).toHaveLength(2));
  expect(writes[1].body).toMatchObject({
    expected_version: 1,
    base_revision_id: revision,
    body: { text: suggestion },
    verification: "unverified",
    citations: parts.map((part) => ({
      source_fragment_id: part.id,
      file_revision_id: part.file_revision_id,
      quoted_text: part.text_content,
    })),
  });
});

it("checks current extraction identities again and keeps the unsaved draft after a change", async () => {
  const { writes, replaceExtraction } = setup();
  const creation = await chooseTwoMaterials();
  replaceExtraction();
  fireEvent.click(creation.getByRole("button", { name: "保存研究条目" }));
  await screen.findByText("有资料的原件或解析版本已变化。原稿已保留，请移除旧引文后重新选择。");
  expect(creation.getByLabelText("内容")).toHaveValue(draft);
  expect(writes).toHaveLength(0);
});

it("keeps a linked citation selectable beyond the first source page and revalidates only chosen files", async () => {
  const { writes, requests } = setup({
    manySources: true,
    source: {
      revision: "revision-target",
      extraction: "extraction-target",
      fragment: "part-target",
      offset: 0,
    },
  });
  const creation = within(screen.getByLabelText("新建研究条目"));
  expect(await creation.findByText("第105份资料原文。")).toBeVisible();
  expect(creation.queryByText("资料页所选原文已不可用或版本有变。")).not.toBeInTheDocument();
  expect(requests.some((entry) => entry.includes("/files?limit=100&offset=50"))).toBe(true);

  fireEvent.change(creation.getByLabelText("内容"), { target: { value: draft } });
  fireEvent.click(creation.getByRole("button", { name: "保存研究条目" }));
  await waitFor(() => expect(writes).toHaveLength(1));
  expect(writes[0].body).toMatchObject({
    citations: [{ source_fragment_id: "part-target", file_revision_id: "revision-target" }],
  });
  const fileReads = requests.filter((entry) =>
    entry.startsWith("GET /api/v1/projects/p-cultural/files/"),
  );
  expect(fileReads).toEqual(["GET /api/v1/projects/p-cultural/files/target-file"]);
});
