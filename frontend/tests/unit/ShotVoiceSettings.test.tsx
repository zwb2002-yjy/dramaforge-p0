import { sliderValue } from "./sliderValue";
import { findSelectOption, expectSelectValue, getSelectOption, selectValue } from "./selectValue";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { renderWithRouter as render } from "./renderWithRouter";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ShotVoiceSettings } from "../../src/features/shots/ShotVoiceSettings";
import { queryKeys } from "../../src/lib/queryKeys";
import {
  fetchVoiceOptions,
  type ShotVoiceSettings as VoiceSettings,
  type VoiceOptionsRead,
} from "../../src/features/shots/api";

const OPTIONS: VoiceOptionsRead = {
  status: "configured",
  binding_id: "binding-voice",
  model_id: "voice-model",
  provider_type: "agnes",
  default_voice: "catalog-woman",
  notice: "联网神经配音·Edge（非官方服务，无SLA）；仅读取配置，尚未验证服务可用性。",
  voices: [
    { id: "catalog-woman", label: "目录女声", locale: "zh-CN" },
    { id: "catalog-man", label: "目录男声", locale: "zh-CN" },
  ],
};

function json(body: unknown, status = 200) {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    }),
  );
}

function renderSettings(initial: VoiceSettings = { voice_id: null, rate_percent: 0 }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const changed = vi.fn();
  function Harness() {
    const [value, setValue] = useState(initial);
    return (
      <ShotVoiceSettings
        projectId="project-1"
        value={value}
        onChange={(next) => {
          changed(next);
          setValue(next);
        }}
      />
    );
  }
  render(
    <QueryClientProvider client={client}>
      <Harness />
    </QueryClientProvider>,
  );
  return { changed, client };
}

afterEach(() => vi.restoreAllMocks());

describe("ShotVoiceSettings", () => {
  it("reads the server catalog without probing and only changes the local draft", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(() => json(OPTIONS));
    const { changed } = renderSettings();
    expect(screen.getByRole("status")).toHaveTextContent("正在读取音色配置");
    expect(
      await findSelectOption(screen.getByLabelText("配音音色"), "目录男声 · zh-CN"),
    ).toBeInTheDocument();
    expect(screen.getByText(OPTIONS.notice!)).toBeInTheDocument();
    expectSelectValue(screen.getByLabelText("配音音色"), "");
    expect(
      getSelectOption(screen.getByLabelText("配音音色"), "沿用项目默认音色（目录女声）"),
    ).toBeInTheDocument();
    expect(changed).not.toHaveBeenCalled();

    await selectValue(screen.getByLabelText("配音音色"), "voice:catalog-man");
    expect(changed).toHaveBeenLastCalledWith({ voice_id: "catalog-man", rate_percent: 0 });
    for (const rate of [-30, 0, 30]) {
      sliderValue(screen.getByLabelText("配音语速"), rate);
      expect(changed).toHaveBeenLastCalledWith({ voice_id: "catalog-man", rate_percent: rate });
    }
    expect(screen.getByLabelText("配音语速")).toHaveAttribute("aria-valuemin", "-30");
    expect(screen.getByLabelText("配音语速")).toHaveAttribute("aria-valuemax", "30");
    fireEvent.keyDown(screen.getByLabelText("配音语速"), { key: "ArrowLeft", keyCode: 37 });
    expect(changed).toHaveBeenLastCalledWith({ voice_id: "catalog-man", rate_percent: 29 });
    fireEvent.keyDown(screen.getByLabelText("配音语速"), { key: "ArrowRight", keyCode: 39 });
    await selectValue(screen.getByLabelText("配音音色"), "");
    expect(changed).toHaveBeenLastCalledWith({ voice_id: null, rate_percent: 30 });
    expect(screen.queryByRole("button", { name: /生成|试听/ })).not.toBeInTheDocument();
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(fetch.mock.calls[0][0]).toBe("/api/v1/projects/project-1/voice-options");
    expect(fetch.mock.calls[0][1]).toMatchObject({ credentials: "include" });
    expect(fetch.mock.calls.every(([, init]) => !init?.method || init.method === "GET")).toBe(true);
  });

  it("keeps an unknown saved voice through catalog load and speed changes", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(() => json(OPTIONS));
    const { changed } = renderSettings({ voice_id: "retired-voice", rate_percent: -10 });
    expectSelectValue(screen.getByLabelText("配音音色"), "voice:retired-voice");
    expect(await screen.findByRole("alert")).toHaveTextContent("不会静默切换到默认音色");
    expect(
      getSelectOption(screen.getByLabelText("配音音色"), /未在当前目录中的音色.*retired-voice/),
    ).toBeInTheDocument();
    expect(changed).not.toHaveBeenCalled();
    sliderValue(screen.getByLabelText("配音语速"), 12);
    expect(changed).toHaveBeenLastCalledWith({ voice_id: "retired-voice", rate_percent: 12 });
  });

  it("does not replace a saved selection on a read failure and retries only the GET", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockRejectedValue(new Error("offline"));
    const { changed } = renderSettings({ voice_id: "saved-voice", rate_percent: 8 });
    expect(await screen.findByRole("alert")).toHaveTextContent("当前音色和语速已保留");
    expectSelectValue(screen.getByLabelText("配音音色"), "voice:saved-voice");
    expect(screen.getByLabelText("配音音色")).toBeDisabled();
    expect(screen.getByLabelText("配音语速")).toHaveAttribute("aria-valuenow", "8");
    expect(changed).not.toHaveBeenCalled();
    expect(fetch).toHaveBeenCalledTimes(1);
    fetch.mockImplementation(() => json(OPTIONS));
    fireEvent.click(screen.getByRole("button", { name: "重新读取音色" }));
    await findSelectOption(screen.getByLabelText("配音音色"), "目录男声 · zh-CN");
    expect(fetch).toHaveBeenCalledTimes(2);
    expectSelectValue(screen.getByLabelText("配音音色"), "voice:saved-voice");
    expect(changed).not.toHaveBeenCalled();
    expect(
      fetch.mock.calls.every(
        ([url, init]) => String(url).endsWith("/voice-options") && !init?.method,
      ),
    ).toBe(true);
  });

  it("does not present stale configuration as current after a failed refresh", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(() => json(OPTIONS));
    const { client, changed } = renderSettings({ voice_id: "catalog-man", rate_percent: 0 });
    await findSelectOption(screen.getByLabelText("配音音色"), "目录男声 · zh-CN");
    fetch.mockRejectedValue(new Error("offline"));
    await act(async () => {
      await client.invalidateQueries({ queryKey: queryKeys.shot.voiceOptions("project-1") });
    });
    await waitFor(() => expect(screen.getByLabelText("配音音色")).toBeDisabled());
    expect(screen.queryByText(OPTIONS.notice!)).not.toBeInTheDocument();
    expectSelectValue(screen.getByLabelText("配音音色"), "voice:catalog-man");
    expect(changed).not.toHaveBeenCalled();
  });

  it.each(["unavailable", "missing"] as const)(
    "shows %s configuration without changing saved settings",
    async (status) => {
      const notice =
        status === "missing"
          ? "项目未配置语音模型；请在项目设置中选择语音模型后再生成配音。"
          : "本地配置说明：尚未连接或验证服务。";
      vi.spyOn(globalThis, "fetch").mockImplementation(() =>
        json({
          ...OPTIONS,
          status,
          notice,
        }),
      );
      const { changed } = renderSettings({ voice_id: "catalog-man", rate_percent: 5 });
      expect(await screen.findByText(notice)).toBeInTheDocument();
      expect(screen.getByRole("link", { name: "配置项目语音模型" })).toHaveAttribute(
        "href",
        "/projects/project-1?settings=models&settingsProject=true&settingsFocus=voice",
      );
      expect(
        screen.getByText(
          status === "unavailable" ? /已保存的语音模型当前不可用/ : /项目未配置语音模型/,
        ),
      ).toBeInTheDocument();
      expect(changed).not.toHaveBeenCalled();
    },
  );

  it("rejects a malformed catalog instead of claiming the voice list is empty", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(() => json({}));
    renderSettings();
    expect(await screen.findByRole("alert")).toHaveTextContent("音色目录读取失败");
    expect(screen.queryByText(/当前配置未提供可选音色/)).not.toBeInTheDocument();
  });

  it("URL-encodes the project and passes cancellation to the shared GET client", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(() => json(OPTIONS));
    const signal = new AbortController().signal;
    await expect(fetchVoiceOptions("project/one", signal)).resolves.toEqual(OPTIONS);
    expect(fetch.mock.calls[0][0]).toBe("/api/v1/projects/project%2Fone/voice-options");
    expect(fetch.mock.calls[0][1]?.signal).toBe(signal);
  });
});
