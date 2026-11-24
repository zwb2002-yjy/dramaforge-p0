import { expectSelectValue, selectValue } from "./selectValue";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ModelProfileSettings } from "../../src/components/provider/ModelProfileSettings";
import { ApiError } from "../../src/lib/api";
import {
  getEffectiveBindings,
  getMediaConfig,
  reviewMediaConfig,
  listWorkspaceModelBindings,
  putMediaConfig,
  getProjectModelProfile,
  listModelSlots,
  listModels,
  putProjectModelProfile,
} from "../../src/features/model-controls/api";

vi.mock("../../src/features/model-controls/api", async (original) => ({
  ...(await original<typeof import("../../src/features/model-controls/api")>()),
  getEffectiveBindings: vi.fn(),
  getMediaConfig: vi.fn(),
  reviewMediaConfig: vi.fn(),
  listWorkspaceModelBindings: vi.fn(),
  putMediaConfig: vi.fn(),
  getProjectModelProfile: vi.fn(),
  listModelSlots: vi.fn(),
  listModels: vi.fn(),
  putProjectModelProfile: vi.fn(),
}));
afterEach(() => vi.clearAllMocks());
beforeEach(() => {
  vi.mocked(listModelSlots).mockResolvedValue([
    {
      id: "planning.brief",
      display_name: "策划",
      capabilities: ["text.generate"],
      p0_scope: true,
    },
  ] as never);
  vi.mocked(listModels).mockResolvedValue([
    {
      id: "text-a",
      display_name: "文本 A",
      capabilities: ["text.generate"],
      configured: true,
      available: true,
      source: "workspace",
    },
  ] as never);
  vi.mocked(getEffectiveBindings).mockResolvedValue([]);
  vi.mocked(getMediaConfig).mockResolvedValue({
    media_config_version: 2,
    image_model_binding_id: null,
    video_model_binding_id: null,
    voice_model_binding_id: "voice-1",
    voice_options: { voice_id: "narrator" },
  });
  vi.mocked(reviewMediaConfig).mockResolvedValue({
    media_config_version: 2,
    review_fingerprint: "b".repeat(64),
    conflicts: [],
  });
  vi.mocked(listWorkspaceModelBindings).mockResolvedValue([
    {
      id: "voice-1",
      model_id: "speech",
      connection_name: "Studio",
      purpose: "voice",
      media_type: "voice",
      enabled: true,
      voice_ids: ["narrator"],
    },
  ]);
  vi.mocked(getProjectModelProfile).mockResolvedValue({
    id: "profile-1",
    version: 1,
    bindings: { "planning.script": { model_id: "text-a", enabled: true, native_options: {} } },
  } as never);
  vi.mocked(putProjectModelProfile).mockResolvedValue({
    id: "profile-1",
    version: 2,
    bindings: {},
  } as never);
});
function show() {
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <ModelProfileSettings projectId="project-1" workspaceId="workspace-1" />
    </QueryClientProvider>,
  );
}
it("uses the project media binding for voice and preserves other active text slots on save", async () => {
  show();
  await screen.findByTestId("model-picker-planning.brief");
  expect(screen.queryByTestId("model-picker-audio.tts")).not.toBeInTheDocument();
  await waitFor(() =>
    expectSelectValue(screen.getByRole("combobox", { name: "语音默认" }), "voice-1"),
  );
  fireEvent.click(screen.getByRole("button", { name: "按环节配置" }));
  expect(screen.queryByTestId("model-picker-audio.tts")).not.toBeInTheDocument();
  expect(putProjectModelProfile).not.toHaveBeenCalled();
  await selectValue(screen.getByTestId("model-picker-planning.brief"), "text-a");
  fireEvent.click(screen.getByRole("button", { name: "保存高级模式" }));
  await waitFor(() =>
    expect(putProjectModelProfile).toHaveBeenCalledWith("project-1", {
      bindings: {
        "planning.script": { model_id: "text-a", enabled: true, native_options: {} },
        "planning.brief": { model_id: "text-a", enabled: true },
      },
    }),
  );
  expect(putMediaConfig).not.toHaveBeenCalled();
});

it("clears an explicit model override when the user chooses the default scheme", async () => {
  show();
  const picker = await screen.findByTestId("model-picker-planning.brief");
  await waitFor(() => expectSelectValue(picker, "text-a"));
  await selectValue(picker, "");
  fireEvent.click(screen.getByRole("button", { name: "保存模型选择" }));
  await waitFor(() =>
    expect(putProjectModelProfile).toHaveBeenCalledWith("project-1", { bindings: {} }),
  );
});
it("does not turn a failed profile read into inheritance or an enabled destructive save", async () => {
  vi.mocked(getProjectModelProfile).mockRejectedValue(new ApiError("offline", 503, "unavailable"));
  show();
  expect(await screen.findByRole("alert")).toHaveTextContent("读取失败");
  expect(screen.getByRole("button", { name: "保存模型选择" })).toBeDisabled();
  expect(screen.queryByText(/当前跟随默认方案/)).not.toBeInTheDocument();
});

it("blocks a media write after a failed read until the project's saved voice is recovered", async () => {
  vi.mocked(getMediaConfig).mockRejectedValueOnce(new ApiError("offline", 503, "unavailable"));
  show();
  await screen.findByText("无法读取项目媒体配置，请重新读取后再保存。");
  const save = screen.getByRole("button", { name: "保存媒体默认" });
  expect(save).toBeDisabled();
  fireEvent.click(save);
  expect(putMediaConfig).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "重新读取媒体配置" }));
  await waitFor(() =>
    expectSelectValue(screen.getByRole("combobox", { name: "语音默认" }), "voice-1"),
  );
  expect(save).toBeEnabled();
  expect(putMediaConfig).not.toHaveBeenCalled();
});

it("shows inherited configuration as inheritance, not as an explicit project override", async () => {
  vi.mocked(getProjectModelProfile).mockResolvedValue({
    id: "profile-1",
    version: 1,
    bindings: {},
  } as never);
  vi.mocked(getEffectiveBindings).mockResolvedValue([
    { slot: "planning.brief", model_id: "text-a" },
  ] as never);
  show();
  const picker = await screen.findByTestId("model-picker-planning.brief");
  await waitFor(() => expect(screen.getByRole("button", { name: "保存模型选择" })).toBeEnabled());
  expectSelectValue(picker, "");
  expect(putProjectModelProfile).not.toHaveBeenCalled();
});
