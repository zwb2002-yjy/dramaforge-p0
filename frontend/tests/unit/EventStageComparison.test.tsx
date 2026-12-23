import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { UiProvider } from "../../src/components/ui";
import { ResearchPanel } from "../../src/features/research/ResearchPanel";
import { selectValue } from "./selectValue";

const project = "private-project";
const quotes = ["地方志：旧桥初建于1886年。", "碑文：旧桥复建于1930年。"];
const time = { label: "", precision: "year", start: "1886", end: null };
const timeReview = { stage: "first_build", choice: "first", year: "1886" };

function json(data: unknown) {
  return Promise.resolve(
    new Response(JSON.stringify(data), {
      headers: { "Content-Type": "application/json" },
    }),
  );
}

afterEach(() => vi.unstubAllGlobals());

it.each([
  ["different", "different", "人工对照：不同事件阶段。"],
  ["unsure", "unknown", "人工对照：事件阶段待确认。"],
])(
  "records a stage judgment %s separately from the accepted year",
  async (relation, decision, text) => {
    const writes: { url: string; body: Record<string, unknown> }[] = [];
    const sources = quotes.map((quote, index) => ({
      id: `original-${index}`,
      file_revision_id: `source-${index}`,
      source_fragment_id: `fragment-${index}`,
      source_available: true,
      claim_key: "root",
      quoted_text: quote,
      filename: `可靠记载${index}.txt`,
      file_version: 1,
      extraction_schema_version: 2,
      extraction_method: "native_text",
      locator: { kind: "paragraph", paragraph_start: index, paragraph_end: index + 1 },
    }));
    const original = { description: "旧桥始建经过", time_review: timeReview, time };
    const revisions = [original, { description: "旧桥复建经过" }].map((body, index) => ({
      id: `current-${index}`,
      result_id: `event-${index}`,
      origin: "user",
      number: 2,
      verification: "user_asserted",
      citations: [sources[index]],
      body,
    }));
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const path = new URL(String(input), "http://localhost").pathname;
        if (path.endsWith("/auth/csrf")) return json({ csrf_token: "test" });
        if (path.endsWith("/research-results"))
          return json({
            items: revisions.map(({ result_id, id, body }, index) => ({
              id: result_id,
              kind: "event",
              archived_at: null,
              project_id: project,
              version: index === 0 && writes.length ? 4 : 3,
              current_revision_id: index === 0 && writes.length ? "saved-stage" : id,
              current: { summary: body.description },
            })),
            total: 2,
          });
        if (path.endsWith("/research-revisions/saved-stage"))
          return json({
            ...revisions[0],
            id: "saved-stage",
            number: 3,
            body: writes[0].body.body,
            citations: [
              sources[0],
              ...sources.map((cite, index) => ({
                ...cite,
                id: `stage-${index}`,
                claim_key: "event_stage",
                source_available: index === 0,
              })),
            ],
          });
        if (path.endsWith("/research-revisions/current-0")) return json(revisions[0]);
        if (path.endsWith("/research-revisions/current-1")) return json(revisions[1]);
        if (path.endsWith("/research-results/event-0/revisions") && init?.method === "POST") {
          writes.push({ url: path, body: JSON.parse(String(init.body)) });
          return json({ revision_id: "saved-stage" });
        }
        if (path.endsWith("/files")) return json([]);
        return json({ items: [], total: 0 });
      }),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <UiProvider>
        <QueryClientProvider client={client}>
          <ResearchPanel projectId={project} />
        </QueryClientProvider>
      </UiProvider>,
    );

    fireEvent.click(await screen.findByRole("button", { name: "对照事件年代" }));
    const compare = within(await screen.findByLabelText("事件年代对照"));
    await selectValue(compare.getByRole("combobox", { name: "另一条事件研究" }), "event-1");
    expect(await compare.findByText(quotes[1])).toBeVisible();
    await selectValue(compare.getByRole("combobox", { name: "这两条说法的关系" }), relation);
    const save = compare.getByRole("button", { name: "保存阶段对照为新版本" });
    expect(save).toBeDisabled();
    await selectValue(compare.getByRole("combobox", { name: "第一条引文" }), "original-0");
    await selectValue(compare.getByRole("combobox", { name: "第二条引文" }), "original-1");
    // Changing an evidence selection clears the relation; saving always takes a new explicit choice.
    await selectValue(compare.getByRole("combobox", { name: "这两条说法的关系" }), relation);
    expect(compare.queryByRole("button", { name: "保存年代判断为新版本" })).not.toBeInTheDocument();
    const correction = screen.getByRole("textbox", { name: "修正内容" });
    fireEvent.change(correction, { target: { value: "尚未保存的另一项正文修正" } });
    expect(compare.getByRole("button", { name: "保存阶段对照为新版本" })).toBeDisabled();
    fireEvent.change(correction, { target: { value: "" } });
    expect(writes).toHaveLength(0);
    fireEvent.click(compare.getByRole("button", { name: "保存阶段对照为新版本" }));
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0].body).toMatchObject({
      expected_version: 3,
      base_revision_id: "current-0",
      verification: "user_asserted",
      citations: [],
      body: {
        ...original,
        event_stage_review: {
          decision,
          evidence: [
            { revision_id: "current-0", citation_id: "original-0" },
            { revision_id: "current-1", citation_id: "original-1" },
          ],
        },
      },
    });
    const note = within(await screen.findByRole("region", { name: "事件阶段对照记录" }));
    expect(note.getByText(text)).toBeVisible();
    expect(screen.getByText(/人工选择：1886 年/)).toBeVisible();
    expect(note.getByText("原文已不可用")).toBeVisible();
    expect(note.queryByText(quotes[1])).not.toBeInTheDocument();
    expect(note.getAllByRole("link", { name: "下载引用版本的原件" })).toHaveLength(1);
    expect(writes).toHaveLength(1);
  },
);
