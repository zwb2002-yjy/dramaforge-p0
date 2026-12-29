import { expectSelectValue, selectValue, selectOptions } from "./selectValue";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  AssetReferencePicker,
  type ReferenceResolutionState,
} from "../../src/components/assets/AssetReferencePicker";

const PROJECT_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const SHOT_ID = "11111111-1111-4111-8111-111111111111";
const ACTIVE_ASSET = "22222222-2222-4222-8222-222222222222";
const RECYCLED_ASSET = "33333333-3333-4333-8333-333333333333";
const BINDING_ID = "44444444-4444-4444-8444-444444444444";

function json(body: unknown, status = 200) {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    }),
  );
}

const ASSETS = [
  {
    id: ACTIVE_ASSET,
    project_id: PROJECT_ID,
    kind: "character",
    name: "林墨",
    description: "",
    status: "active",
    tags: [],
    version: 1,
  },
  {
    id: RECYCLED_ASSET,
    project_id: PROJECT_ID,
    kind: "character",
    name: "废弃角色",
    description: "",
    status: "recycled",
    tags: [],
    version: 1,
  },
];

const BINDING = {
  id: BINDING_ID,
  shot_id: SHOT_ID,
  purpose: "identity",
  asset_id: ACTIVE_ASSET,
  asset_version_id: null,
  artifact_id: null,
  resolution_mode: "current_formal",
  label: "@林墨",
  stage: "both",
  sort_order: 0,
  version: 1,
  created_at: "2026-09-18T00:00:00Z",
  updated_at: "2026-09-18T00:00:00Z",
};

function mockApi(resolved: unknown[]) {
  vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
    const url = String(input);
    if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
    if (url.endsWith(`/projects/${PROJECT_ID}/assets`)) return json(ASSETS);
    if (url.includes("/references/resolve")) return json(resolved);
    if (url.endsWith(`/shots/${SHOT_ID}/references`) && init?.method !== "POST") {
      return json([BINDING]);
    }
    return json([]);
  });
}

function renderPicker(onResolutionStateChange?: (state: ReferenceResolutionState) => void) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <AssetReferencePicker
        projectId={PROJECT_ID}
        shotId={SHOT_ID}
        onResolutionChange={onResolutionStateChange}
      />
    </QueryClientProvider>,
  );
}

describe("AssetReferencePicker recycled assets and empty resolution", () => {
  afterEach(() => vi.restoreAllMocks());

  it("offers only production assets and never the recycled one", async () => {
    mockApi([]);
    renderPicker();

    await waitFor(() => expect(screen.getByTestId("asset-reference-picker")).toBeInTheDocument());
    fireEvent.click(await screen.findByRole("button", { name: "添加" }));
    const options = await screen.findByLabelText("选择素材");
    await waitFor(() => {
      const values = selectOptions(options).map((option) => option.value);
      expect(values).toContain(ACTIVE_ASSET);
      expect(values).not.toContain(RECYCLED_ASSET);
    });
    expect(await screen.findByText(/@林墨/)).toBeInTheDocument();
  });

  it("treats a confirmed empty binding list as ready without opening the library or resolving it", async () => {
    const state = vi.fn();
    const requests: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      requests.push(new URL(String(input), window.location.origin).pathname);
      return json([]);
    });
    renderPicker(state);

    await waitFor(() => expect(state).toHaveBeenLastCalledWith("ready", []));
    expect(requests).toEqual([expect.stringMatching(/\/shots\/[^/]+\/references$/)]);
    fireEvent.click(screen.getByRole("button", { name: "添加角色或参考" }));
    await waitFor(() => expect(requests).toContain(`/api/v1/projects/${PROJECT_ID}/assets`));
    expect(requests).not.toContainEqual(expect.stringMatching(/\/references\/resolve$/));
  });

  it("marks a binding that resolves to nothing and explains what to do", async () => {
    mockApi([]);
    renderPicker();

    const invalid = await screen.findByTestId(`reference-binding-invalid-${BINDING_ID}`);
    expect(invalid).toHaveTextContent("已失效：解析不到素材");
    expect(screen.getByTestId("reference-binding-invalid-hint")).toHaveTextContent(
      "已失效的引用不会进入生成",
    );
    expect(screen.getByTestId("resolved-references")).toHaveTextContent(
      "已绑定的参考当前解析不到内容",
    );
  });

  it("keeps a binding valid while it still resolves to concrete material", async () => {
    mockApi([
      {
        binding_id: BINDING_ID,
        stage: "both",
        mime_type: "image/png",
        fingerprint: "a".repeat(64),
        purpose: "identity",
        role: "identity",
        artifact_id: "55555555-5555-4555-8555-555555555555",
        label: "@林墨",
        source: "current_formal",
        asset_id: ACTIVE_ASSET,
        asset_version_id: null,
      },
    ]);
    renderPicker();

    await waitFor(() =>
      expect(screen.getByTestId("resolved-references")).toHaveTextContent(
        "本次生成将使用的参考素材",
      ),
    );
    expect(screen.queryByTestId(`reference-binding-invalid-${BINDING_ID}`)).not.toBeInTheDocument();
    expect(screen.queryByTestId("reference-binding-invalid-hint")).not.toBeInTheDocument();
    expect(screen.getByRole("img", { name: "@林墨参考图" })).toHaveAttribute(
      "src",
      expect.stringContaining("55555555-5555-4555-8555-555555555555/content"),
    );
  });
});

it("persists a new binding after existing reference slots instead of reusing sort_order zero", async () => {
  const calls: Array<{ method: string; url: string; body?: Record<string, unknown> }> = [];
  vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    calls.push({
      method,
      url,
      body: init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : undefined,
    });
    if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
    if (url.endsWith(`/projects/${PROJECT_ID}/assets`)) return json(ASSETS);
    if (url.includes("/references/resolve")) return json([]);
    if (url.endsWith(`/shots/${SHOT_ID}/references`)) {
      if (method === "POST") return json({ ...BINDING, id: "new-binding", sort_order: 8 }, 201);
      return json([{ ...BINDING, sort_order: 7 }]);
    }
    return json([]);
  });
  renderPicker();
  fireEvent.click(await screen.findByRole("button", { name: "添加" }));
  await selectValue(await screen.findByLabelText("选择素材"), ACTIVE_ASSET);
  fireEvent.click(screen.getByRole("button", { name: "添加引用" }));
  await waitFor(() => {
    const post = calls.find((call) => call.method === "POST" && call.url.endsWith("/references"));
    expect(post?.body?.sort_order).toBe(8);
    expect(post?.body?.asset_id).toBe(ACTIVE_ASSET);
  });
});

it("updates a persistent @alias through the existing versioned binding API", async () => {
  const calls: Array<{ method: string; url: string; body: unknown }> = [];
  vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
    if (url.endsWith(`/projects/${PROJECT_ID}/assets`)) return json(ASSETS);
    if (url.includes("/references/resolve")) return json([]);
    if (url.endsWith(`/shots/${SHOT_ID}/references`)) return json([BINDING]);
    if (method === "PATCH" && url.endsWith(`/references/${BINDING_ID}`)) {
      calls.push({ method, url, body: JSON.parse(String(init?.body)) });
      return json({ ...BINDING, label: "@林墨_正面", version: 2 });
    }
    return json([]);
  });
  renderPicker();
  fireEvent.click(await screen.findByRole("button", { name: "编辑引用 @林墨" }));
  fireEvent.change(screen.getByLabelText(`引用标签 ${BINDING_ID}`), {
    target: { value: "@林墨_正面" },
  });
  fireEvent.click(screen.getByRole("button", { name: `保存引用 ${BINDING_ID}` }));
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0].body).toMatchObject({ expected_version: 1, label: "@林墨_正面" });
});

it("refuses an invalid @alias before sending any binding write", async () => {
  const calls: string[] = [];
  vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    if (method === "PATCH") calls.push(url);
    if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
    if (url.endsWith(`/projects/${PROJECT_ID}/assets`)) return json(ASSETS);
    if (url.includes("/references/resolve")) return json([]);
    if (url.endsWith(`/shots/${SHOT_ID}/references`)) return json([BINDING]);
    return json([]);
  });
  renderPicker();
  fireEvent.click(await screen.findByRole("button", { name: "编辑引用 @林墨" }));
  fireEvent.change(screen.getByLabelText(`引用标签 ${BINDING_ID}`), {
    target: { value: "林墨（无@）" },
  });
  fireEvent.click(screen.getByRole("button", { name: `保存引用 ${BINDING_ID}` }));
  expect(await screen.findByRole("alert")).toHaveTextContent("引用标签必须以 @ 开头");
  expect(calls).toEqual([]);
});

describe("AssetReferencePicker creation labels and failures", () => {
  afterEach(() => vi.restoreAllMocks());

  it("creates a valid unique alias for a role name containing punctuation", async () => {
    const writes: Record<string, unknown>[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.endsWith(`/projects/${PROJECT_ID}/assets`)) {
        return json([{ ...ASSETS[0], name: "阿萤（黄围巾）" }]);
      }
      if (url.includes("/references/resolve")) return json([]);
      if (url.endsWith(`/shots/${SHOT_ID}/references`)) {
        if (init?.method === "POST") {
          const body = JSON.parse(String(init.body));
          writes.push(body);
          if (!/^@[\p{L}\p{N}_-]+$/u.test(body.label)) {
            return json({ detail: "invalid @reference label" }, 422);
          }
          return json({ ...BINDING, ...body, id: "new-reference" }, 201);
        }
        return json([{ ...BINDING, label: "@阿萤_黄围巾_" }]);
      }
      return json([]);
    });
    renderPicker();
    fireEvent.click(await screen.findByRole("button", { name: "添加" }));
    await selectValue(await screen.findByLabelText("选择素材"), ACTIVE_ASSET);
    fireEvent.click(screen.getByRole("button", { name: "添加引用" }));

    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0].label).toBe("@阿萤_黄围巾__2");
    await waitFor(() => expect(screen.queryByLabelText("选择素材")).not.toBeInTheDocument());
  });

  it("shows a failed create while preserving the selected material", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.endsWith(`/projects/${PROJECT_ID}/assets`)) return json(ASSETS);
      if (url.includes("/references/resolve")) return json([]);
      if (url.endsWith(`/shots/${SHOT_ID}/references`)) {
        if (init?.method === "POST") {
          return json({ code: "VALIDATION_ERROR", detail: "reference asset is recycled" }, 422);
        }
        return json([BINDING]);
      }
      return json([]);
    });
    renderPicker();
    fireEvent.click(await screen.findByRole("button", { name: "添加" }));
    await selectValue(await screen.findByLabelText("选择素材"), ACTIVE_ASSET);
    fireEvent.click(screen.getByRole("button", { name: "添加引用" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("添加引用失败");
    expectSelectValue(screen.getByLabelText("选择素材"), ACTIVE_ASSET);
    expect(screen.getByRole("button", { name: "添加引用" })).toBeEnabled();
  });
});
