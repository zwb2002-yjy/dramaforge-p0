import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { ProjectModelSourceSummary } from "../../src/components/provider/ProjectModelSourceSummary";
import {
  getEffectiveBindings,
  getExecutionModelPreflight,
  listModelSlots,
  listProjectProviderBindings,
} from "../../src/features/model-controls/api";
import { queryKeys } from "../../src/lib/queryKeys";

vi.mock("../../src/features/model-controls/api", () => ({
  getEffectiveBindings: vi.fn(),
  getExecutionModelPreflight: vi.fn(),
  listModelSlots: vi.fn(),
  listProjectProviderBindings: vi.fn(),
}));
beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(getExecutionModelPreflight).mockRejectedValue(new Error("offline fixture"));
  vi.mocked(listModelSlots).mockResolvedValue([
    {
      id: "planning.brief",
      display_name: "策划",
      description: "",
      capabilities: ["text.generate"],
      p0_scope: true,
    },
    {
      id: "planning.storyboard",
      display_name: "分镜规划",
      description: "",
      capabilities: ["text.generate"],
      p0_scope: true,
    },
  ]);
  vi.mocked(getEffectiveBindings).mockResolvedValue([
    {
      slot: "planning.brief",
      capability: "text.generate",
      model_id: "litellm/fixture/chat-v2",
      source: "workspace_profile",
      profile_id: "profile",
      profile_version: 4,
      native_options: {},
    },
  ]);
  vi.mocked(listProjectProviderBindings).mockResolvedValue([]);
});
function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <ProjectModelSourceSummary projectId="project" projectName="当前作品" />
    </QueryClientProvider>,
  );
  return client;
}
it("names the returned model and source while labelling omitted slots unknown, not unconfigured or ready", async () => {
  mount();
  const image = await screen.findByTestId("model-source-planning.brief");
  expect(image).toHaveTextContent("litellm/fixture/chat-v2");
  expect(image).toHaveTextContent("工作空间默认方案 · 方案 v4");
  expect(screen.getByTestId("model-source-planning.storyboard")).toHaveTextContent("未确认");
  expect(screen.getByText(/部分环节未返回解析结果/)).toBeInTheDocument();
  expect(screen.getByText(/实际使用模型以生产任务记录为准/)).toBeInTheDocument();
});
it("does not present a saved lower-priority provider binding as the effective selected model", async () => {
  vi.mocked(listProjectProviderBindings).mockResolvedValue([
    {
      id: "saved-binding",
      project_id: "project",
      purpose: "keyframe",
      model_binding_id: "old-model-binding",
      selection_strategy: "explicit_binding",
      model_id: "different-model",
      provider_type: "fixture",
      display_name: "Different Model",
      model_binding_enabled: false,
    },
  ]);
  mount();
  expect(await screen.findByText("different-model")).toBeInTheDocument();
  expect(screen.getByTestId("model-source-planning.brief")).not.toHaveTextContent(
    "different-model",
  );
  expect(screen.getByRole("heading", { name: "历史项目绑定" })).toBeInTheDocument();
  expect(screen.getByText(/绑定已停用/)).toBeInTheDocument();
});
it("hides stale effective rows when a background refresh fails", async () => {
  const client = mount();
  await screen.findByTestId("model-source-planning.brief");
  vi.mocked(getEffectiveBindings).mockRejectedValue(new Error("offline"));
  await act(async () => {
    await client.invalidateQueries({ queryKey: queryKeys.model.effectiveBindings("project") });
  });
  expect(await screen.findByText(/方案解析预览读取失败/)).toBeInTheDocument();
  expect(screen.queryByTestId("model-source-planning.brief")).not.toBeInTheDocument();
});
it("does not silently fill omitted results or substitute failed provider-binding reads with an empty list", async () => {
  vi.mocked(getEffectiveBindings).mockResolvedValue([]);
  vi.mocked(listProjectProviderBindings).mockRejectedValue(new Error("offline"));
  mount();
  await waitFor(() =>
    expect(screen.getByTestId("model-source-planning.brief")).toHaveTextContent("未确认"),
  );
  expect(screen.getByText(/项目供应商绑定读取失败/)).toBeInTheDocument();
  expect(screen.queryByText(/此项目尚未保存供应商绑定/)).not.toBeInTheDocument();
});
