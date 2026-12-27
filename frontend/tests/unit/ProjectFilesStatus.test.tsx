import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { UiProvider } from "../../src/components/ui";
import { ProjectFilesPanel } from "../../src/features/project-files/ProjectFilesPanel";

const project = "project";
const id = "source";
const revisionId = "source-v2";
const root = `/api/v1/projects/${project}`;

function openReader({
  failure,
  coverage,
}: {
  failure?: string;
  coverage?: Record<string, unknown>;
}) {
  const file = {
    id,
    filename: failure ? "年代.csv" : "县志.pdf",
    version: 3,
    content_version: 2,
    revision_id: revisionId,
    current_extraction_id: coverage ? "parsed-extraction" : null,
    attempt: 1,
    byte_size: 150,
    content_hash: "a".repeat(64),
    status: failure ? "failed" : "parsed",
    error_code: failure ?? null,
    source_available: true,
  };
  const extraction = coverage
    ? {
        id: file.current_extraction_id,
        file_revision_id: revisionId,
        parser_key: "poppler-pdftotext-v1",
        extraction_schema_version: 2,
        attempt: 1,
        coverage,
      }
    : null;
  const request = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input), "http://local.test").pathname;
    let value: unknown;
    if (init?.method && init.method !== "GET") throw new Error(`Unexpected write to ${path}`);
    if (path === `${root}/files/${id}`) value = file;
    else if (path === `${root}/source-capabilities`) {
      value = {
        profile_revision: "b".repeat(64),
        components: { pdf_text: true, pdf_ocr: false },
        formats: [],
        auto_analysis: { enabled: false },
      };
    } else if (path === `${root}/file-revisions/${revisionId}`) {
      value = { source: file, source_available: true, extraction };
    } else if (path === `${root}/extractions/parsed-extraction/fragments` && extraction) {
      value = {
        total: 1,
        next_offset: null,
        items: [
          {
            id: "frag",
            extraction_id: "parsed-extraction",
            file_revision_id: revisionId,
            text_content: "第一个可读页面的文字。",
            locator: { kind: "page_region", page_start: 0, page_end: 1 },
            extraction_schema_version: 2,
            extraction_method: "native_text",
            processor_ref: "pdftotext",
            source_available: true,
            limitations: [],
          },
        ],
      };
    } else throw new Error(`Unexpected request to ${path}`);
    return Promise.resolve(
      new Response(JSON.stringify(value), { headers: { "Content-Type": "application/json" } }),
    );
  });
  vi.stubGlobal("fetch", request);
  render(
    <UiProvider>
      <QueryClientProvider
        client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      >
        <ProjectFilesPanel projectId={project} fileId={id} onResearch={vi.fn()} />
      </QueryClientProvider>
    </UiProvider>,
  );
  return request;
}

afterEach(() => vi.unstubAllGlobals());

it.each([
  ["source_table_invalid", "这份表格无法读取。请用表格软件打开并另存后重新上传。"],
  ["future_unknown_failure", "未能确定原因。请核对原件；仍无法解析时，请联系管理员。"],
])("explains %s on the chosen original without making an automatic retry", async (code, hint) => {
  const request = openReader({ failure: code });
  const reader = within(await screen.findByRole("region", { name: "解析结果" }));
  expect(await reader.findByText(`解析失败：${hint}原件仍保留。`)).toBeVisible();
  expect(reader.queryByText(new RegExp(code))).toBeNull();
  expect(reader.getByRole("link", { name: "下载此版本原件" })).toHaveAttribute(
    "href",
    expect.stringContaining(`${root}/file-revisions/${revisionId}/original`),
  );
  await screen.findByText("本机当前不可用的处理功能：PDF 扫描页文字识别。");
  expect(await reader.findByRole("button", { name: "重试解析" })).toBeEnabled();
  expect(request.mock.calls.every(([, init]) => !init?.method || init.method === "GET")).toBe(true);
});

it.each([
  { complete: true, omittedPages: [], notice: null },
  { complete: false, omittedPages: [2, 4], notice: "第 2、4 页" },
  { complete: false, omittedPages: undefined, notice: "有 2 页" },
])(
  "keeps actual PDF text and its page when scan OCR is unavailable ($notice)",
  async ({ complete, omittedPages, notice }) => {
    openReader({
      coverage: {
        complete,
        units_total: complete ? 1 : 4,
        omitted_units: complete ? 0 : 2,
        omitted_reasons: complete ? [] : ["page_without_text_layer"],
        omitted_page_numbers: omittedPages,
      },
    });
    const reader = within(await screen.findByRole("region", { name: "解析结果" }));
    const part = within(await reader.findByTestId("source-fragment"));
    expect(part.getByText("第 1 页")).toBeVisible();
    expect(part.getByText("第一个可读页面的文字。")).toBeVisible();
    expect(reader.getByText(complete ? /覆盖.*完整/u : /覆盖.*部分/u)).toBeVisible();
    expect(reader.getByText("已完成本地解析")).toBeVisible();
    expect(await screen.findByText("本机当前不可用的处理功能：PDF 扫描页文字识别。")).toBeVisible();
    if (notice === null) {
      expect(reader.queryByText(/没有读到文字/u)).toBeNull();
    } else {
      expect(
        reader.getByText(`${notice}没有读到文字，已读取的文字仍保留。请核对原件。`),
      ).toBeVisible();
      expect(reader.getByText(/本机当前无法识别 PDF 扫描页上的文字/u)).toBeVisible();
    }
    expect(reader.queryByText(/相应格式当前不可识别|page_without_text_layer/u)).toBeNull();
  },
);
