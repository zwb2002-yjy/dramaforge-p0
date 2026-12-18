import { expectSelectValue, selectValue } from "./selectValue";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ModelProfileSettings } from "../../src/components/provider/ModelProfileSettings";
import { ApiError } from "../../src/lib/api";
import {
  getProjectModelProfile,
  listModelSlots,
  listModels,
  listWorkspaceModelBindings,
  putProjectModelProfile,
  type ProjectProfileRead,
} from "../../src/features/model-controls/api";

vi.mock("../../src/features/model-controls/api", async (original) => ({
  ...(await original<typeof import("../../src/features/model-controls/api")>()),
  listWorkspaceModelBindings: vi.fn(),
  getProjectModelProfile: vi.fn(),
  listModelSlots: vi.fn(),
  listModels: vi.fn(),
  putProjectModelProfile: vi.fn(),
}));

const profile: ProjectProfileRead = {
  id: "profile-1",
  project_id: "project-1",
  workspace_id: "workspace-1",
  version: 1,
  initialized: true,
  migration_state: "ready",
  media: {
    image: null,
    video: null,
    voice: {
      model_binding_id: "voice-1",
      display_name: "Speech",
      connection_display_name: "Studio",
      status: "configured",
      options: { voice_id: "narrator" },
    },
  },
  bindings: {
    "planning.script": {
      slot: "planning.script",
      model_id: "text-a",
      enabled: true,
      native_options: {},
      provider_id: "litellm",
      display_name: "文本 A",
      configured: true,
    },
  },
};

afterEach(() => vi.clearAllMocks());
beforeEach(() => {
  vi.mocked(listModelSlots).mockResolvedValue([
    {
      id: "planning.brief",
      display_name: "策划",
      description: "",
      capabilities: ["text.generate"],
      p0_scope: true,
    },
    {
      id: "planning.script",
      display_name: "剧本",
      description: "",
      capabilities: ["text.generate"],
      p0_scope: true,
    },
  ]);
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
  vi.mocked(getProjectModelProfile).mockResolvedValue(profile);
  vi.mocked(putProjectModelProfile).mockResolvedValue({ ...profile, version: 2 });
});

function show() {
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <ModelProfileSettings projectId="project-1" />
    </QueryClientProvider>,
  );
}

it("shows media first and edits only language slots in the optional language section", async () => {
  show();
  expectSelectValue(await screen.findByRole("combobox", { name: "语音默认" }), "voice-1");
  expectSelectValue(await screen.findByRole("combobox", { name: "默认音色" }), "narrator");
  expect(screen.getAllByRole("combobox")).toHaveLength(4);
  expect(putProjectModelProfile).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "语言模型" }));
  const brief = await screen.findByRole("combobox", { name: "策划" });
  expectSelectValue(brief, "");
  await selectValue(brief, "text-a");
  fireEvent.click(screen.getByRole("button", { name: "保存语言模型" }));
  await waitFor(() =>
    expect(putProjectModelProfile).toHaveBeenCalledWith("project-1", {
      expected_version: 1,
      bindings: {
        "planning.script": { model_id: "text-a", enabled: true, native_options: {} },
        "planning.brief": { model_id: "text-a", enabled: true },
      },
    }),
  );
});

it("clears an explicit planning choice without touching project media", async () => {
  show();
  fireEvent.click(await screen.findByRole("button", { name: "语言模型" }));
  const script = await screen.findByRole("combobox", { name: "剧本" });
  expectSelectValue(script, "text-a");
  await selectValue(script, "");
  fireEvent.click(screen.getByRole("button", { name: "保存语言模型" }));
  await waitFor(() =>
    expect(putProjectModelProfile).toHaveBeenCalledWith("project-1", {
      expected_version: 1,
      bindings: {},
    }),
  );
});

it("retries failed configuration reads and preserves the saved voice", async () => {
  vi.mocked(getProjectModelProfile).mockRejectedValueOnce(
    new ApiError("offline", 503, "unavailable"),
  );
  show();
  expect(await screen.findByRole("alert")).toHaveTextContent("无法读取项目模型配置");
  expect(screen.queryByRole("button", { name: "保存媒体默认" })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "重新读取" }));
  expectSelectValue(await screen.findByRole("combobox", { name: "语音默认" }), "voice-1");
  expect(screen.getByRole("button", { name: "保存媒体默认" })).toBeDisabled();
  expect(putProjectModelProfile).not.toHaveBeenCalled();
});
