import { selectValue } from "./selectValue";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { CreateProjectForm } from "../../src/features/project/CreateProjectForm";
import type { WorkspaceRead } from "../../src/features/access/api";

const workspace: WorkspaceRead = {
  id: "workspace-1",
  name: "创作空间",
  owner_user_id: "owner-1",
  created_at: "2026-09-17T00:00:00Z",
  updated_at: "2026-09-17T00:00:00Z",
  version: 1,
};
function setup() {
  const writes: unknown[] = [];
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    if (String(input).endsWith("/auth/csrf"))
      return new Response(JSON.stringify({ csrf_token: "test" }));
    if (init?.method === "POST") writes.push(JSON.parse(String(init.body)));
    return new Response(JSON.stringify({ id: "project-new" }));
  });
  const props = {
    open: true,
    workspaceId: workspace.id,
    workspaces: [workspace],
    onWorkspaceChange: vi.fn(),
    onCancel: vi.fn(),
    onCreated: vi.fn(),
  };
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const view = render(
    <QueryClientProvider client={client}>
      <CreateProjectForm {...props} />
    </QueryClientProvider>,
  );
  return {
    writes,
    props,
    rerender: (open: boolean) =>
      view.rerender(
        <QueryClientProvider client={client}>
          <CreateProjectForm {...props} open={open} />
        </QueryClientProvider>,
      ),
  };
}
afterEach(() => vi.restoreAllMocks());

it("requires an explicit work type without creating an implicit default", async () => {
  const { writes, props } = setup();
  fireEvent.click(screen.getByRole("button", { name: "创建并进入工作台" }));
  await waitFor(() =>
    expect(screen.getByRole("combobox", { name: "作品类型" })).toHaveAttribute(
      "aria-invalid",
      "true",
    ),
  );
  expect(writes).toEqual([]);
  expect(props.onCreated).not.toHaveBeenCalled();
});

it("creates with explicit defaults only after submission and trims the project name", async () => {
  const { writes, props } = setup();
  expect(screen.getByLabelText("项目名")).toHaveFocus();
  fireEvent.change(screen.getByLabelText("项目名"), { target: { value: "  雨夜  " } });
  await selectValue(screen.getByRole("combobox", { name: "作品类型" }), "single_comic");
  expect(writes).toEqual([]);
  fireEvent.click(screen.getByRole("button", { name: "创建并进入工作台" }));
  await waitFor(() => expect(props.onCreated).toHaveBeenCalledWith("project-new"));
  expect(writes).toEqual([
    {
      workspace_id: workspace.id,
      name: "雨夜",
      work_type: "single_comic",
      creative_goal: "",
      audience: "",
      planned_duration_seconds: null,
      planned_episode_count: null,
      aspect_ratio: "9:16",
    },
  ]);
});

it("preserves the draft on cancel/reopen and prevents whitespace-only submissions", async () => {
  const { writes, rerender } = setup();
  fireEvent.change(screen.getByLabelText("项目名"), { target: { value: "保留的草稿" } });
  rerender(false);
  expect(screen.queryByRole("textbox", { name: "项目名" })).not.toBeInTheDocument();
  rerender(true);
  expect(screen.getByLabelText("项目名")).toHaveValue("保留的草稿");
  fireEvent.change(screen.getByLabelText("项目名"), { target: { value: "   " } });
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "创建并进入工作台" })).toBeDisabled(),
  );
  expect(writes).toEqual([]);
});

it("shows goals and audience first and saves optional formatting choices", async () => {
  const { writes, props } = setup();
  await selectValue(screen.getByRole("combobox", { name: "作品类型" }), "single_comic");
  fireEvent.change(screen.getByRole("textbox", { name: "想做什么" }), {
    target: { value: "介绍灯会" },
  });
  fireEvent.change(screen.getByRole("textbox", { name: "给谁看" }), {
    target: { value: "本地学生" },
  });
  expect(screen.queryByRole("combobox", { name: "画幅" })).not.toBeInTheDocument();
  expect(screen.queryByRole("combobox", { name: "创作起点" })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "作品规格与风格（可选）" }));
  await selectValue(screen.getByRole("combobox", { name: "画幅" }), "16:9");
  fireEvent.change(screen.getByRole("textbox", { name: "目标总时长" }), {
    target: { value: "45" },
  });
  fireEvent.click(screen.getByRole("button", { name: "创建并进入工作台" }));
  await waitFor(() => expect(props.onCreated).toHaveBeenCalled());
  expect(writes[0]).toMatchObject({
    creative_goal: "介绍灯会",
    audience: "本地学生",
    aspect_ratio: "16:9",
    planned_duration_seconds: "45",
  });
});
