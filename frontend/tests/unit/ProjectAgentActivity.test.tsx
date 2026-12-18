import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ProjectAgentActivity } from "../../src/features/director/ProjectAgentActivity";
import { listDirectorAgentActivity } from "../../src/features/director/api";

vi.mock("../../src/features/director/api", () => ({
  listDirectorAgentActivity: vi.fn(),
}));

const activity = (tools: Record<string, unknown>[]) => ({
  turn_id: "turn-1",
  offset: 0,
  limit: 20,
  tools,
});

function renderActivity() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <ProjectAgentActivity projectId="project-1" turnId="turn-1" />
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByText("本轮工作记录"));
}

afterEach(() => {
  vi.mocked(listDirectorAgentActivity).mockReset();
});

describe("ProjectAgentActivity", () => {
  it("shows latency, failure code, observed version count and result hash", async () => {
    vi.mocked(listDirectorAgentActivity).mockResolvedValue(
      activity([
        {
          call_id: "call-1",
          name: "shots_list",
          status: "completed",
          ok: true,
          latency_ms: 412,
          observed_versions: { "shot:a": 1, "scene:b": 2 },
          result_hash: "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789",
        },
        {
          call_id: "call-2",
          name: "shot_get",
          status: "completed",
          ok: false,
          error: { code: "ToolPermissionDenied", message: "Resource is unavailable." },
          latency_ms: 4980,
          observed_versions: { "shot:a": 1 },
          result_hash: "1234567890abcdef1234567890abcdef1234567890abcdef1234567890abcdef",
        },
      ]),
    );
    renderActivity();
    const items = await screen.findAllByRole("listitem");
    expect(items).toHaveLength(2);
    expect(items[0]).toHaveTextContent(
      "查看镜头 · 已完成 · 412 ms · 2 个对象版本 · 回执 abcdef01",
    );
    expect(items[1]).toHaveTextContent(
      "读取镜头 · 操作未完成 · 4980 ms · ToolPermissionDenied · 1 个对象版本 · 回执 12345678",
    );
    expect(within(items[1]).getByText("ToolPermissionDenied")).toHaveAttribute(
      "title",
      "Resource is unavailable.",
    );
  });

  it("keeps the plain label when optional trace fields are missing or malformed", async () => {
    vi.mocked(listDirectorAgentActivity).mockResolvedValue(
      activity([
        { call_id: "call-3", name: "project_get", status: "completed", ok: true },
        {
          call_id: "call-4",
          name: "assets_list",
          status: "failed",
          ok: false,
          error: "not-an-object",
          latency_ms: "slow",
          observed_versions: [],
          result_hash: "short",
        },
      ]),
    );
    renderActivity();
    await waitFor(() => expect(screen.getAllByRole("listitem")).toHaveLength(2));
    const items = screen.getAllByRole("listitem");
    expect(items[0]).toHaveTextContent("读取项目 · 已完成");
    expect(items[0]).not.toHaveTextContent("ms");
    expect(items[0]).not.toHaveTextContent("回执");
    expect(items[1]).toHaveTextContent("查看项目素材 · 失败");
    expect(items[1]).not.toHaveTextContent("ms");
    expect(items[1]).not.toHaveTextContent("回执");
  });
});
