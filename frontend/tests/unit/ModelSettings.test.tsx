import { expectSelectValue, selectValue } from "./selectValue";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState, type ReactElement } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AddProviderDialog } from "../../src/components/provider/AddProviderDialog";
import { GatewayModelEditor } from "../../src/components/provider/GatewayModelEditor";
import { useWorkspaceTextModel } from "../../src/components/provider/useWorkspaceTextModel";
import { ProviderList } from "../../src/components/provider/ProviderList";
import { ProviderDetails } from "../../src/components/provider/ProviderDetails";
import { queryKeys } from "../../src/lib/queryKeys";
import type {
  GatewayModelWrite,
  ProviderConnectionRead,
  ProviderPluginRead,
} from "../../src/features/model-controls/api";

const WS = "11111111-1111-4111-8111-111111111111";
const CONN = "22222222-2222-4222-8222-222222222222";

function json(body: unknown, status = 200) {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    }),
  );
}

function contract(
  id: string,
  model_id: string,
  media_type: "image" | "video",
  display_name: string,
): ProviderPluginRead["models"][number] {
  return {
    catalog_entry_id: id,
    capability_manifest_hash: "h".repeat(64),
    model_id,
    display_name,
    media_type,
    model_revision: "2026-01-01",
    lifecycle: "active",
    implementation_status: "contract_tested",
    catalog_source: "official_static",
    capabilities: [],
    option_schema: {},
    capability_summary: {} as ProviderPluginRead["models"][number]["capability_summary"],
  } as ProviderPluginRead["models"][number];
}

const MEDIA_PLUGIN: ProviderPluginRead = {
  manual_model_ids: false,
  provider_type: "volcengine",
  protocol_profile: "ark_cn_v1",
  display_name: "火山方舟",
  default_base_url: "https://ark.example.test",
  kind: "media",
  implemented: true,
  paid_capabilities: ["image_t2i"],
  capabilities: ["auth_models"],
  model_list_path: "/models",
  models: [
    contract("c-image", "seedream-4", "image", "Seedream 4"),
    contract("c-video", "seedance-2", "video", "Seedance 2"),
  ],
};

const COMPAT_PLUGIN: ProviderPluginRead = {
  ...MEDIA_PLUGIN,
  provider_type: "openai_compatible_media",
  protocol_profile: "openai_media_v1",
  display_name: "OpenAI 兼容图像 / 视频",
  models: [contract("c-generic", "@contract/openai-video-v1", "video", "OpenAI 视频协议")],
};

const TEXT_PLUGIN: ProviderPluginRead = {
  ...MEDIA_PLUGIN,
  provider_type: "litellm",
  protocol_profile: "openai_chat_v1",
  display_name: "LiteLLM / OpenAI 兼容文本服务",
  default_base_url: "http://litellm:4000",
  kind: "text",
  models: [],
};

function connection(overrides: Record<string, unknown> = {}) {
  return {
    id: CONN,
    workspace_id: WS,
    provider_type: "volcengine",
    display_name: "火山方舟",
    base_url: "https://ark.example.test",
    protocol_profile: "ark_cn_v1",
    auth_mode: "bearer" as const,
    enabled: true,
    credential_configured: true,
    credential_key_version: "v1",
    verification_status: "unverified",
    verified_at: null,
    connection_revision_id: "revision-1",
    ...overrides,
  };
}

function gatewayConnection(
  contractProfile: GatewayModelWrite["contract_profile"],
): ProviderConnectionRead {
  return {
    ...connection(),
    provider_type: "litellm",
    protocol_profile: "openai_chat_v1",
    display_name: "文本服务",
    base_url: "http://litellm:4000",
    verification_status: "gateway_registered",
    gateway_ref: {
      deployment_id: "00000000-0000-4000-8000-000000000001",
      workspace_id: WS,
      connection_id: CONN,
      remote_model_id: "physical-chat",
      alias: "df-00000000000040008000000000000001",
      config_hash: "a".repeat(64),
      key_revision: 1,
      request_id: "00000000-0000-4000-8000-000000000002",
      request_fingerprint: "b".repeat(64),
      state: "ready",
      operation: "create",
      contract_profile: contractProfile,
      parallel_calls: false,
      error_code: null,
    },
  };
}

const STRICT_CONTEXT_BUDGET: NonNullable<GatewayModelWrite["context_budget"]> = {
  mode: "strict",
  counter_profile: "vllm_chat_render_text_v1",
  counter_version: "vllm-0.24.0:ee0da84ab9e04ac7610e28580af62c365e898389",
  context_window_tokens: 32768,
  max_input_tokens: 24576,
  max_output_tokens: 8192,
  reserved_output_tokens: 4096,
  tokenizer_config_hash: "c".repeat(64),
  deployment_evidence_ref: "受控部署版本 deployment-20261202",
};

function probe(status: "passed" | "failed", ids: string[], http_status = 200) {
  return {
    probe_id: "p1",
    capability: "auth_models",
    status,
    evidence_level: "account_verified",
    http_status,
    provider_request_id: null,
    reference_artifact_id: null,
    model_binding_id: null,
    remote_query_kind: null,
    request_fingerprint: "f".repeat(64),
    tested_at: "2026-10-07T00:00:00Z",
    error_code: status === "failed" ? "AUTH_REJECTED" : null,
    discovered_model_ids: ids,
    connection_revision_id: "revision-1",
  };
}

function wrap(ui: ReactElement) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
}

type Call = { method: string; url: string; body: unknown };

function mockApi(handler: (call: Call) => Promise<Response> | undefined) {
  const calls: Call[] = [];
  vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
    const url = String(input);
    const call = {
      method: init?.method ?? "GET",
      url,
      body: init?.body ? JSON.parse(String(init.body)) : undefined,
    };
    calls.push(call);
    if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf" });
    return handler(call) ?? json([]);
  });
  return calls;
}

async function connectWith(plugins: ProviderPluginRead[], key = "sk-test") {
  wrap(<AddProviderDialog workspaceId={WS} plugins={plugins} onClose={() => undefined} />);
  const dialog = await screen.findByRole("dialog", { name: "添加供应商" });
  await waitFor(() => expect(dialog).toBeVisible());
  await waitFor(() => expect(dialog).toBeVisible());
  fireEvent.change(within(dialog).getByLabelText("API Key"), { target: { value: key } });
  fireEvent.click(within(dialog).getByRole("button", { name: "连接并读取模型" }));
  return dialog;
}

describe("AddProviderDialog", () => {
  afterEach(() => vi.restoreAllMocks());

  it("selects an implemented protocol and saves no-key manual models under one contract", async () => {
    const images = {
      ...COMPAT_PLUGIN,
      protocol_profile: "openai_images_v2",
      display_name: "同步 Images",
      auth_modes: ["bearer", "none"],
      manual_model_ids: true,
      models: [contract("c-images", "@contract/images-fixture", "image", "单张方图")],
    };
    const calls = mockApi(({ method, url }) => {
      if (method === "POST" && url.endsWith("/provider-connections"))
        return json(
          connection({
            provider_type: "openai_compatible_media",
            protocol_profile: images.protocol_profile,
            auth_mode: "none",
            credential_configured: false,
            credential_key_version: null,
          }),
          201,
        );
      if (method === "POST" && url.endsWith("/model-bindings")) return json({ id: url }, 201);
      return undefined;
    });
    wrap(
      <AddProviderDialog
        workspaceId={WS}
        custom
        plugins={[COMPAT_PLUGIN, images]}
        onClose={() => undefined}
      />,
    );
    const dialog = await screen.findByRole("dialog");
    await selectValue(
      within(dialog).getByLabelText("调用协议"),
      "openai_compatible_media/openai_images_v2",
    );
    fireEvent.change(within(dialog).getByLabelText("服务地址"), {
      target: { value: "https://images.test/v1" },
    });
    await selectValue(within(dialog).getByLabelText("认证方式"), "none");
    expect(within(dialog).queryByLabelText("API Key")).toBeNull();
    fireEvent.click(within(dialog).getByRole("button", { name: "保存并手填模型" }));
    const picker = await screen.findByTestId("provider-model-picker");
    for (const id of ["model-alpha", "model-beta"]) {
      fireEvent.change(within(picker).getByLabelText("手填模型 ID"), { target: { value: id } });
      fireEvent.click(within(picker).getByRole("button", { name: "加入模型列表" }));
      await selectValue(within(picker).getByLabelText(`${id} 调用方式`), "c-images");
      fireEvent.click(within(picker).getByRole("checkbox", { name: `使用 ${id}` }));
    }
    fireEvent.click(screen.getByRole("button", { name: "添加 2 个模型" }));
    await waitFor(() =>
      expect(calls.filter((call) => call.url.endsWith("/model-bindings"))).toHaveLength(2),
    );
    const created = calls.filter(
      (call) => call.url.endsWith("/provider-connections") && call.method === "POST",
    );
    expect(created).toHaveLength(1);
    expect(created[0].body).toMatchObject({
      auth_mode: "none",
      protocol_profile: "openai_images_v2",
    });
    expect(created[0].body).not.toHaveProperty("api_key");
    expect(calls.filter((call) => call.url.endsWith("/probes"))).toHaveLength(0);
    const bindings = calls.filter((call) => call.url.endsWith("/model-bindings"));
    expect(bindings.map((call) => call.body)).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ model_id: "model-alpha", capability_contract_id: "c-images" }),
        expect.objectContaining({ model_id: "model-beta", capability_contract_id: "c-images" }),
      ]),
    );
  });

  it("blocks duplicate connection creation after an uncertain save response", async () => {
    const calls = mockApi(({ method, url }) => {
      if (method === "POST" && url.endsWith("/provider-connections"))
        return Promise.reject(new TypeError("connection reset after save"));
      return undefined;
    });
    const dialog = await connectWith([MEDIA_PLUGIN]);
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("连接保存结果未知");
    const submit = within(dialog).getByRole("button", { name: "连接并读取模型" });
    expect(submit).toBeDisabled();
    fireEvent.click(submit);
    expect(
      calls.filter((call) => call.url.endsWith("/provider-connections") && call.method === "POST"),
    ).toHaveLength(1);
  });

  it("adds a local service as custom without a vendor category selector", async () => {
    mockApi(() => undefined);
    wrap(
      <AddProviderDialog
        workspaceId={WS}
        custom
        plugins={[COMPAT_PLUGIN]}
        onClose={() => undefined}
      />,
    );
    const dialog = await screen.findByRole("dialog");
    await waitFor(() => expect(dialog).toBeVisible());
    await waitFor(() => expect(dialog).toBeVisible());
    expect(within(dialog).queryByRole("navigation")).toBeNull();
    expect(within(dialog).getByLabelText("连接名称")).toHaveValue("");
    expect(within(dialog).getByLabelText("服务地址")).toHaveValue("");
    fireEvent.change(within(dialog).getByLabelText("连接名称"), { target: { value: "本地部署" } });
    fireEvent.change(within(dialog).getByLabelText("服务地址"), {
      target: { value: "http://172.18.6.80:30020/v1" },
    });
    fireEvent.change(within(dialog).getByLabelText("API Key"), {
      target: { value: "test-local-key" },
    });
    expect(within(dialog).getByRole("button", { name: "连接并读取模型" })).toBeEnabled();
  });

  it("connects, reads the catalog and binds only the ticked exact contracts", async () => {
    const calls = mockApi(({ method, url }) => {
      if (method === "POST" && url.endsWith("/provider-connections"))
        return json(connection(), 201);
      if (method === "POST" && url.endsWith("/probes"))
        return json(probe("passed", ["seedream-4", "seedance-2", "mystery-x"]));
      if (method === "POST" && url.endsWith("/model-bindings"))
        return json({ id: "b1", model_id: "seedream-4" }, 201);
      return undefined;
    });
    await connectWith([MEDIA_PLUGIN]);

    const picker = await screen.findByTestId("provider-model-picker");
    expect(within(picker).getByText("seedream-4")).toBeVisible();
    expect(within(picker).getByText("seedance-2")).toBeVisible();
    // Unknown ids are listed but never bound by name guessing.
    expect(within(picker).getByText("已发现 · 暂未支持执行 1")).toBeInTheDocument();
    fireEvent.click(within(picker).getByRole("checkbox", { name: /seedream-4/ }));
    fireEvent.click(screen.getByRole("button", { name: "添加 1 个模型" }));

    await waitFor(() =>
      expect(calls.filter((call) => call.url.endsWith("/model-bindings"))).toHaveLength(1),
    );
    const create = calls.find(
      (call) => call.method === "POST" && call.url.endsWith("/provider-connections"),
    );
    expect(create?.body).toMatchObject({
      provider_type: "volcengine",
      protocol_profile: "ark_cn_v1",
      display_name: "Seedance",
      base_url: "https://ark.example.test",
      api_key: "sk-test",
    });
    expect(calls.find((call) => call.url.endsWith("/probes"))?.body).toEqual({
      capability: "auth_models",
    });
    expect(calls.find((call) => call.url.endsWith("/model-bindings"))?.body).toMatchObject({
      media_type: "image",
      model_id: "seedream-4",
      purpose: "keyframe",
      capability_contract_id: "c-image",
    });
    // Setup never requests a generation probe.
    expect(calls.some((call) => /image_t2i|video_i2v/.test(JSON.stringify(call.body)))).toBe(false);
  });

  it.each([
    [401, "Key 无效或没有权限"],
    [403, "Key 无效或没有权限"],
    [404, "没有模型目录接口"],
    [503, "暂时不可用"],
  ])("explains a %s catalog failure and keeps the dialog editable", async (status, text) => {
    mockApi(({ method, url }) => {
      if (method === "POST" && url.endsWith("/provider-connections"))
        return json(connection(), 201);
      if (method === "POST" && url.endsWith("/probes")) return json(probe("failed", [], status));
      return undefined;
    });
    const dialog = await connectWith([MEDIA_PLUGIN]);
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(text);
    expect(within(dialog).getByLabelText("API Key")).toHaveAttribute(
      "placeholder",
      "已保存，留空不更换",
    );
  });

  it("reports a network failure without pretending the connection works", async () => {
    mockApi(({ method, url }) => {
      if (method === "POST" && url.endsWith("/provider-connections"))
        return json(connection(), 201);
      if (method === "POST" && url.endsWith("/probes"))
        return Promise.reject(new TypeError("Failed to fetch"));
      return undefined;
    });
    const dialog = await connectWith([MEDIA_PLUGIN]);
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("Failed to fetch");
    expect(within(dialog).getByRole("button", { name: "连接并读取模型" })).toBeEnabled();
  });

  it("offers catalog models when the account returns an empty catalog", async () => {
    mockApi(({ method, url }) => {
      if (method === "POST" && url.endsWith("/provider-connections"))
        return json(connection(), 201);
      if (method === "POST" && url.endsWith("/probes")) return json(probe("passed", []));
      return undefined;
    });
    await connectWith([MEDIA_PLUGIN]);
    const picker = await screen.findByTestId("provider-model-picker");
    expect(within(picker).getAllByRole("checkbox")).toHaveLength(2);
  });

  it("requires an explicit protocol choice before an unknown id can be bound", async () => {
    const calls = mockApi(({ method, url }) => {
      if (method === "POST" && url.endsWith("/provider-connections"))
        return json(connection({ provider_type: "openai_compatible_media" }), 201);
      if (method === "POST" && url.endsWith("/probes")) return json(probe("passed", ["h3-local"]));
      if (method === "POST" && url.endsWith("/model-bindings")) return json({ id: "b1" }, 201);
      return undefined;
    });
    await connectWith([COMPAT_PLUGIN]);
    const picker = await screen.findByTestId("provider-model-picker");
    const check = within(picker).getByRole("checkbox", { name: "使用 h3-local" });
    expect(check).toBeDisabled();
    await selectValue(within(picker).getByLabelText("h3-local 调用方式"), "c-generic");
    fireEvent.click(within(picker).getByRole("checkbox", { name: "使用 h3-local" }));
    fireEvent.click(screen.getByRole("button", { name: "添加 1 个模型" }));
    await waitFor(() =>
      expect(calls.find((call) => call.url.endsWith("/model-bindings"))?.body).toMatchObject({
        media_type: "video",
        model_id: "h3-local",
        purpose: "video",
        capability_contract_id: "c-generic",
      }),
    );
  });

  it("reports partial binding success honestly", async () => {
    let bindingCalls = 0;
    mockApi(({ method, url }) => {
      if (method === "POST" && url.endsWith("/provider-connections"))
        return json(connection(), 201);
      if (method === "POST" && url.endsWith("/probes"))
        return json(probe("passed", ["seedream-4", "seedance-2"]));
      if (method === "POST" && url.endsWith("/model-bindings")) {
        bindingCalls += 1;
        return bindingCalls === 1
          ? json({ id: "b1" }, 201)
          : json({ code: "VALIDATION", message: "合同不可用", details: {} }, 422);
      }
      return undefined;
    });
    await connectWith([MEDIA_PLUGIN]);
    const picker = await screen.findByTestId("provider-model-picker");
    for (const box of within(picker).getAllByRole("checkbox")) fireEvent.click(box);
    fireEvent.click(screen.getByRole("button", { name: "添加 2 个模型" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("已添加 1 个，1 个未添加");
  });

  it.each(["chat_text_v1", "chat_tools_v1"] as const)(
    "saves explicit %s without claiming discovery or generation passed",
    async (contractProfile) => {
      const saved = connection({
        provider_type: "litellm",
        protocol_profile: "openai_chat_v1",
        base_url: "http://litellm:4000",
        verification_status: "gateway_registered",
        gateway_ref: {
          deployment_id: "00000000-0000-4000-8000-000000000001",
          remote_model_id: "physical-chat",
          alias: "df-00000000000040008000000000000001",
          key_revision: 1,
          state: "ready",
          contract_profile: contractProfile,
        },
      });
      const calls = mockApi(({ method, url }) => {
        if (method === "POST" && url.endsWith("/provider-connections/gateway"))
          return json(saved, 201);
        if (url.endsWith("/gateway/configuration"))
          return json({
            base_url: "https://my-text.test/v1",
            model_id: "physical-chat",
            deployment_id: "00000000-0000-4000-8000-000000000001",
            key_revision: 1,
            contract_profile: contractProfile,
          });
        return undefined;
      });
      wrap(
        <AddProviderDialog workspaceId={WS} plugins={[TEXT_PLUGIN]} onClose={() => undefined} />,
      );
      const dialog = await screen.findByRole("dialog", { name: "添加 LLM 配置" });
      await waitFor(() => expect(dialog).toBeVisible());
      await waitFor(() => expect(dialog).toBeVisible());
      expect(within(dialog).getByLabelText("服务地址")).toHaveValue("");
      expectSelectValue(within(dialog).getByLabelText("协作方式"), "chat_text_v1");
      if (contractProfile === "chat_tools_v1") {
        await selectValue(within(dialog).getByLabelText("协作方式"), contractProfile);
      }
      expect(within(dialog).getByText(/不代表已通过真实调用验证/)).toBeVisible();
      fireEvent.change(within(dialog).getByLabelText("服务地址"), {
        target: { value: "https://my-text.test/v1" },
      });
      fireEvent.change(within(dialog).getByLabelText("API Key"), { target: { value: "sk-gw" } });
      fireEvent.change(within(dialog).getByLabelText("真实模型 ID"), {
        target: { value: "physical-chat" },
      });
      fireEvent.click(within(dialog).getByRole("button", { name: "保存 LLM 配置" }));
      expect(await screen.findByText("配置已核验，上游生成尚未验证。")).toBeVisible();
      expect(within(dialog).getByLabelText("API Key")).toHaveValue("");
      expect(calls.some((call) => call.url.endsWith("/model-bindings"))).toBe(false);
      expect(calls.some((call) => call.url.endsWith("/probes"))).toBe(false);
      expect(
        calls.find(
          (call) => call.method === "POST" && call.url.endsWith("/provider-connections/gateway"),
        )?.body,
      ).toMatchObject({
        base_url: "https://my-text.test/v1",
        model_id: "physical-chat",
        contract_profile: contractProfile,
        api_key: "sk-gw",
        parallel_calls: false,
      });
    },
  );
});

describe("GatewayModelEditor", () => {
  afterEach(() => vi.restoreAllMocks());

  it("versions explicit parallel reads and clears the capability for plain text", async () => {
    const saved = gatewayConnection("chat_tools_v1");
    let parallel = false;
    const calls = mockApi(({ method, url, body }) => {
      if (url.endsWith("/gateway/configuration"))
        return json({
          base_url: "https://my-text.test/v1",
          contract_profile: "chat_tools_v1",
          parallel_calls: parallel,
        });
      if (method === "PUT" && url.endsWith("/gateway")) {
        parallel = (body as GatewayModelWrite).parallel_calls;
        return json({
          ...saved,
          connection_revision_id: "revision-2",
          gateway_ref: { ...saved.gateway_ref, parallel_calls: parallel },
        });
      }
      return undefined;
    });
    wrap(<GatewayModelEditor workspaceId={WS} connection={saved} />);
    await waitFor(() =>
      expect(screen.getByLabelText("服务地址")).toHaveValue("https://my-text.test/v1"),
    );
    const control = screen.getByLabelText("并行工具调用");
    expectSelectValue(control, "off");
    await selectValue(control, "supported");
    const save = screen.getByRole("button", { name: "保存 LLM 配置" });
    fireEvent.click(save);
    expect(await screen.findByRole("alert")).toHaveTextContent("需重新填写 Key");
    expect(calls.every(({ method }) => method === "GET")).toBe(true);
    fireEvent.change(screen.getByLabelText("API Key"), { target: { value: "fixture-key" } });
    fireEvent.click(save);
    await screen.findByText("配置已核验，上游生成尚未验证。");
    expect(calls.filter(({ method }) => method !== "GET")).toMatchObject([
      { method: "PUT", body: { parallel_calls: true, contract_profile: "chat_tools_v1" } },
    ]);
    expectSelectValue(screen.getByLabelText("并行工具调用"), "supported");
    await selectValue(screen.getByLabelText("协作方式"), "chat_text_v1");
    expect(screen.queryByLabelText("并行工具调用")).not.toBeInTheDocument();
    await selectValue(screen.getByLabelText("协作方式"), "chat_tools_vision_v1");
    expectSelectValue(screen.getByLabelText("并行工具调用"), "off");
  });

  it.each(["chat_text_v1", "chat_tools_v1"] as const)(
    "preserves saved %s when renaming a connection",
    async (contractProfile) => {
      const saved = gatewayConnection(contractProfile);
      const calls = mockApi(({ method, url }) => {
        if (url.endsWith("/gateway/configuration"))
          return json({ base_url: "https://my-text.test/v1", contract_profile: contractProfile });
        if (method === "PATCH" && url.endsWith(`/provider-connections/${CONN}`))
          return json({ ...saved, display_name: "地方文化文本服务" });
        return undefined;
      });
      wrap(<GatewayModelEditor workspaceId={WS} connection={saved} />);
      const panel = screen.getByRole("region", { name: "LLM 配置" });
      await waitFor(() =>
        expect(within(panel).getByLabelText("服务地址")).toHaveValue("https://my-text.test/v1"),
      );
      expectSelectValue(within(panel).getByLabelText("协作方式"), contractProfile);
      expectSelectValue(within(panel).getByLabelText("模型窗口检查"), "unverified");
      expect(within(panel).getByText(/模型窗口未核验/)).toHaveTextContent(
        "不提供严格 token 窗口保证",
      );
      expect(within(panel).queryByLabelText("上下文窗口（tokens）")).not.toBeInTheDocument();
      expect(calls.every((call) => call.method === "GET")).toBe(true);
      fireEvent.change(within(panel).getByLabelText("连接名称"), {
        target: { value: "地方文化文本服务" },
      });
      fireEvent.click(within(panel).getByRole("button", { name: "保存 LLM 配置" }));
      await screen.findByText("配置已核验，上游生成尚未验证。");
      expect(calls.filter((call) => call.method !== "GET")).toEqual([
        {
          method: "PATCH",
          url: `/api/v1/workspaces/${WS}/provider-connections/${CONN}`,
          body: { display_name: "地方文化文本服务" },
        },
      ]);
      expectSelectValue(within(panel).getByLabelText("协作方式"), contractProfile);
    },
  );

  it("keeps an explicit tools selection and request after a failed configuration change", async () => {
    const saved = gatewayConnection("chat_text_v1");
    let attempts = 0;
    let configured = false;
    const calls = mockApi(({ method, url }) => {
      if (url.endsWith("/gateway/configuration"))
        return json({
          base_url: "https://my-text.test/v1",
          contract_profile: configured ? "chat_tools_v1" : "chat_text_v1",
        });
      if (method === "PUT" && url.endsWith(`/provider-connections/${CONN}/gateway`)) {
        attempts += 1;
        if (attempts === 1)
          return json({ code: "VALIDATION_ERROR", detail: "服务配置未保存" }, 422);
        configured = true;
        return json({
          ...gatewayConnection("chat_tools_v1"),
          connection_revision_id: "revision-2",
        });
      }
      return undefined;
    });
    wrap(<GatewayModelEditor workspaceId={WS} connection={saved} />);
    const panel = screen.getByRole("region", { name: "LLM 配置" });
    await waitFor(() =>
      expect(within(panel).getByLabelText("服务地址")).toHaveValue("https://my-text.test/v1"),
    );
    expectSelectValue(within(panel).getByLabelText("协作方式"), "chat_text_v1");
    await selectValue(within(panel).getByLabelText("协作方式"), "chat_tools_v1");
    fireEvent.click(within(panel).getByRole("button", { name: "保存 LLM 配置" }));
    expect(await within(panel).findByRole("alert")).toHaveTextContent("需重新填写 Key");
    expect(attempts).toBe(0);
    fireEvent.change(within(panel).getByLabelText("API Key"), { target: { value: "fixture-key" } });
    fireEvent.click(within(panel).getByRole("button", { name: "保存 LLM 配置" }));
    await waitFor(() =>
      expect(within(panel).getByRole("alert")).toHaveTextContent("服务配置未保存"),
    );
    expect(attempts).toBe(1);
    expectSelectValue(within(panel).getByLabelText("协作方式"), "chat_tools_v1");
    expect(within(panel).getByLabelText("API Key")).toHaveValue("fixture-key");
    fireEvent.click(within(panel).getByRole("button", { name: "保存 LLM 配置" }));
    await screen.findByText("配置已核验，上游生成尚未验证。");
    const writes = calls.filter((call) => call.method === "PUT" && call.url.endsWith("/gateway"));
    expect(writes).toHaveLength(2);
    expect(writes[0].body).toEqual(writes[1].body);
    expect(writes[1].body).toMatchObject({
      request_id: expect.stringMatching(/^[0-9a-f-]{36}$/),
      display_name: "文本服务",
      base_url: "https://my-text.test/v1",
      model_id: "physical-chat",
      api_key: "fixture-key",
      contract_profile: "chat_tools_v1",
    });
    expectSelectValue(within(panel).getByLabelText("协作方式"), "chat_tools_v1");
    expect(within(panel).getByLabelText("API Key")).toHaveValue("");
    expect(calls.some((call) => call.url.endsWith("/gateway/credential"))).toBe(false);
    expect(calls.some((call) => call.url.endsWith("/probes"))).toBe(false);
  });

  it("saves an explicit strict budget as a new configuration and preserves a failed request", async () => {
    const saved = gatewayConnection("chat_tools_v1");
    let attempts = 0;
    let configured = false;
    const strictSaved = {
      ...saved,
      connection_revision_id: "revision-2",
      gateway_ref: { ...saved.gateway_ref!, context_budget: STRICT_CONTEXT_BUDGET },
    };
    const calls = mockApi(({ method, url }) => {
      if (url.endsWith("/gateway/configuration"))
        return json({
          base_url: "https://controlled-vllm.test/v1",
          contract_profile: "chat_tools_v1",
          ...(configured && { context_budget: STRICT_CONTEXT_BUDGET }),
        });
      if (method === "PUT" && url.endsWith(`/provider-connections/${CONN}/gateway`)) {
        attempts += 1;
        if (attempts === 1) return json({ code: "VALIDATION_ERROR", detail: "配置未保存" }, 422);
        configured = true;
        return json(strictSaved);
      }
      if (method === "PATCH" && url.endsWith(`/provider-connections/${CONN}`))
        return json({ ...strictSaved, display_name: "已登记的文本服务" });
      return undefined;
    });
    wrap(<GatewayModelEditor workspaceId={WS} connection={saved} />);
    const panel = screen.getByRole("region", { name: "LLM 配置" });
    await waitFor(() =>
      expect(within(panel).getByLabelText("服务地址")).toHaveValue(
        "https://controlled-vllm.test/v1",
      ),
    );
    await selectValue(within(panel).getByLabelText("模型窗口检查"), "strict");
    expect(within(panel).getByLabelText("输出预留（tokens）")).toHaveValue(4096);
    expect(within(panel).getByText(/暂不接受图片/)).toHaveTextContent(
      "填写或保存此配置不表示已通过运行核验",
    );
    fireEvent.click(within(panel).getByRole("button", { name: "保存 LLM 配置" }));
    expect(await within(panel).findByRole("alert")).toHaveTextContent("正整数 token 上限");
    expect(attempts).toBe(0);
    for (const [label, value] of [
      ["上下文窗口（tokens）", "32768"],
      ["输入上限（tokens，可选）", "24576"],
      ["最大输出（tokens）", "8192"],
      ["分词器配置 SHA-256", "c".repeat(64)],
      ["受控部署核验依据", "受控部署版本 deployment-20261202"],
    ])
      fireEvent.change(within(panel).getByLabelText(label), { target: { value } });
    fireEvent.click(within(panel).getByRole("button", { name: "保存 LLM 配置" }));
    await waitFor(() =>
      expect(within(panel).getByRole("alert")).toHaveTextContent("需重新填写 Key"),
    );
    expect(attempts).toBe(0);
    fireEvent.change(within(panel).getByLabelText("API Key"), {
      target: { value: "fixture-key" },
    });
    fireEvent.click(within(panel).getByRole("button", { name: "保存 LLM 配置" }));
    await waitFor(() => expect(within(panel).getByRole("alert")).toHaveTextContent("配置未保存"));
    expectSelectValue(within(panel).getByLabelText("模型窗口检查"), "strict");
    expect(within(panel).getByLabelText("上下文窗口（tokens）")).toHaveValue(32768);
    expect(within(panel).getByLabelText("API Key")).toHaveValue("fixture-key");
    fireEvent.click(within(panel).getByRole("button", { name: "保存 LLM 配置" }));
    await within(panel).findByText("配置已核验，上游生成尚未验证。");
    const writes = calls.filter((call) => call.method === "PUT" && call.url.endsWith("/gateway"));
    expect(writes).toHaveLength(2);
    expect(writes[0].body).toEqual(writes[1].body);
    expect(writes[1].body).toMatchObject({
      context_budget: STRICT_CONTEXT_BUDGET,
      contract_profile: "chat_tools_v1",
      base_url: "https://controlled-vllm.test/v1",
      api_key: "fixture-key",
    });
    expect(within(panel).getByLabelText("API Key")).toHaveValue("");
    fireEvent.change(within(panel).getByLabelText("连接名称"), {
      target: { value: "已登记的文本服务" },
    });
    fireEvent.click(within(panel).getByRole("button", { name: "保存 LLM 配置" }));
    await waitFor(() => expect(calls.some((call) => call.method === "PATCH")).toBe(true));
    expect(attempts).toBe(2);
    expect(calls.some((call) => /probes|completions|tokenize/.test(call.url))).toBe(false);
  });

  it("saves a declared window on the selected model without strict deployment fields", async () => {
    const connection = gatewayConnection("chat_tools_v1");
    const calls = mockApi(({ method, url }) => {
      if (url.endsWith("/gateway/configuration"))
        return json({ base_url: "https://my-text.test/v1", contract_profile: "chat_tools_v1" });
      if (method === "PUT" && url.endsWith(`/provider-connections/${CONN}/gateway`))
        return json({
          ...connection,
          gateway_ref: {
            ...connection.gateway_ref!,
            context_budget: { mode: "unverified", context_window_tokens: 131072 },
          },
        });
      return undefined;
    });
    wrap(<GatewayModelEditor workspaceId={WS} connection={connection} />);
    const panel = screen.getByRole("region", { name: "LLM 配置" });
    await waitFor(() =>
      expect(within(panel).getByLabelText("服务地址")).toHaveValue("https://my-text.test/v1"),
    );
    await selectValue(within(panel).getByLabelText("模型窗口检查"), "declared");
    expect(within(panel).queryByLabelText("受控部署核验依据")).toBeNull();
    fireEvent.change(within(panel).getByLabelText("上下文窗口（tokens）"), {
      target: { value: "131072" },
    });
    fireEvent.change(within(panel).getByLabelText("API Key"), { target: { value: "fixture-key" } });
    fireEvent.click(within(panel).getByRole("button", { name: "保存 LLM 配置" }));
    await within(panel).findByText("配置已核验，上游生成尚未验证。");
    const writes = calls.filter((call) => call.method === "PUT" && call.url.endsWith("/gateway"));
    expect(writes).toHaveLength(1);
    expect(writes[0].body).toMatchObject({
      model_id: connection.gateway_ref!.remote_model_id,
      context_budget: { mode: "unverified", context_window_tokens: 131072, counter_profile: null },
    });
    expectSelectValue(within(panel).getByLabelText("模型窗口检查"), "declared");
  });

  it("keeps an uncertain strict configuration frozen until its original request is reconciled", async () => {
    const saved = gatewayConnection("chat_tools_v1");
    saved.gateway_ref = {
      ...saved.gateway_ref!,
      state: "unknown",
      context_budget: STRICT_CONTEXT_BUDGET,
    };
    const calls = mockApi(() => undefined);
    wrap(<GatewayModelEditor workspaceId={WS} connection={saved} />);
    const panel = screen.getByRole("region", { name: "LLM 配置" });
    expectSelectValue(within(panel).getByLabelText("模型窗口检查"), "strict");
    expect(within(panel).getByLabelText("模型窗口检查")).toBeDisabled();
    expect(within(panel).getByLabelText("上下文窗口（tokens）")).toBeDisabled();
    expect(within(panel).getByLabelText("分词器配置 SHA-256")).toBeDisabled();
    expect(within(panel).getByRole("button", { name: "保存 LLM 配置" })).toBeDisabled();
    expect(calls.every((call) => call.method === "GET")).toBe(true);
  });
});

describe("ProviderList", () => {
  afterEach(() => vi.restoreAllMocks());

  it("retains the inline LLM save when a list refresh sees the committed connection before its response", async () => {
    const saved = connection({
      provider_type: "litellm",
      protocol_profile: "openai_chat_v1",
      display_name: "文本服务",
      gateway_ref: { remote_model_id: "physical-chat", alias: "df-fixture", state: "ready" },
    });
    let committed = false;
    let finishSave!: () => void;
    const calls = mockApi(({ method, url }) => {
      if (url.endsWith("/provider-plugins")) return json([TEXT_PLUGIN]);
      if (method === "POST" && url.endsWith("/provider-connections/gateway")) {
        committed = true;
        return new Promise<Response>((resolve) => {
          finishSave = () => void json(saved, 201).then(resolve);
        });
      }
      if (url.endsWith("/provider-connections")) return json(committed ? [saved] : []);
      if (url.endsWith("/gateway/configuration"))
        return json({ base_url: "https://text.example.test/v1" });
      return undefined;
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <ProviderList workspaceId={WS} adding={false} onAddingChange={() => undefined} />
      </QueryClientProvider>,
    );
    const panel = await screen.findByRole("region", { name: "LLM 配置" });
    fireEvent.change(within(panel).getByLabelText("服务地址"), {
      target: { value: "https://text.example.test/v1" },
    });
    fireEvent.change(within(panel).getByLabelText("真实模型 ID"), {
      target: { value: "physical-chat" },
    });
    fireEvent.change(within(panel).getByLabelText("API Key"), { target: { value: "fixture-key" } });
    fireEvent.click(within(panel).getByRole("button", { name: "保存 LLM 配置" }));
    await waitFor(() => expect(committed).toBe(true));
    // A focus/background refresh may observe the committed row while the POST
    // response is still in flight. It must not replace the active editor.
    await client.invalidateQueries({ queryKey: queryKeys.provider.connections(WS) });
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(screen.getByRole("region", { name: "LLM 配置" })).toBe(panel);
    finishSave();
    await waitFor(() => expect(client.isMutating()).toBe(0));
    expect(
      within(screen.getByRole("region", { name: "LLM 配置" })).getByText("physical-chat"),
    ).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "完成" }));
    expect(await screen.findByRole("button", { name: "管理 文本服务" })).toBeVisible();
    expect(
      calls.filter((call) => call.method === "POST" && call.url.endsWith("/gateway")),
    ).toHaveLength(1);
  });

  it("offers a separate text connection and never carries Agnes edits into local deployment", async () => {
    const agnes = { ...MEDIA_PLUGIN, provider_type: "agnes", protocol_profile: "agnes_cn_v1" };
    mockApi(({ url }) => {
      if (url.endsWith("/provider-plugins")) return json([agnes, COMPAT_PLUGIN, TEXT_PLUGIN]);
      if (url.endsWith("/provider-connections"))
        return json([
          connection({
            display_name: "Agnes",
            provider_type: "agnes",
            protocol_profile: "agnes_cn_v1",
            base_url: "https://api.agnes-ai.cn",
          }),
          connection({
            id: "local",
            display_name: "本地部署",
            provider_type: "openai_compatible_media",
            protocol_profile: "openai_media_v1",
            base_url: "http://local.test:30020/v1",
          }),
        ]);
      return undefined;
    });
    wrap(<ProviderList workspaceId={WS} adding={false} onAddingChange={() => undefined} />);
    await screen.findByRole("region", { name: "配置 Agnes" });
    fireEvent.change(screen.getByLabelText("服务地址"), {
      target: { value: "https://edited.agnes.test" },
    });
    fireEvent.click(screen.getByRole("button", { name: "管理 本地部署" }));
    expect(screen.getByLabelText("服务地址")).toHaveValue("http://local.test:30020/v1");
    expect(screen.queryByText("seedream-4")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "选择 文本服务" }));
    const text = screen.getByRole("region", { name: "LLM 配置" });
    expect(within(text).getByLabelText("API Key")).toHaveValue("");
  });

  it("keeps inline model selection through a connection refresh and creates the connection only once", async () => {
    let created = false;
    const saved = connection({ display_name: "Seedance" });
    const calls = mockApi(({ method, url }) => {
      if (url.endsWith("/provider-plugins")) return json([MEDIA_PLUGIN]);
      if (url.endsWith("/provider-connections")) {
        if (method === "POST") {
          created = true;
          return json(saved, 201);
        }
        return json(created ? [saved] : []);
      }
      if (url.endsWith("/probes") && method === "POST")
        return json(probe("passed", ["seedream-4"]));
      if (url.endsWith("/model-bindings") && method === "POST") return json({ id: "b1" }, 201);
      return undefined;
    });
    wrap(<ProviderList workspaceId={WS} adding={false} onAddingChange={() => undefined} />);
    const detail = await screen.findByRole("region", { name: "配置 Seedance" });
    fireEvent.change(within(detail).getByLabelText("API Key"), { target: { value: "mock-key" } });
    fireEvent.click(within(detail).getByRole("button", { name: "连接并读取模型" }));
    const choice = await screen.findByRole("checkbox", { name: /seedream-4/ });
    expect(screen.getByRole("region", { name: "配置 Seedance" })).toBeVisible();
    fireEvent.click(choice);
    fireEvent.click(screen.getByRole("button", { name: "添加 1 个模型" }));
    await screen.findByRole("button", { name: "管理 Seedance" });
    expect(screen.queryByRole("button", { name: "选择 Seedance" })).toBeNull();
    expect(
      calls.filter((call) => call.method === "POST" && call.url.endsWith("/provider-connections")),
    ).toHaveLength(1);
  });

  it("keeps four independent supplier entries even before official accounts are configured", async () => {
    const agnes = {
      ...MEDIA_PLUGIN,
      provider_type: "agnes",
      protocol_profile: "agnes_cn_v1",
      display_name: "Agnes",
    };
    const minimax = {
      ...MEDIA_PLUGIN,
      provider_type: "minimax",
      protocol_profile: "minimax_cn_v1",
      display_name: "MiniMax",
      default_base_url: "https://api.minimaxi.com",
    };
    const calls = mockApi(({ url }) => {
      if (url.endsWith("/provider-plugins"))
        return json([agnes, minimax, MEDIA_PLUGIN, COMPAT_PLUGIN]);
      if (url.endsWith("/provider-connections"))
        return json([
          connection({
            provider_type: "agnes",
            protocol_profile: "agnes_cn_v1",
            display_name: "Agnes",
          }),
          connection({
            id: "local",
            provider_type: "openai_compatible_media",
            protocol_profile: "openai_media_v1",
            display_name: "本地部署",
            base_url: "http://172.18.6.80:30020/v1",
          }),
          connection({
            id: "old",
            provider_type: "minimax",
            protocol_profile: "minimax_cn_v1",
            display_name: "MiniMax（旧配置）",
            enabled: false,
          }),
        ]);
      return undefined;
    });
    function Settings() {
      const [adding, setAdding] = useState(false);
      return <ProviderList workspaceId={WS} adding={adding} onAddingChange={setAdding} />;
    }
    wrap(<Settings />);
    const list = await screen.findByRole("navigation", { name: "供应商目录" });
    expect(within(list).getByRole("button", { name: "管理 Agnes" })).toBeVisible();
    expect(within(list).getByRole("button", { name: "管理 本地部署" })).toBeVisible();
    expect(within(list).getByRole("button", { name: "选择 Seedance" })).toBeVisible();
    expect(within(list).queryByRole("button", { name: "管理 MiniMax（旧配置）" })).toBeNull();
    fireEvent.click(within(list).getByRole("button", { name: "选择 MiniMax" }));
    expect(screen.getByRole("region", { name: "配置 MiniMax" })).toBeVisible();
    const detail = screen.getByRole("region", { name: "配置 MiniMax" });
    expect(within(detail).getByLabelText("服务地址")).toHaveValue("https://api.minimaxi.com");
    expect(within(detail).getByLabelText("API Key")).toHaveValue("");
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.click(within(list).getByRole("button", { name: "选择 Seedance" }));
    const seedance = screen.getByRole("region", { name: "配置 Seedance" });
    expect(within(seedance).getByLabelText("连接名称")).toHaveValue("Seedance");
    expect(within(seedance).getByLabelText("服务地址")).toHaveValue(MEDIA_PLUGIN.default_base_url);
    expect(calls.every((call) => call.method === "GET")).toBe(true);
  });

  it("shows every connection, including two of the same vendor", async () => {
    mockApi(({ url }) => {
      if (url.endsWith("/provider-plugins")) return json([MEDIA_PLUGIN]);
      if (url.endsWith("/provider-connections"))
        return json([
          connection({ verification_status: "verified" }),
          connection({
            id: "33333333-3333-4333-8333-333333333333",
            display_name: "火山 · 备用账号",
            verification_status: "failed",
          }),
        ]);
      if (url.endsWith("/model-bindings")) return json([{ id: "b1" }, { id: "b2" }]);
      return undefined;
    });
    wrap(<ProviderList workspaceId={WS} adding={false} onAddingChange={() => undefined} />);
    const list = await screen.findByRole("navigation", { name: "供应商目录" });
    expect(within(list).getAllByRole("button", { name: /管理/ })).toHaveLength(2);
    expect(within(list).getByText(/已连接/)).toBeVisible();
    expect(within(list).getByText(/认证失败/)).toBeVisible();
    const detail = screen.getByTestId("provider-detail");
    await waitFor(() =>
      expect(within(detail).getByRole("heading", { name: /模型.*2/ })).toBeVisible(),
    );
    fireEvent.click(within(list).getByRole("button", { name: "管理 火山 · 备用账号" }));
    expect(await screen.findByRole("region", { name: "配置 火山 · 备用账号" })).toBeVisible();
    fireEvent.change(screen.getByRole("textbox", { name: "搜索供应商" }), {
      target: { value: "备用" },
    });
    expect(within(list).getAllByRole("button", { name: /管理/ })).toHaveLength(1);
  });
});

describe("ProviderDetails model revisions", () => {
  it.each([
    ["revision-1", true, "生成产物已记录"],
    ["old-revision", true, "真实生成待验证"],
    ["revision-1", false, "真实生成待验证"],
  ] as const)(
    "separates no-key directory and generation evidence for %s / %s",
    async (revision, verified, label) => {
      mockApi(({ url }) => {
        if (url.endsWith("/model-bindings"))
          return json([
            {
              id: "image-binding",
              connection_id: CONN,
              model_id: "configured-image",
              media_type: "image",
              purpose: "keyframe",
              enabled: true,
              documented: true,
              contract_tested: true,
              account_verified: true,
              quality_gated: false,
              catalog_entry_id: "c-image",
              generation_evidence: { connection_revision_id: revision, verified },
            },
          ]);
        return undefined;
      });
      wrap(
        <ProviderDetails
          workspaceId={WS}
          connection={connection({
            auth_mode: "none",
            credential_configured: false,
            verification_status: "verified",
          })}
          plugin={MEDIA_PLUGIN}
        />,
      );
      expect(await screen.findByText(label, { exact: true })).toBeVisible();
      expect(screen.getByText("协议合同已检验", { exact: true })).toBeVisible();
      expect(screen.getByText("质量未认证", { exact: true })).toBeVisible();
      expect(screen.getByText("认证方式：无需 Key", { exact: true })).toBeVisible();
      expect(screen.queryByLabelText("更换 API Key")).toBeNull();
      expect(screen.queryByText("缺少 Key", { exact: true })).toBeNull();
    },
  );
  afterEach(() => vi.restoreAllMocks());

  it.each(["address", "key"])(
    "invalidates the old text catalog after changing the %s",
    async (field) => {
      let current = connection({
        provider_type: "litellm",
        protocol_profile: "openai_chat_v1",
        display_name: "文本服务",
        verification_status: "verified",
        verified_at: "2026-10-07T00:00:00Z",
      });
      let refreshed = false;
      mockApi(({ method, url }) => {
        if (url.endsWith("/provider-plugins")) return json([TEXT_PLUGIN]);
        if (url.endsWith("/provider-connections")) return json([current]);
        if (url.endsWith("/probes") && method === "GET") {
          // History still contains the old successful read after rotation.
          return json([probe("passed", ["old-chat"])]);
        }
        if (method !== "GET" && (url.endsWith(`/${CONN}`) || url.endsWith("/credential"))) {
          current = {
            ...current,
            base_url: "https://changed.test/v1",
            verification_status: "unverified",
            verified_at: null,
            connection_revision_id: "revision-2",
          };
          refreshed = true;
          return json(current);
        }
        return undefined;
      });
      wrap(<ProviderList workspaceId={WS} adding={false} onAddingChange={() => undefined} />);
      const panel = await screen.findByRole("region", { name: "配置 文本服务" });
      expect(await within(panel).findByText("old-chat", { exact: true })).toBeVisible();
      if (field === "address") {
        fireEvent.change(within(panel).getByLabelText("服务地址"), {
          target: { value: "https://changed.test/v1" },
        });
        fireEvent.click(within(panel).getByRole("button", { name: /^保存$/ }));
      } else {
        fireEvent.change(within(panel).getByLabelText("更换 API Key"), {
          target: { value: "new-fixture-key" },
        });
        fireEvent.click(within(panel).getByRole("button", { name: /^更换 Key$/ }));
      }
      await waitFor(() => expect(refreshed).toBe(true));
      await waitFor(() =>
        expect(within(panel).queryByText("old-chat", { exact: true })).toBeNull(),
      );
      expect(within(panel).queryByText("可用", { exact: true })).toBeNull();
      expect(within(panel).getByTestId("provider-connection-status")).toHaveTextContent("待验证");
    },
  );

  it("uses only the current revision even if an old successful read arrives last", async () => {
    mockApi(({ url }) => {
      if (url.endsWith("/probes"))
        return json([
          { ...probe("passed", ["old-chat"]), probe_id: "old" },
          {
            ...probe("passed", ["current-chat"]),
            probe_id: "current",
            connection_revision_id: "revision-2",
          },
        ]);
      return undefined;
    });
    wrap(
      <ProviderDetails
        workspaceId={WS}
        connection={connection({
          provider_type: "litellm",
          protocol_profile: "openai_chat_v1",
          display_name: "文本服务",
          verification_status: "verified",
          connection_revision_id: "revision-2",
        })}
        plugin={TEXT_PLUGIN}
      />,
    );
    expect(await screen.findByText("current-chat", { exact: true })).toBeVisible();
    expect(screen.queryByText("old-chat", { exact: true })).toBeNull();
  });

  it("allows a current contract to replace the retired binding for the same remote model", async () => {
    const oldContract = {
      ...MEDIA_PLUGIN.models[0],
      catalog_entry_id: "c-old",
      lifecycle: "retired",
    };
    const plugin = { ...MEDIA_PLUGIN, models: [oldContract, ...MEDIA_PLUGIN.models] };
    const calls = mockApi(({ method, url }) => {
      if (url.endsWith("/model-bindings") && method === "GET")
        return json([
          {
            id: "old-binding",
            model_id: "seedream-4",
            media_type: "image",
            enabled: true,
            catalog_entry_id: "c-old",
            account_verified: true,
          },
        ]);
      if (url.endsWith("/probes") && method === "POST")
        return json(probe("passed", ["seedream-4"]));
      if (url.endsWith("/model-bindings") && method === "POST")
        return json(
          {
            id: "new-binding",
            model_id: "seedream-4",
            media_type: "image",
            enabled: true,
            catalog_entry_id: "c-image",
            account_verified: true,
          },
          201,
        );
      return undefined;
    });
    wrap(
      <ProviderDetails
        workspaceId={WS}
        connection={connection({ verification_status: "verified" })}
        plugin={plugin}
      />,
    );
    expect(await screen.findByText("调用方式待更新")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "添加模型" }));
    const picker = await screen.findByTestId("provider-model-picker");
    const checkbox = within(picker).getByRole("checkbox", { name: /seedream-4/ });
    expect(checkbox).toBeEnabled();
    fireEvent.click(checkbox);
    fireEvent.click(screen.getByRole("button", { name: "添加 1 个模型" }));
    await waitFor(() =>
      expect(
        calls.some((call) => call.method === "POST" && call.url.endsWith("/model-bindings")),
      ).toBe(true),
    );
    expect(
      calls.find((call) => call.method === "POST" && call.url.endsWith("/model-bindings"))?.body,
    ).toMatchObject({
      model_id: "seedream-4",
      capability_contract_id: "c-image",
      media_type: "image",
    });
    expect(
      calls
        .filter((call) => call.method === "POST")
        .every((call) => /\/(probes|model-bindings)$/.test(call.url)),
    ).toBe(true);
  });
});

function Activation({ modelId }: { modelId: string }) {
  const usage = useWorkspaceTextModel(WS);
  const active = usage.isActive(modelId);
  return (
    <>
      <button
        disabled={active || !usage.canActivate(modelId) || usage.activate.isPending}
        onClick={() => usage.activate.mutate(modelId)}
      >
        {active ? "已启用" : "启用"}
      </button>
      {usage.activate.isError && <p role="alert">{usage.activate.error.message}</p>}
    </>
  );
}
const planningSlots = ["planning.brief", "planning.script", "planning.storyboard"];
function availableModel(id: string, capability = "text.generate") {
  return { id, display_name: id, source: "workspace", available: true, capabilities: [capability] };
}

describe("workspace text selection", () => {
  afterEach(() => vi.restoreAllMocks());

  it("updates text on the current version and preserves the same model's saved parameters", async () => {
    const id = "litellm/connection-b/chat";
    const profile = {
      id: "profile",
      is_default: true,
      version: 3,
      bindings: {
        "planning.script": { model_id: id, native_options: { temperature: 0.3 }, enabled: false },
        "video.shot": { model_id: "binding:old-video" },
      },
    };
    const calls = mockApi(({ url }) => {
      if (url.endsWith("/model-profiles")) return json([profile]);
      if (url.endsWith("/model-profiles/profile")) return json(profile);
      if (url.includes("/api/v1/models")) return json([availableModel(id)]);
      return undefined;
    });
    wrap(<Activation modelId={id} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "启用" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "启用" }));
    await waitFor(() =>
      expect(calls.find(({ method }) => method === "PUT")?.body).toEqual({
        expected_version: 3,
        bindings: Object.fromEntries(
          planningSlots.map((slot) => [
            slot,
            {
              model_id: id,
              native_options: slot === "planning.script" ? { temperature: 0.3 } : {},
              enabled: true,
            },
          ]),
        ),
      }),
    );
  });

  it("creates the first text profile and its selection in one request", async () => {
    const id = "litellm/connection-a/chat";
    let saved: unknown;
    const calls = mockApi(({ method, url, body }) => {
      if (url.endsWith("/model-profiles")) {
        if (method === "POST") {
          saved = { ...(body as object), id: "profile", version: 1 };
          return json(saved, 201);
        }
        return json(saved ? [saved] : []);
      }
      if (url.endsWith("/model-profiles/profile")) return json(saved);
      if (url.includes("/api/v1/models")) return json([availableModel(id)]);
      return undefined;
    });
    wrap(<Activation modelId={id} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "启用" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "启用" }));
    expect(await screen.findByRole("button", { name: "已启用" })).toBeDisabled();
    const writes = calls.filter(
      ({ method, url }) => method !== "GET" && url.includes("/model-profiles"),
    );
    expect(writes).toHaveLength(1);
    expect(writes[0]?.method).toBe("POST");
    expect(writes[0]?.body).toMatchObject({ is_default: true });
  });

  it.each(["image.generate", "video.image_to_video"])(
    "offers no workspace activation for %s",
    async (capability) => {
      const id = "binding:media";
      const calls = mockApi(({ url }) => {
        if (url.endsWith("/model-profiles")) return json([]);
        if (url.includes("/api/v1/models")) return json([availableModel(id, capability)]);
        return undefined;
      });
      wrap(<Activation modelId={id} />);
      await waitFor(() =>
        expect(calls.some(({ url }) => url.includes("/api/v1/models"))).toBe(true),
      );
      expect(screen.getByRole("button", { name: "启用" })).toBeDisabled();
      expect(calls.every(({ method }) => method === "GET")).toBe(true);
    },
  );

  it("surfaces a version conflict without retrying another person's selection", async () => {
    const id = "litellm/connection-a/chat";
    let profile = { id: "profile", is_default: true, version: 3, bindings: {} };
    const calls = mockApi(({ method, url }) => {
      if (url.endsWith("/model-profiles")) return json([profile]);
      if (url.endsWith("/model-profiles/profile")) {
        if (method === "GET") return json(profile);
        profile = { ...profile, version: 4 };
        return json({ code: "CONFLICT", detail: "模型配置已被修改", details: {} }, 409);
      }
      if (url.includes("/api/v1/models")) return json([availableModel(id)]);
      return undefined;
    });
    wrap(<Activation modelId={id} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "启用" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "启用" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("模型配置已被修改");
    expect(calls.filter(({ method }) => method === "PUT")).toHaveLength(1);
  });
});
