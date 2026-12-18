import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { UiProvider } from "../../src/components/ui";
import { ResearchPanel } from "../../src/features/research/ResearchPanel";
import { selectValue } from "./selectValue";

const project = "private-project";
const left = "left-research";
const right = "right-research";

function json(data: unknown) {
  return Promise.resolve(
    new Response(JSON.stringify(data), {
      headers: { "Content-Type": "application/json" },
    }),
  );
}

afterEach(() => vi.unstubAllGlobals());

it.each([
  {
    kind: "person",
    label: "人物",
    name: "林川",
    decide: "different",
    summary: "人工对照：不同身份，两个条目分别保留。",
    originals: ["县志：北村林川是木匠。", "访谈：南村林川经营药铺。"],
  },
  {
    kind: "place",
    label: "地点",
    name: "白石桥",
    decide: "unknown",
    summary: "人工对照：身份待确认，不合并条目。",
    originals: ["地方志中的东河白石桥。", "水程簿中的西河白石桥，年代未详。"],
  },
])(
  "compares same-name $kind records from fixed originals, and saves an explicit decision only",
  async ({ kind, label, name, decide, summary, originals }) => {
    const writes: { url: string; body: Record<string, unknown> }[] = [];
    let saved = false;
    const citations = originals.map((original, index) => ({
      id: `cite-${index}`,
      file_revision_id: `file-rev-${index}`,
      source_fragment_id: `source-fragment-${index}`,
      source_available: true,
      claim_key: "root",
      quoted_text: original,
      filename: `原件${index + 1}.txt`,
      file_version: 1,
      locator: { kind: "paragraph", paragraph_start: index, paragraph_end: index + 1 },
      extraction_schema_version: 2,
    }));
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), "http://localhost").pathname;
        if (url.endsWith("/auth/csrf")) return json({ csrf_token: "test" });
        if (url.endsWith("/research-results"))
          return json({
            items: [left, right].map((resultId, index) => ({
              id: resultId,
              project_id: project,
              kind,
              version: saved && index === 0 ? 3 : 2,
              current_revision_id: saved && index === 0 ? "saved" : `version-${index}`,
              current: { summary: name },
              archived_at: null,
            })),
            total: 2,
          });
        if (url.endsWith("/research-revisions/saved"))
          return json({
            id: "saved",
            result_id: left,
            number: 2,
            verification: "unverified",
            origin: "user",
            body: writes[0].body.body,
            citations: citations.map((citation, index) => ({
              ...citation,
              id: `review-cite-${index}`,
              claim_key: "identity",
            })),
          });
        const index = ["version-0", "version-1"].findIndex((id) =>
          url.endsWith(`/research-revisions/${id}`),
        );
        if (index >= 0)
          return json({
            id: `version-${index}`,
            number: 1,
            result_id: [left, right][index],
            verification: "unverified",
            origin: "user",
            body: { display_name: name },
            citations: [citations[index]],
          });
        if (init?.method === "POST") {
          writes.push({ url, body: JSON.parse(String(init.body)) });
          saved = true;
          return json({ revision_id: "saved" });
        }
        if (url.endsWith("/files")) return json([]);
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

    fireEvent.click(await screen.findByRole("button", { name: `对照同名${label}` }));
    const compare = within(await screen.findByLabelText(`同名${label}对照`));
    await selectValue(compare.getByRole("combobox", { name: `另一条${label}记录` }), right);
    const first = within(await compare.findByLabelText("第一条记录"));
    const second = within(await compare.findByLabelText("第二条记录"));
    expect(first.getByText(originals[0])).toBeVisible();
    expect(second.getByText(originals[1])).toBeVisible();
    expect(first.getByText(/原件1.txt/)).toBeVisible();
    expect(second.getByText(/原件2.txt/)).toBeVisible();

    const save = compare.getByRole("button", { name: "保存判断为新版本" });
    expect(save).toBeDisabled();
    await selectValue(first.getByRole("combobox", { name: "第一份原文依据" }), "cite-0");
    await selectValue(second.getByRole("combobox", { name: "第二份原文依据" }), "cite-1");
    expect(save).toBeDisabled();
    await selectValue(compare.getByRole("combobox", { name: "人工判断" }), decide);
    expect(writes).toHaveLength(0);
    fireEvent.click(save);
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0].url).toContain(`/research-results/${left}/revisions`);
    expect(writes[0].body).toMatchObject({
      expected_version: 2,
      base_revision_id: "version-0",
      verification: "user_asserted",
      body: {
        identity_review: {
          decision: decide,
          evidence: [
            { revision_id: "version-0", citation_id: "cite-0" },
            { revision_id: "version-1", citation_id: "cite-1" },
          ],
        },
      },
    });
    expect(await screen.findByText(summary)).toBeVisible();
    expect(screen.getByText("已保存同名对照，两个条目仍各自保留。")).toBeVisible();
    expect(writes).toHaveLength(1);
  },
);
