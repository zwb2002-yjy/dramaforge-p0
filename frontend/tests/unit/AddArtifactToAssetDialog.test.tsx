import { expectSelectValue, selectValue, selectOptions } from "./selectValue";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { roleLabel, type AssetAdoptionEligibility } from "../../src/features/assets/api";
import { AddArtifactToAssetDialog } from "../../src/features/assets/AddArtifactToAssetDialog";

const PROJECT_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const ARTIFACT_ID = "11111111-1111-4111-8111-111111111111";
const SHOT_ID = "22222222-2222-4222-8222-222222222222";

function json(body: unknown, status = 200) {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    }),
  );
}

const RECEIPT = {
  asset_id: "33333333-3333-4333-8333-333333333333",
  asset_version_id: "44444444-4444-4444-8444-444444444444",
  accepted_asset_revision: 1,
  publication_id: null,
};

const PROJECT_ONLY: AssetAdoptionEligibility = {
  status: "private",
  generated_member_count: 0,
  generated_members: [],
  eligibility_fingerprint: "0".repeat(64),
};
const GENERATED: AssetAdoptionEligibility = {
  status: "available",
  generated_member_count: 1,
  generated_members: [{ media_kind: "image", reference_role: null, available: true }],
  eligibility_fingerprint: "1".repeat(64),
};

function mockApi(
  write: typeof fetch = () => json(RECEIPT, 201),
  preview = PROJECT_ONLY,
  account = () => "owner-1",
) {
  vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
    const url = String(input);
    if (url.endsWith("/auth/me")) return json({ id: account() });
    if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
    if (url.includes("/assets/adoption-eligibility?")) return json(preview);
    return write(input, init);
  });
}

async function confirmAdoption() {
  const confirm = screen.getByTestId("add-asset-confirm");
  await waitFor(() => expect(confirm).toBeEnabled());
  fireEvent.click(confirm);
}

function renderDialog(props: Partial<React.ComponentProps<typeof AddArtifactToAssetDialog>> = {}) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const onClose = vi.fn();
  const onCreated = vi.fn();
  const result = render(
    <QueryClientProvider client={queryClient}>
      <AddArtifactToAssetDialog
        projectId={PROJECT_ID}
        artifactId={ARTIFACT_ID}
        defaultName="林墨"
        defaultKind="character"
        sourceLabel="关键帧候选"
        shotId={SHOT_ID}
        onCreated={onCreated}
        onClose={onClose}
        {...props}
      />
    </QueryClientProvider>,
  );
  return { onClose, onCreated, ...result };
}

describe("AddArtifactToAssetDialog", () => {
  beforeEach(() => mockApi());
  afterEach(() => {
    sessionStorage.clear();
    vi.restoreAllMocks();
  });

  it("focuses the library modal and closes on Escape", async () => {
    const { onClose } = renderDialog();
    const dialog = screen.getByRole("dialog", { name: "将生成结果加入资产" });
    expect(dialog).toHaveAttribute("aria-modal", "true");
    await waitFor(() => expect(dialog).toContainElement(document.activeElement as HTMLElement));
    fireEvent.keyDown(dialog, { key: "Escape", code: "Escape" });
    expect(onClose).toHaveBeenCalledOnce();
  });

  it("offers only the asset kinds a video Artifact may become", async () => {
    renderDialog({ artifactType: "video", defaultKind: "character" });
    const kindSelect = screen.getByLabelText("资产类型");
    const options = selectOptions(kindSelect).map((option) => option.label);
    // 角色 / 场景 are image-only server side; offering them here would turn the
    // explicit confirmation into a late refusal.
    expect(options).toEqual(["视频"]);
    expectSelectValue(kindSelect, "video");
  });

  it("keeps 角色 / 场景 available for an image Artifact", async () => {
    renderDialog({ artifactType: "image", defaultKind: "character" });
    const options = selectOptions(screen.getByLabelText("资产类型")).map((option) => option.label);
    expect(options).toEqual(["角色", "场景", "道具", "图片"]);
  });

  it("lets the author explicitly choose a new card from an existing asset's output", async () => {
    const submit = vi.fn<typeof fetch>(() => json(RECEIPT, 201));
    mockApi(submit);
    renderDialog({
      artifactType: "image",
      defaultName: "新布景",
      defaultKind: "scene",
      sourceAsset: { id: "source", name: "原布景", kind: "scene", version: 3 },
    });
    expect(screen.getByTestId("asset-adoption-target")).toHaveTextContent("目标素材「原布景」");
    expect(screen.queryByLabelText("资产名称")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("radio", { name: "新建素材" }));
    expect(screen.getByLabelText("资产名称")).toHaveValue("新布景");
    await confirmAdoption();
    await screen.findByTestId("add-asset-result");
    const [, options] = submit.mock.calls[0];
    const outgoing = JSON.parse(String(options?.body));
    expect(outgoing).toMatchObject({
      name: "新布景",
      kind: "scene",
      reference_role: "layout_reference",
    });
    expect(outgoing).not.toHaveProperty("target_asset_id");
    expect(outgoing).not.toHaveProperty("expected_asset_version");
  });

  it("shows the provenance and sends one explicit creation request with a stable key", async () => {
    const calls: Array<{ url: string; key: string | undefined; body: Record<string, unknown> }> =
      [];
    mockApi((input, init) => {
      const url = String(input);
      const headers = (init?.headers ?? {}) as Record<string, string>;
      calls.push({
        url,
        key: headers["Idempotency-Key"],
        body: init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {},
      });
      return json(RECEIPT, 201);
    });
    const { onCreated } = renderDialog();

    expect(screen.getByTestId("add-asset-source")).toHaveTextContent("关键帧候选");
    expectSelectValue(screen.getByLabelText("资产类型"), "character");
    expectSelectValue(screen.getByLabelText("参考角色"), "front_face");

    await screen.findByText("此版本只保存在当前项目。");
    expect(screen.queryByLabelText("库中显示名称")).not.toBeInTheDocument();
    await confirmAdoption();

    const result = await screen.findByTestId("add-asset-result");
    expect(result).toHaveTextContent("已创建资产「林墨」");
    expect(result).toHaveTextContent("revision 1");
    expect(calls).toHaveLength(1);
    expect(calls[0]?.url).toBe(`/api/v1/projects/${PROJECT_ID}/assets/from-artifact`);
    expect(calls[0]?.key).toMatch(/^asset-from-artifact:/);
    expect(calls[0]?.body).toMatchObject({
      kind: "character",
      name: "林墨",
      artifact_id: ARTIFACT_ID,
      reference_role: "front_face",
    });
    expect(calls[0]?.body).not.toHaveProperty("public_display");
    expect(calls[0]?.body).not.toHaveProperty("eligibility_fingerprint");
    expect(onCreated).toHaveBeenCalledOnce();
  });

  it("binds the new asset version to the shot only as a second explicit action", async () => {
    const calls: Array<{ url: string; body: Record<string, unknown> }> = [];
    mockApi((input, init) => {
      const url = String(input);
      calls.push({
        url,
        body: init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {},
      });
      if (url.endsWith("/assets/from-artifact")) return json(RECEIPT, 201);
      return json({ id: "binding-1" }, 201);
    });
    renderDialog();

    await confirmAdoption();
    await screen.findByTestId("add-asset-result");
    // Creation alone must not bind anything.
    expect(calls.filter((call) => call.url.includes("/references"))).toHaveLength(0);

    fireEvent.click(screen.getByTestId("add-asset-bind-shot"));
    await waitFor(() => expect(screen.getByTestId("add-asset-bind-shot")).toBeDisabled());
    const binding = calls.find((call) => call.url.includes("/references"));
    expect(binding?.url).toBe(`/api/v1/projects/${PROJECT_ID}/shots/${SHOT_ID}/references`);
    expect(binding?.body).toMatchObject({
      asset_id: RECEIPT.asset_id,
      artifact_id: ARTIFACT_ID,
      purpose: "identity",
      resolution_mode: "direct_artifact",
    });
  });

  it.each([
    ["video", "action"],
    ["audio", "audio_rhythm"],
  ])("binds a %s asset with a supported shot purpose", async (kind, purpose) => {
    const calls: Array<{ url: string; body: Record<string, unknown> }> = [];
    mockApi((input, init) => {
      const url = String(input);
      calls.push({
        url,
        body: init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {},
      });
      if (url.endsWith("/assets/from-artifact")) return json(RECEIPT, 201);
      return json({ id: "binding-1" }, 201);
    });
    renderDialog({ artifactType: kind, defaultKind: kind });
    await confirmAdoption();
    await screen.findByTestId("add-asset-result");
    fireEvent.click(screen.getByTestId("add-asset-bind-shot"));
    await waitFor(() => expect(screen.getByTestId("add-asset-bind-shot")).toBeDisabled());
    expect(calls.find((call) => call.url.includes("/references"))?.body.purpose).toBe(purpose);
  });

  it("keeps the dialog open and explains a server rejection", async () => {
    mockApi(() =>
      json({ code: "CONFLICT", detail: "an asset with this kind and name already exists" }, 409),
    );
    const { onCreated } = renderDialog();

    await confirmAdoption();

    const error = await screen.findByTestId("add-asset-error");
    expect(error).toHaveTextContent("已有同一类型的同名资产");
    expect(screen.queryByTestId("add-asset-result")).not.toBeInTheDocument();
    expect(onCreated).not.toHaveBeenCalled();
  });

  it("reopens a lost decision only for its original account and keeps it through access failures", async () => {
    const requests: Array<{ key: string; body: unknown }> = [];
    let account = "owner-1";
    const denialStatuses = [401, 403, 404];
    mockApi(
      (_input, init) => {
        const headers = (init?.headers ?? {}) as Record<string, string>;
        requests.push({ key: headers["Idempotency-Key"], body: JSON.parse(String(init?.body)) });
        if (requests.length === 1) return Promise.reject(new TypeError("response lost"));
        const status = denialStatuses[requests.length - 2];
        if (status) {
          return json({ code: "ACCESS_UNAVAILABLE", details: { request_accepted: false } }, status);
        }
        return json({ ...RECEIPT, publication_id: "public-1" }, 200);
      },
      GENERATED,
      () => account,
    );
    const first = renderDialog();
    const publicName = await screen.findByLabelText("库中显示名称");
    expect(publicName).toHaveValue("");
    expect(screen.getByTestId("add-asset-confirm")).toBeDisabled();
    fireEvent.change(publicName, { target: { value: "批准的名称" } });
    fireEvent.change(screen.getByLabelText("库中简短说明"), { target: { value: "公开说明" } });
    fireEvent.change(screen.getByLabelText("库中标签"), { target: { value: "夜景，布景" } });

    await confirmAdoption();
    expect(await screen.findByTestId("add-asset-error")).toHaveTextContent("采用结果待核对");
    expect(screen.getByLabelText("库中显示名称")).toBeDisabled();
    expect(screen.getByLabelText("资产名称")).toBeDisabled();
    expect(requests[0].body).toMatchObject({
      name: "林墨",
      eligibility_fingerprint: GENERATED.eligibility_fingerprint,
      public_display: {
        name: "批准的名称",
        description: "公开说明",
        style_labels: ["夜景", "布景"],
      },
    });
    first.unmount();
    account = "owner-2";
    const other = renderDialog({ defaultName: "另一个私有名称" });
    expect(await screen.findByLabelText("库中显示名称")).toHaveValue("");
    expect(screen.getByLabelText("资产名称")).toHaveValue("另一个私有名称");
    expect(screen.queryByText("核对本次采用")).not.toBeInTheDocument();
    expect(requests).toHaveLength(1);
    other.unmount();

    account = "owner-1";
    renderDialog({ defaultName: "重新打开时的默认名称" });
    expect(await screen.findByLabelText("库中显示名称")).toHaveValue("批准的名称");
    expect(screen.getByLabelText("资产名称")).toHaveValue("林墨");
    expect(requests).toHaveLength(1);
    for (const [index] of denialStatuses.entries()) {
      await confirmAdoption();
      await waitFor(() => expect(requests).toHaveLength(index + 2));
      expect(await screen.findByText(/请用原账号和工作区重新访问/)).toBeInTheDocument();
      expect(screen.getByLabelText("库中显示名称")).toBeDisabled();
    }
    await confirmAdoption();
    expect(await screen.findByTestId("add-asset-result")).toHaveTextContent("已登记到公共资产库");

    expect(requests).toHaveLength(5);
    expect(
      requests.every((request) => JSON.stringify(request) === JSON.stringify(requests[0])),
    ).toBe(true);
  });

  it("switches reference roles with the asset kind and never sends an impossible pair", async () => {
    renderDialog();

    await selectValue(screen.getByLabelText("资产类型"), "scene");
    expectSelectValue(screen.getByLabelText("参考角色"), "layout_reference");
    expect(roleLabel("layout_reference")).toBe("空间布局");
    expect(roleLabel("front_face")).toBe("正面");
  });

  it("does not require a shot to create an asset", async () => {
    renderDialog({ shotId: null });

    await confirmAdoption();
    await screen.findByTestId("add-asset-result");

    expect(screen.queryByTestId("add-asset-bind-shot")).not.toBeInTheDocument();
    expect(screen.getByTestId("add-asset-result")).toHaveTextContent("不会自动绑定引用");
  });
});
