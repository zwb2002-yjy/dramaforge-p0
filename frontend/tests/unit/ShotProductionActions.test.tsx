import { selectValue } from "./selectValue";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { renderWithRouter as render } from "./renderWithRouter";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ShotProductionActions } from "../../src/features/shots/ShotProductionActions";
import { queryKeys } from "../../src/lib/queryKeys";
import { setSelectedWorkspaceId } from "../../src/lib/navigationPreferences";
import {
  productionOperationScope,
  readProductionOperation,
  recordProductionOperation,
} from "../../src/features/shots/productionOperationStore";
import {
  shotExecutionIdempotencyKey,
  type ShotExecutionPlanRead,
  type ShotExecutionReference,
} from "../../src/features/shots/api";

const SHOT = {
  id: "11111111-1111-4111-8111-111111111111",
  project_id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
  scene_id: "22222222-2222-4222-8222-222222222222",
  shot_number: 2,
  shot_type: "medium",
  camera_move: "static",
  visual_description: "A turns toward the window",
  dialogue: "",
  duration_seconds: "3",
  status: "draft",
  sort_order: 2,
  version: 7,
  director_state: { framing: "medium" },
  image_prompt: "A cinematic keyframe",
  video_prompt: "A slow turn toward the window",
  formal_keyframe_artifact_id: null,
  formal_video_artifact_id: null,
  formal_composite_artifact_id: null,
};

function json(body: unknown, status = 200) {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    }),
  );
}

function planResponse({
  fingerprint = "a".repeat(64),
  delivery = "exact",
  accepted = [],
  modelId = "agnes/agnes-image-2.1-flash",
}: {
  fingerprint?: string;
  delivery?: "exact" | "approximate";
  accepted?: string[];
  modelId?: string;
} = {}): ShotExecutionPlanRead {
  const approximate = delivery === "approximate";
  return {
    plan_fingerprint: fingerprint,
    compiler_contract_preview: {
      compile_level: "provider_contract",
      readiness: "contract_validated",
      transport_verified: false,
      account_verified: false,
      prompt_hash: "9".repeat(64),
      semantic_hash: "8".repeat(64),
      manifest_hash: "7".repeat(64),
      reference_ids: [],
      requested_options: {},
      effective_options: {},
      wire_fingerprint: "e".repeat(64),
      redacted_wire: { model_id: modelId, wire_request: { model: modelId } },
      transformations: [],
      errors: [],
      warnings: [],
    },
    plan: {
      supports_prompt_override: false,
      plan_fingerprint: fingerprint,
      project_id: SHOT.project_id,
      shot_id: SHOT.id,
      stage: "image_keyframe",
      prompt: SHOT.image_prompt,
      semantic_intent: { intent: "shot_keyframe", shot_version: SHOT.version },
      mode_id: "text_to_image",
      capability: "image.generate",
      resolved_model: {
        resolved_model_id: modelId,
        source: "system_default",
        status: "RESOLVED",
        provider_model_binding_id: "33333333-3333-4333-8333-333333333333",
        provider_connection_id: "44444444-4444-4444-8444-444444444444",
        provider_connection_revision_id: "55555555-5555-4555-8555-555555555555",
        credential_revision_id: "66666666-6666-4666-8666-666666666666",
        catalog_entry_id: "77777777-7777-4777-8777-777777777777",
        model_revision: "v2",
        manifest_hash: "c".repeat(64),
        invoke_model_value: "agnes-image-2.1-flash",
        capability: "image.generate",
        mode_id: "text_to_image",
      },
      planned_references: approximate
        ? [
            {
              purpose: "style",
              role: "reference_image",
              artifact_id: "88888888-8888-4888-8888-888888888888",
              resolution_mode: "current_formal",
              mime_type: "image/png",
              fingerprint: "d".repeat(64),
              delivery: "approximate",
              reason: "style is delivered through a general reference image",
            },
          ]
        : [],
      capability_gaps:
        approximate && accepted.length === 0
          ? [
              {
                capability: "image.generate",
                controls: ["style"],
                severity: "warning",
                reason: "approximate references require explicit acceptance",
              },
            ]
          : [],
      connection_revision_id: "55555555-5555-4555-8555-555555555555",
      credential_revision_id: "66666666-6666-4666-8666-666666666666",
      accepted_approximations: accepted,
      expected_shot_version: SHOT.version,
    },
  };
}

function renderActions(
  references: ShotExecutionReference[] = [],
  trace: unknown[] = [],
  onDirectorDelegated?: () => void,
  referencesReady = true,
  formalKeyframeId: string | null = null,
  savedBindings: unknown[] = [],
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity }, mutations: { retry: false } },
  });
  queryClient.setQueryData(queryKeys.asset.shotReferences(SHOT.project_id, SHOT.id), savedBindings);
  queryClient.setQueryData(queryKeys.model.executionPreflight(SHOT.project_id), {
    project_id: SHOT.project_id,
    ready: true,
    stages: [
      {
        stage: "image_keyframe",
        slot: "visual.keyframe",
        purpose: "keyframe",
        ready: true,
        source: "system_default",
        requested_model_id: "agnes/agnes-image-2.1-flash",
        resolved_model_id: "agnes/agnes-image-2.1-flash",
        provider_model_binding_id: "33333333-3333-4333-8333-333333333333",
        reason: null,
      },
      {
        stage: "video",
        slot: "video.shot",
        purpose: "video",
        ready: true,
        source: "system_default",
        requested_model_id: "agnes/agnes-video-v2.0",
        resolved_model_id: "agnes/agnes-video-v2.0",
        provider_model_binding_id: "44444444-4444-4444-8444-444444444444",
        reason: null,
      },
    ],
  });
  const view = render(
    <QueryClientProvider client={queryClient}>
      <ShotProductionActions
        projectId={SHOT.project_id}
        shot={{ ...SHOT, formal_keyframe_artifact_id: formalKeyframeId }}
        references={references}
        referencesReady={referencesReady}
        trace={trace}
        onDirectorDelegated={onDirectorDelegated}
      />
    </QueryClientProvider>,
  );
  return { queryClient, ...view };
}

async function confirmCurrentPreflight(): Promise<void> {
  const confirm = await screen.findByTestId("confirm-generate-button");
  await waitFor(() => expect(confirm).toBeEnabled());
  fireEvent.click(confirm);
}

async function confirmPreviewReady(): Promise<void> {
  await waitFor(() => expect(screen.getByTestId("confirm-generate-button")).toBeEnabled());
  expect(screen.getByTestId("preflight-wire-fingerprint")).toBeInTheDocument();
}

function openMoreSettings() {
  const toggle = screen.getByRole("button", { name: /^更多设置$/ });
  if (toggle.getAttribute("aria-expanded") !== "true") fireEvent.click(toggle);
}

function directorDelegate(stage: "keyframe" | "video") {
  openMoreSettings();
  return screen.getByTestId(`delegate-${stage}-to-director`);
}

describe("ShotProductionActions", () => {
  it.each(["completed", "failed"])(
    "reconciles the same command when the server trace finishes as %s without a reload",
    async (terminalStatus) => {
      const scope = productionOperationScope(null, SHOT.project_id, SHOT.id, "image_keyframe");
      recordProductionOperation(scope, {
        operationKey: "same-command",
        planFingerprint: "a".repeat(64),
        stage: "image_keyframe",
        recordedAt: new Date().toISOString(),
        nodeRunId: "run",
      });
      let status = "running";
      const fetch = vi
        .spyOn(globalThis, "fetch")
        .mockImplementation((input) =>
          String(input).includes("/executions/receipt")
            ? json({ node_run_id: "run", status })
            : json([]),
        );
      const view = renderActions(
        [],
        [{ node_key: "keyframe", node_run_id: "run", status: "running" }],
      );
      await screen.findByTestId("shot-production-status");
      status = terminalStatus;
      view.rerender(
        <QueryClientProvider client={view.queryClient}>
          <ShotProductionActions
            projectId={SHOT.project_id}
            shot={SHOT}
            trace={[{ node_key: "keyframe", node_run_id: "run", status: terminalStatus }]}
          />
        </QueryClientProvider>,
      );
      await waitFor(() => expect(readProductionOperation(scope)).toBeNull());
      expect(screen.queryByTestId("shot-production-outcome-unknown")).not.toBeInTheDocument();
      if (terminalStatus === "failed") {
        expect(screen.getByTestId("shot-production-status")).toHaveAttribute("role", "alert");
        expect(screen.getByTestId("shot-production-status")).not.toHaveTextContent("候选中检查");
      }
      expect(fetch.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
    },
  );

  it("shows the configured but blocked model and always offers model selection", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(() => json([]));
    const { queryClient } = renderActions();
    await act(async () => {
      queryClient.setQueryData(queryKeys.model.executionPreflight(SHOT.project_id), {
        project_id: SHOT.project_id,
        ready: false,
        stages: [
          {
            stage: "image_keyframe",
            slot: "visual.keyframe",
            purpose: "keyframe",
            ready: false,
            source: "workspace_profile",
            requested_model_id: "agnes/agnes-image-2.5-flash",
            resolved_model_id: null,
            provider_model_binding_id: null,
            reason: "MODEL_OFFICIAL_EVIDENCE_GAP",
          },
        ],
      });
    });
    await waitFor(() =>
      expect(screen.getByTestId("production-preflight-image_keyframe")).toHaveTextContent(
        "agnes-image-2.5-flash",
      ),
    );
    expect(screen.getByTestId("production-preflight-image_keyframe")).toHaveTextContent("不可用");
    expect(screen.getByRole("button", { name: "选择或更换模型" })).toBeVisible();
    expect(screen.getByTestId("generate-keyframe")).toBeDisabled();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    window.localStorage.clear();
  });

  it("previews the selected connection-specific binding without changing project defaults or submitting", async () => {
    setSelectedWorkspaceId("workspace-for-override");
    const planned: string[] = [];
    const writes: string[] = [];
    const bindingId = "22222222-2222-4222-8222-222222222999";
    vi.spyOn(globalThis, "fetch").mockImplementation((url, init) => {
      const path = String(url);
      if (path.endsWith("/model-bindings")) {
        return json([
          {
            id: bindingId,
            model_id: "studio-model",
            connection_name: "Studio B",
            media_type: "image",
            enabled: true,
          },
        ]);
      }
      if (path.endsWith("/execution-plan")) {
        planned.push(JSON.parse(String(init?.body)).requested_binding_id);
        return json(planResponse());
      }
      if (init?.method && init.method !== "GET") writes.push(path);
      if (path.endsWith("/csrf")) return json({ csrf_token: "test" });
      return json([]);
    });
    try {
      renderActions();
      expect(screen.queryByLabelText("本次图片模型")).not.toBeInTheDocument();
      fireEvent.click(await screen.findByText("本次模型选择"));
      await selectValue(screen.getByLabelText("本次图片模型"), bindingId);
      fireEvent.click(screen.getByTestId("generate-keyframe"));
      await waitFor(() => expect(planned).toEqual([bindingId]));
      expect(writes).toEqual([]);
    } finally {
      setSelectedWorkspaceId(null);
    }
  });

  it.each(["network", "not_found"])(
    "keeps the original operation when receipt is %s and only rechecks on request",
    async (failure) => {
      const key = shotExecutionIdempotencyKey(SHOT.id, "a".repeat(64));
      const scope = productionOperationScope(null, SHOT.project_id, SHOT.id, "image_keyframe");
      recordProductionOperation(scope, {
        operationKey: key,
        planFingerprint: "a".repeat(64),
        stage: "image_keyframe",
        recordedAt: new Date().toISOString(),
        nodeRunId: null,
      });
      const receiptKeys: string[] = [];
      const posts: string[] = [];
      vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
        const url = String(input);
        if (init?.method === "POST") posts.push(url);
        if (url.includes("/executions/receipt")) {
          receiptKeys.push(
            new URL(url, "http://localhost").searchParams.get("idempotency_key") ?? "",
          );
          if (receiptKeys.length === 1)
            return failure === "network"
              ? Promise.reject(new TypeError("offline"))
              : json({ code: "NOT_FOUND" }, 404);
          return json({
            node_run_id: "existing-run",
            status: "running",
            plan_fingerprint: "a".repeat(64),
          });
        }
        return json({});
      });
      renderActions();
      const issue = await screen.findByTestId("receipt-reconciliation");
      await waitFor(() =>
        expect(issue).toHaveTextContent(failure === "network" ? "回执读取失败" : "暂时无法确认"),
      );
      expect(readProductionOperation(scope)?.operationKey).toBe(key);
      expect(screen.getByTestId("shot-primary-unknown")).toBeDisabled();
      fireEvent.click(screen.getByRole("button", { name: "重新核对状态" }));
      await waitFor(() =>
        expect(screen.getByTestId("shot-production-status")).toHaveAttribute(
          "data-status",
          "running",
        ),
      );
      expect(receiptKeys).toEqual([key, key]);
      expect(posts).toEqual([]);
    },
  );

  it("allows text-only video without a formal keyframe when T2V preflight is ready", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.includes("/execution-models/preflight?video_mode=text_to_video")) {
        return json({
          project_id: SHOT.project_id,
          ready: true,
          stages: [
            { stage: "image_keyframe", ready: true },
            {
              stage: "video",
              ready: true,
              resolved_model_id: "openai_compatible_media//models/MiniMax-H3-runtime",
              source: "project_profile",
            },
          ],
        });
      }
      return json({});
    });
    renderActions([], [], undefined, false);
    // Without a formal frame the default next step is the frame itself.
    expect(screen.queryByTestId("generate-video")).not.toBeInTheDocument();
    openMoreSettings();
    await selectValue(screen.getByLabelText("视频方式"), "text_to_video");
    await waitFor(() => expect(screen.getByTestId("generate-video")).toBeEnabled());
    expect(screen.getByTestId("production-stage-indicator")).toHaveTextContent(
      "视频生成 (仅用文字)",
    );
    expect(screen.queryByTestId("production-preflight-source-frame")).not.toBeInTheDocument();
    expect(directorDelegate("video")).toBeDisabled();
  });

  it("offers Ref2VA without a formal keyframe and freezes selected references", async () => {
    const calls: Array<{ url: string; body: Record<string, unknown> }> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
      calls.push({ url, body });
      if (url.includes("/execution-models/preflight?video_mode=omni_reference")) {
        return json({
          project_id: SHOT.project_id,
          ready: true,
          stages: [
            { stage: "image_keyframe", ready: true },
            {
              stage: "video",
              ready: true,
              resolved_model_id: "openai_compatible_media/H3",
              contract_display_name: "SGLang H3 多素材参考 (Ref2VA)",
              model_revision: "v2",
            },
          ],
        });
      }
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.endsWith("/execution-plan")) return json(planResponse());
      if (url.endsWith("/executions")) {
        return json({
          node_run_id: "33333333-3333-4333-8333-333333333333",
          status: "queued",
          plan_fingerprint: "a".repeat(64),
        });
      }
      return json({});
    });
    const reference: ShotExecutionReference = {
      binding_id: "binding-1",
      source: "private",
      purpose: "action",
      asset_version_id: "version-1",
      artifact_id: "artifact-1",
      resolution_mode: "current_formal",
      mime_type: "video/mp4",
      fingerprint: "hash-1",
    };
    renderActions([reference]);
    openMoreSettings();
    await selectValue(screen.getByLabelText("视频方式"), "omni_reference");
    await waitFor(() => expect(screen.getByTestId("generate-video")).toBeEnabled());
    expect(screen.getByTestId("production-preflight-video")).toHaveTextContent(
      "SGLang H3 多素材参考 (Ref2VA) · v2",
    );
    expect(directorDelegate("video")).toBeDisabled();
    fireEvent.click(screen.getByTestId("generate-video"));
    await waitFor(() =>
      expect(calls.some((call) => call.url.endsWith("/execution-plan"))).toBe(true),
    );
    const plan = calls.find((call) => call.url.endsWith("/execution-plan"));
    expect(plan?.body.mode_id).toBe("omni_reference");
    expect(plan?.body.references).toEqual([reference]);
  });

  it.each([
    ["尾帧生视频", "last_frame", null],
    ["首尾帧生视频", "first_last_frame", "formal-frame"],
  ])("freezes the saved last frame for %s", async (label, mode, formalFrame) => {
    const calls: Array<{ url: string; body: Record<string, unknown> }> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
      calls.push({ url, body });
      if (url.includes(`/execution-models/preflight?video_mode=${mode}`)) {
        return json({
          project_id: SHOT.project_id,
          ready: true,
          stages: [
            { stage: "image_keyframe", ready: true },
            { stage: "video", ready: true, resolved_model_id: "openai_compatible_media/H3" },
          ],
        });
      }
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.endsWith("/execution-plan")) return json(planResponse());
      return json({});
    });
    const lastFrame: ShotExecutionReference = {
      binding_id: "binding-last",
      source: "private",
      purpose: "last_frame",
      asset_version_id: "version-last",
      artifact_id: "artifact-last",
      resolution_mode: "current_formal",
      mime_type: "image/png",
      fingerprint: "hash-last",
    };
    const unrelated: ShotExecutionReference = {
      ...lastFrame,
      binding_id: "binding-style",
      source: "private",
      purpose: "style",
      artifact_id: "artifact-style",
    };
    renderActions([unrelated, lastFrame], [], undefined, true, formalFrame);
    expect(label).toBeTruthy();
    openMoreSettings();
    await selectValue(screen.getByLabelText("视频方式"), mode);
    await waitFor(() => expect(screen.getByTestId("generate-video")).toBeEnabled());
    fireEvent.click(screen.getByTestId("generate-video"));
    await waitFor(() =>
      expect(calls.some((call) => call.url.endsWith("/execution-plan"))).toBe(true),
    );
    const plan = calls.find((call) => call.url.endsWith("/execution-plan"));
    expect(plan?.body.mode_id).toBe(mode);
    expect(plan?.body.references).toEqual([lastFrame]);
  });

  it("invalidates preflight when a saved binding's stage scope changes", async () => {
    // N-09 (joint review): a binding refresh changes which references a plan
    // carries; the displayed plan must be invalidated instead of surviving
    // with a stale projection. The server re-verifies the fingerprint, this
    // is about not offering a stale confirmation view.
    const fetched: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      fetched.push(url);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.endsWith("/execution-plan")) return json(planResponse());
      return json({});
    });
    const reference: ShotExecutionReference = {
      binding_id: "binding-1",
      source: "private",
      purpose: "identity",
      asset_version_id: "version-1",
      artifact_id: "artifact-1",
      resolution_mode: "current_formal",
      mime_type: "image/png",
      fingerprint: "hash-1",
    };
    // Seed the saved bindings the way a completed fetch would (stage scope
    // "both" keeps the reference in the image plan).
    const bindingRow = {
      id: "binding-1",
      stage: "both",
      purpose: "identity",
      asset_id: "asset-1",
      asset_version_id: "version-1",
      artifact_id: "artifact-1",
      resolution_mode: "current_formal",
      label: "角色",
      sort_order: 0,
    };
    const { queryClient } = renderActions([reference], [], undefined, true, null, [bindingRow]);
    fireEvent.click(screen.getByRole("button", { name: "生成画面" }));
    await waitFor(() => expect(fetched.some((url) => url.endsWith("/execution-plan"))).toBe(true));
    await waitFor(() =>
      expect(screen.getByTestId("preflight-wire-fingerprint")).toBeInTheDocument(),
    );

    // Semantically identical binding data (new array identity, same scope):
    // the drawer must stay open.
    queryClient.setQueryData(queryKeys.asset.shotReferences(SHOT.project_id, SHOT.id), [
      { ...bindingRow },
    ]);
    await waitFor(() =>
      expect(screen.getByTestId("preflight-wire-fingerprint")).toBeInTheDocument(),
    );

    // The binding scope now excludes the image stage: the displayed plan is
    // invalidated with the binding semantics.
    queryClient.setQueryData(queryKeys.asset.shotReferences(SHOT.project_id, SHOT.id), [
      { ...bindingRow, stage: "video" },
    ]);
    await waitFor(() =>
      expect(screen.queryByTestId("preflight-wire-fingerprint")).not.toBeInTheDocument(),
    );
    expect(screen.getByTestId("confirm-generate-button")).toBeDisabled();
    expect(fetched.some((url) => url.endsWith("/executions"))).toBe(false);
  });

  it.each([
    { provider_model_binding_id: "new-binding" },
    { resolved_model_id: "other/image-model" },
    { model_revision: "v3" },
    { ready: false, reason: "MODEL_BINDING_MISSING" },
  ])("invalidates preflight after model resolution changes: %j", async (change) => {
    const calls: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      calls.push(url);
      if (url.endsWith("/execution-plan")) return json(planResponse());
      return json({});
    });
    const { queryClient } = renderActions();
    fireEvent.click(screen.getByTestId("generate-keyframe"));
    await confirmPreviewReady();
    const key = queryKeys.model.executionPreflight(SHOT.project_id);
    const current = queryClient.getQueryData<{ stages: Array<Record<string, unknown>> }>(key)!;
    await act(async () => {
      queryClient.setQueryData(key, {
        ...current,
        stages: current.stages.map((stage) => ({
          ...stage,
          contract_display_name: "Updated display name",
        })),
      });
    });
    expect(screen.getByTestId("confirm-generate-button")).toBeEnabled();
    await act(async () => {
      queryClient.setQueryData(key, {
        ...current,
        stages: current.stages.map((stage) =>
          stage.stage === "image_keyframe" ? { ...stage, ...change } : stage,
        ),
      });
    });
    await waitFor(() => expect(screen.getByTestId("confirm-generate-button")).toBeDisabled());
    expect(screen.queryByTestId("preflight-wire-fingerprint")).not.toBeInTheDocument();
    expect(calls.some((url) => url.endsWith("/executions"))).toBe(false);
    fireEvent.click(screen.getByTestId("inspect-shot-plan"));
    await confirmPreviewReady();
    expect(calls.filter((url) => url.endsWith("/execution-plan"))).toHaveLength(2);
  });

  it("keeps preflight for equivalent reference props after a parent render", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation((input) =>
      json(String(input).endsWith("/execution-plan") ? planResponse() : {}),
    );
    const { queryClient, rerender } = renderActions();
    fireEvent.click(screen.getByTestId("generate-keyframe"));
    await confirmPreviewReady();
    rerender(
      <QueryClientProvider client={queryClient}>
        <ShotProductionActions projectId={SHOT.project_id} shot={{ ...SHOT }} references={[]} />
      </QueryClientProvider>,
    );
    expect(screen.getByTestId("confirm-generate-button")).toBeEnabled();
  });

  it("discards a pending preflight response after a model change", async () => {
    let resolvePreview!: (response: Response) => void;
    const pendingPreview = new Promise<Response>((resolve) => {
      resolvePreview = resolve;
    });
    const calls: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      calls.push(url);
      return url.endsWith("/execution-plan") ? pendingPreview : json({});
    });
    const { queryClient } = renderActions();
    fireEvent.click(screen.getByTestId("inspect-shot-plan"));
    await waitFor(() => expect(calls.some((url) => url.endsWith("/execution-plan"))).toBe(true));
    const key = queryKeys.model.executionPreflight(SHOT.project_id);
    const current = queryClient.getQueryData<{ stages: Array<Record<string, unknown>> }>(key)!;
    await act(async () => {
      queryClient.setQueryData(key, {
        ...current,
        stages: current.stages.map((stage) => ({ ...stage, model_revision: "updated" })),
      });
    });
    await act(async () => {
      resolvePreview(await json(planResponse()));
    });
    await waitFor(() => expect(screen.getByTestId("inspect-shot-plan")).toBeEnabled());
    expect(screen.getByTestId("confirm-generate-button")).toBeDisabled();
    expect(screen.queryByTestId("preflight-wire-fingerprint")).not.toBeInTheDocument();
    expect(calls.some((url) => url.endsWith("/executions"))).toBe(false);
  });

  it("delegates one exact frozen plan to the Director runtime", async () => {
    const calls: Array<{ url: string; body: Record<string, unknown> }> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
      calls.push({ url, body });
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.endsWith("/execution-plan")) return json(planResponse());
      if (url.includes("/director/runtime/shots/") && url.endsWith("/executions")) {
        return json({
          id: "99999999-9999-4999-8999-999999999999",
          status: "queued",
        });
      }
      return json({});
    });
    const onDirectorDelegated = vi.fn();
    renderActions([], [], onDirectorDelegated);

    fireEvent.click(directorDelegate("keyframe"));
    const confirm = await screen.findByRole("button", { name: "确认委托导演" });
    await waitFor(() => expect(confirm).toBeEnabled());
    expect(calls.some((call) => call.url.endsWith("/executions"))).toBe(false);
    fireEvent.click(confirm);

    await waitFor(() => expect(onDirectorDelegated).toHaveBeenCalledOnce());
    const delegated = calls.find((call) => call.url.includes("/director/runtime/shots/"));
    expect(delegated?.url).toBe(
      `/api/v1/projects/${SHOT.project_id}/director/runtime/shots/${SHOT.id}/executions`,
    );
    expect(delegated?.body).toEqual({
      decision_id: expect.stringMatching(/^[0-9a-f-]{36}$/),
      authorization_expires_at: expect.any(String),
      max_steps: 6,
      execution: expect.objectContaining({
        stage: "image_keyframe",
        prompt: SHOT.image_prompt,
        expected_shot_version: SHOT.version,
        plan_fingerprint: "a".repeat(64),
        compiler_wire_fingerprint: "e".repeat(64),
        accepted_approximations: [],
      }),
    });
    expect(screen.getByTestId("shot-production-status")).toHaveTextContent("已交给导演执行");
    expect(
      calls.some(
        (call) =>
          call.url.endsWith(`/shots/${SHOT.id}/executions`) &&
          !call.url.includes("/director/runtime/"),
      ),
    ).toBe(false);
  });

  it("refuses Director delegation without a validated Compiler wire proof", async () => {
    const calls: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      calls.push(url);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.endsWith("/execution-plan")) {
        return json({ ...planResponse(), compiler_contract_preview: null });
      }
      return json({});
    });
    renderActions();
    fireEvent.click(directorDelegate("keyframe"));
    await screen.findByTestId("shot-execution-plan-preview");
    expect(screen.getByRole("button", { name: "确认委托导演" })).toBeDisabled();
    expect(calls.some((url) => url.includes("/director/runtime/shots/"))).toBe(false);
  });

  it("reuses the same Director decision after an uncertain response", async () => {
    const delegationBodies: Record<string, unknown>[] = [];
    let attempts = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.endsWith("/execution-plan")) return json(planResponse());
      if (url.includes("/director/runtime/shots/") && url.endsWith("/executions")) {
        delegationBodies.push(
          init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {},
        );
        attempts += 1;
        if (attempts === 1) return Promise.reject(new TypeError("response lost"));
        return json({
          id: "99999999-9999-4999-8999-999999999999",
          status: "queued",
        });
      }
      return json({});
    });
    renderActions();

    fireEvent.click(directorDelegate("keyframe"));
    let confirm = await screen.findByRole("button", { name: "确认委托导演" });
    await waitFor(() => expect(confirm).toBeEnabled());
    fireEvent.click(confirm);
    expect(await screen.findByTestId("shot-production-error")).toHaveTextContent("response lost");
    fireEvent.click(directorDelegate("keyframe"));
    confirm = await screen.findByRole("button", { name: "确认委托导演" });
    await waitFor(() => expect(confirm).toBeEnabled());
    fireEvent.click(confirm);
    await waitFor(() =>
      expect(screen.getByTestId("shot-production-status")).toHaveTextContent("已交给导演执行"),
    );

    expect(delegationBodies).toHaveLength(2);
    expect(delegationBodies[1]?.decision_id).toBe(delegationBodies[0]?.decision_id);
    expect(delegationBodies[1]?.authorization_expires_at).toBe(
      delegationBodies[0]?.authorization_expires_at,
    );
    expect(delegationBodies[0]?.authorization_expires_at).toEqual(expect.any(String));
  });

  it("freezes and dispatches the selected shot as an image keyframe", async () => {
    const calls: Array<{ url: string; method: string; body: Record<string, unknown> }> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
      calls.push({ url, method, body });
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.endsWith("/execution-plan")) {
        return json(planResponse());
      }
      if (url.includes("/executions/receipt")) {
        return json({ code: "NOT_FOUND", detail: "no receipt" }, 404);
      }
      if (url.endsWith("/executions")) {
        return json({
          node_run_id: "33333333-3333-4333-8333-333333333333",
          graph_id: "44444444-4444-4444-8444-444444444444",
          graph_version_id: "55555555-5555-4555-8555-555555555555",
          status: "queued",
          plan_fingerprint: "a".repeat(64),
        });
      }
      return json({});
    });

    renderActions();
    fireEvent.click(screen.getByRole("button", { name: "生成画面" }));
    await screen.findByTestId("confirm-generate-button");
    expect(calls.filter((call) => call.url.endsWith("/executions"))).toHaveLength(0);
    await confirmCurrentPreflight();

    await waitFor(() => expect(screen.getByTestId("shot-production-status")).toBeInTheDocument());
    const plan = calls.find((call) => call.url.endsWith("/execution-plan"));
    const execution = calls.find((call) => call.url.endsWith("/executions"));
    expect(plan?.method).toBe("POST");
    expect(execution?.method).toBe("POST");
    expect(plan?.url).toContain(`/projects/${SHOT.project_id}/shots/${SHOT.id}/`);
    expect(plan?.body).toMatchObject({
      stage: "image_keyframe",
      prompt: SHOT.image_prompt,
      mode_id: "text_to_image",
      expected_shot_version: SHOT.version,
    });
    expect(plan?.body.semantic_intent).toEqual({});
    expect(execution?.body).toMatchObject({
      stage: "image_keyframe",
      plan_fingerprint: "a".repeat(64),
      accepted_approximations: [],
    });
    expect(screen.getByTestId("shot-execution-plan-preview")).toHaveAttribute(
      "data-delivery",
      "exact",
    );
    expect(screen.getByTestId("shot-execution-plan-model")).toHaveTextContent("执行模型：");
    // The stored `provider/model` id is contract data: the surface shows the
    // catalogue display name (or a neutral phrase when it is unknown) and keeps
    // the id inside the collapsed diagnostics block.
    expect(screen.getByTestId("shot-execution-plan-model")).not.toHaveTextContent(
      "agnes/agnes-image-2.1-flash",
    );
    expect(screen.getByTestId("shot-execution-plan-diagnostics")).toHaveTextContent(
      "agnes/agnes-image-2.1-flash",
    );
    expect(screen.getByTestId("shot-production-status")).toHaveTextContent("已排队");
  });

  it("leads with the frame and offers no video action before a formal keyframe exists", () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    renderActions();
    expect(screen.getByTestId("shot-production-actions")).toHaveAttribute(
      "data-next-action",
      "generate_keyframe",
    );
    expect(screen.getByTestId("generate-keyframe")).toHaveTextContent("生成画面");
    expect(screen.queryByRole("button", { name: "生成视频" })).not.toBeInTheDocument();
    openMoreSettings();
    expect(screen.getByText("视频从正式画面开始，不会自动改用其他图片。")).toBeInTheDocument();
    expect(fetchSpy).not.toHaveBeenCalledWith(
      expect.stringContaining("/execution-plan"),
      expect.anything(),
    );
  });

  it("carries the same concrete references through plan and execution", async () => {
    const calls: Array<{ url: string; method: string; body: Record<string, unknown> }> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
      calls.push({ url, method, body });
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.endsWith("/execution-plan")) {
        return json(planResponse({ fingerprint: "b".repeat(64) }));
      }
      if (url.includes("/executions/receipt")) {
        return json({ code: "NOT_FOUND", detail: "no receipt" }, 404);
      }
      if (url.endsWith("/executions")) {
        return json({
          node_run_id: "33333333-3333-4333-8333-333333333333",
          graph_id: "44444444-4444-4444-8444-444444444444",
          graph_version_id: "55555555-5555-4555-8555-555555555555",
          status: "queued",
          plan_fingerprint: "b".repeat(64),
        });
      }
      return json({});
    });

    const reference: ShotExecutionReference = {
      binding_id: "binding-1",
      source: "private",
      purpose: "identity",
      asset_version_id: "version-1",
      artifact_id: "artifact-1",
      resolution_mode: "current_formal",
      mime_type: "image/png",
      fingerprint: "artifact-fingerprint",
    };
    renderActions([reference]);
    fireEvent.click(screen.getByRole("button", { name: "生成画面" }));
    await confirmCurrentPreflight();

    await waitFor(() => expect(screen.getByTestId("shot-production-status")).toBeInTheDocument());
    const plan = calls.find((call) => call.url.endsWith("/execution-plan"));
    const execution = calls.find((call) => call.url.endsWith("/executions"));
    expect(plan?.body.references).toEqual([reference]);
    expect(execution?.body.references).toEqual([reference]);
  });

  it("shows an approximate plan and dispatches only after a second accepted preview", async () => {
    const calls: Array<{ url: string; body: Record<string, unknown> }> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
      calls.push({ url, body });
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.endsWith("/execution-plan")) {
        return json(
          planResponse({
            fingerprint: body.accept_approximations ? "b".repeat(64) : "a".repeat(64),
            delivery: "approximate",
            accepted: body.accept_approximations ? ["style"] : [],
          }),
        );
      }
      if (url.includes("/executions/receipt")) {
        return json({ code: "NOT_FOUND", detail: "no receipt" }, 404);
      }
      if (url.endsWith("/executions")) {
        return json({
          node_run_id: "33333333-3333-4333-8333-333333333333",
          graph_id: "44444444-4444-4444-8444-444444444444",
          graph_version_id: "55555555-5555-4555-8555-555555555555",
          status: "queued",
          plan_fingerprint: "b".repeat(64),
        });
      }
      return json({});
    });

    renderActions();
    fireEvent.click(screen.getByRole("button", { name: "生成画面" }));

    const preview = await screen.findByTestId("shot-execution-plan-preview");
    expect(preview).toHaveAttribute("data-delivery", "approximate");
    expect(calls.filter((call) => call.url.endsWith("/executions"))).toHaveLength(0);
    fireEvent.click(screen.getByTestId("confirm-shot-execution-approximation"));
    await confirmCurrentPreflight();

    await screen.findByTestId("shot-production-status");
    const previews = calls.filter((call) => call.url.endsWith("/execution-plan"));
    expect(previews).toHaveLength(2);
    expect(previews[0]?.body.accept_approximations).toBe(false);
    expect(previews[1]?.body.accept_approximations).toBe(true);
    const execution = calls.find((call) => call.url.endsWith("/executions"));
    expect(execution?.body).toMatchObject({
      accept_approximations: true,
      accepted_approximations: ["style"],
      plan_fingerprint: "b".repeat(64),
    });
  });

  it("does not dispatch when model identity changes during approximation confirmation", async () => {
    let previews = 0;
    const calls: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      calls.push(url);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.endsWith("/execution-plan")) {
        previews += 1;
        return json(
          planResponse({
            fingerprint: (previews === 1 ? "a" : "b").repeat(64),
            delivery: "approximate",
            accepted: previews === 1 ? [] : ["style"],
            modelId: previews === 1 ? "agnes/model-one" : "agnes/model-two",
          }),
        );
      }
      return json({});
    });

    renderActions();
    fireEvent.click(screen.getByRole("button", { name: "生成画面" }));
    fireEvent.click(await screen.findByTestId("confirm-shot-execution-approximation"));

    expect(await screen.findByTestId("shot-production-error")).toHaveTextContent(
      "模型、引用或创作意图在确认期间已变化",
    );
    expect(calls.filter((url) => url.endsWith("/executions"))).toHaveLength(0);
  });

  it("shows unsupported and never dispatches a fatal capability gap", async () => {
    const calls: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      calls.push(url);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.endsWith("/execution-plan")) {
        return json(
          {
            code: "VALIDATION_ERROR",
            detail: "workbench plan has capability gaps: unsupported reference",
          },
          422,
        );
      }
      return json({});
    });

    renderActions();
    fireEvent.click(screen.getByRole("button", { name: "生成画面" }));

    expect(await screen.findByTestId("shot-execution-plan-preview")).toHaveAttribute(
      "data-delivery",
      "unsupported",
    );
    expect(calls.filter((url) => url.endsWith("/executions"))).toHaveLength(0);
  });

  it("keeps an uncertain paid create in storage and refuses an automatic retry", async () => {
    const executions: Array<{ body: Record<string, unknown>; key: string | undefined }> = [];
    let attempts = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.endsWith("/execution-plan")) return json(planResponse());
      if (url.includes("/executions/receipt")) {
        return json({ code: "NOT_FOUND", detail: "no receipt" }, 404);
      }
      if (url.endsWith("/executions")) {
        const headers = (init?.headers ?? {}) as Record<string, string>;
        executions.push({ body, key: headers["Idempotency-Key"] });
        attempts += 1;
        if (attempts === 1) return Promise.reject(new TypeError("response lost"));
        return json({
          node_run_id: "33333333-3333-4333-8333-333333333333",
          graph_id: "44444444-4444-4444-8444-444444444444",
          graph_version_id: "55555555-5555-4555-8555-555555555555",
          status: "queued",
          plan_fingerprint: "a".repeat(64),
        });
      }
      return json({});
    });

    renderActions();
    fireEvent.click(screen.getByRole("button", { name: "生成画面" }));
    await confirmCurrentPreflight();
    expect(await screen.findByTestId("shot-production-error")).toHaveTextContent("response lost");
    expect(executions).toHaveLength(1);
    const stored = readProductionOperation(
      productionOperationScope(null, SHOT.project_id, SHOT.id, "image_keyframe"),
    );
    expect(stored?.operationKey).toBe(executions[0]?.key);
    expect(executions[0]?.key).toContain(`shot:${SHOT.id}:`);
    expect(screen.getByTestId("shot-primary-unknown")).toBeDisabled();
  });

  it("does not consult paid execution receipt or submit before the user confirms", async () => {
    const posted: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.endsWith("/execution-plan")) return json(planResponse());
      if (url.includes("/executions/receipt")) {
        return json({
          node_run_id: "33333333-3333-4333-8333-333333333333",
          graph_id: "44444444-4444-4444-8444-444444444444",
          graph_version_id: "55555555-5555-4555-8555-555555555555",
          status: "running",
          plan_fingerprint: "a".repeat(64),
        });
      }
      if (init?.method === "POST" && url.endsWith("/executions")) {
        posted.push(url);
        return json({});
      }
      return json({});
    });

    renderActions();
    fireEvent.click(screen.getByRole("button", { name: "生成画面" }));
    await screen.findByTestId("confirm-generate-button");
    expect(posted).toHaveLength(0);
    expect(screen.queryByTestId("shot-production-status")).not.toBeInTheDocument();
  });

  it("gives repeated explicit creation of the same plan distinct command identities", async () => {
    const keys: Array<string | undefined> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.endsWith("/execution-plan")) {
        return json(planResponse({ fingerprint: "a".repeat(64) }));
      }
      if (url.includes("/executions/receipt")) {
        return json({ code: "NOT_FOUND", detail: "no receipt" }, 404);
      }
      if (url.endsWith("/executions")) {
        const headers = (init?.headers ?? {}) as Record<string, string>;
        keys.push(headers["Idempotency-Key"]);
        return json({
          node_run_id: "33333333-3333-4333-8333-333333333333",
          graph_id: "44444444-4444-4444-8444-444444444444",
          graph_version_id: "55555555-5555-4555-8555-555555555555",
          // The second explicit create is offered only after the preceding
          // operation has actually reached a terminal state.
          status: "completed",
          plan_fingerprint: "a".repeat(64),
        });
      }
      return json({});
    });

    renderActions();
    fireEvent.click(screen.getByRole("button", { name: "生成画面" }));
    await confirmCurrentPreflight();
    await waitFor(() => expect(keys).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: "生成画面" }));
    await confirmCurrentPreflight();
    await waitFor(() => expect(keys).toHaveLength(2));

    expect(keys[1]).not.toBe(keys[0]);
    expect(keys.every((key) => key?.includes(SHOT.id))).toBe(true);
  });

  it("keeps the command key inside the backend idempotency column limit", () => {
    // The server stores `workbench:<stage>:<this key>` and never rewrites a
    // caller key that already fits, so the composed value must stay within
    // NodeRun.idempotency_key instead of falling back to a hashed key.
    const key = shotExecutionIdempotencyKey(SHOT.id, "a".repeat(64));
    expect(`workbench:image_keyframe:${key}`.length).toBeLessThanOrEqual(160);
    expect(key).toBe(`shot:${SHOT.id}:${"a".repeat(64)}`);
    const newCommand = shotExecutionIdempotencyKey(
      SHOT.id,
      "a".repeat(64),
      "11111111-aaaa-4444-9999-111111111111",
    );
    expect(`workbench:image_keyframe:${newCommand}`.length).toBeLessThanOrEqual(160);
    expect(newCommand).toBe(
      shotExecutionIdempotencyKey(SHOT.id, "a".repeat(64), "11111111-aaaa-4444-9999-111111111111"),
    );
    expect(newCommand).not.toBe(
      shotExecutionIdempotencyKey(SHOT.id, "a".repeat(64), "22222222-bbbb-4444-9999-222222222222"),
    );
  });

  it("adopts the running operation after a page reload instead of resubmitting", async () => {
    const posted: string[] = [];
    const receiptKeys: string[] = [];
    const key = shotExecutionIdempotencyKey(SHOT.id, "a".repeat(64));
    recordProductionOperation(
      productionOperationScope(null, SHOT.project_id, SHOT.id, "image_keyframe"),
      {
        operationKey: key,
        planFingerprint: "a".repeat(64),
        stage: "image_keyframe",
        recordedAt: new Date().toISOString(),
        nodeRunId: null,
      },
    );
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.includes("/executions/receipt")) {
        receiptKeys.push(
          new URL(url, "http://localhost").searchParams.get("idempotency_key") ?? "",
        );
        return json({
          node_run_id: "33333333-3333-4333-8333-333333333333",
          graph_id: "44444444-4444-4444-8444-444444444444",
          graph_version_id: "55555555-5555-4555-8555-555555555555",
          status: "running",
          plan_fingerprint: "a".repeat(64),
        });
      }
      if (init?.method === "POST" && url.endsWith("/executions")) {
        posted.push(url);
        return json({});
      }
      return json({});
    });

    renderActions();

    await waitFor(() =>
      expect(screen.getByTestId("shot-production-status")).toHaveAttribute(
        "data-status",
        "running",
      ),
    );
    expect(receiptKeys).toContain(key);
    expect(posted).toHaveLength(0);
    // A still-running operation must stay recoverable after this reload.
    expect(
      readProductionOperation(
        productionOperationScope(null, SHOT.project_id, SHOT.id, "image_keyframe"),
      ),
    ).not.toBeNull();
  });

  it("forgets a finished explicitly confirmed operation before a later open", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.endsWith("/execution-plan")) return json(planResponse());
      if (url.includes("/executions/receipt")) {
        return json({ code: "NOT_FOUND", detail: "no receipt" }, 404);
      }
      if (url.endsWith("/executions")) {
        return json({
          node_run_id: "33333333-3333-4333-8333-333333333333",
          graph_id: "44444444-4444-4444-8444-444444444444",
          graph_version_id: "55555555-5555-4555-8555-555555555555",
          status: "completed",
          plan_fingerprint: "a".repeat(64),
        });
      }
      return json({});
    });

    renderActions();
    fireEvent.click(screen.getByRole("button", { name: "生成画面" }));
    await confirmCurrentPreflight();

    await waitFor(() =>
      expect(screen.getByTestId("shot-production-status")).toHaveAttribute(
        "data-status",
        "completed",
      ),
    );
    expect(
      readProductionOperation(
        productionOperationScope(null, SHOT.project_id, SHOT.id, "image_keyframe"),
      ),
    ).toBeNull();
  });

  it("pauses production and asks for reconciliation when the outcome is unknown", () => {
    renderActions(
      [],
      [
        {
          node_run_id: "run-unknown",
          node_key: "keyframe",
          status: "failed",
          operation_outcome_unknown: true,
        },
      ],
    );

    // The primary action reports the unknown state instead of offering a retry.
    expect(screen.getByTestId("shot-primary-unknown")).toBeDisabled();
    expect(screen.getByTestId("shot-primary-unknown")).toHaveTextContent("状态待同步");
    expect(screen.queryByTestId("generate-keyframe")).not.toBeInTheDocument();
    expect(screen.queryByTestId("secondary-generate-keyframe")).not.toBeInTheDocument();
    expect(directorDelegate("keyframe")).toBeDisabled();
    expect(screen.getByTestId("shot-production-outcome-unknown")).toHaveTextContent("以免重复计费");
    // Video remains blocked by the independent formal-keyframe prerequisite.
    expect(screen.queryByTestId("generate-video")).not.toBeInTheDocument();
  });

  it("keeps AUTO unavailable with an explanation when the runtime engine is not enabled", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.endsWith("/director/capabilities")) {
        return json({
          effective_engine: "legacy",
          runtime_turns_available: false,
          blocker_code: "DIRECTOR_RUNTIME_NOT_ENABLED",
          blocker_message:
            "当前部署的导演引擎为 legacy；自动（AUTO）导演轮次需要经过验证的 langgraph 引擎。",
          manual_production_available: true,
          checkpoint_configured: false,
        });
      }
      return json({});
    });

    renderActions();

    await waitFor(() => expect(directorDelegate("keyframe")).toBeDisabled());
    expect(directorDelegate("video")).toBeDisabled();
    expect(screen.getByTestId("shot-production-director-blocked")).toHaveTextContent("legacy");
    // Manual generation stays available: MANUAL never depends on the Director.
    expect(screen.getByTestId("generate-keyframe")).toBeEnabled();
    expect(screen.queryByTestId("generate-video")).not.toBeInTheDocument();
  });

  it("keeps the AUTO path open when the runtime reports itself available", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.endsWith("/director/capabilities")) {
        return json({
          effective_engine: "langgraph",
          runtime_turns_available: true,
          blocker_code: null,
          blocker_message: null,
          manual_production_available: true,
          checkpoint_configured: true,
        });
      }
      return json({});
    });

    renderActions();

    await waitFor(() => expect(directorDelegate("keyframe")).toBeEnabled());
    expect(screen.queryByTestId("shot-production-director-blocked")).not.toBeInTheDocument();
  });

  it("does not hide the manual path when the capability read itself fails", () => {
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.endsWith("/director/capabilities")) {
        return json({ code: "NOT_FOUND", detail: "missing" }, 404);
      }
      return json({});
    });

    renderActions();

    expect(screen.getByTestId("generate-keyframe")).toBeEnabled();
    expect(screen.queryByTestId("shot-production-director-blocked")).not.toBeInTheDocument();
  });

  it("shows template recommendations as suggestions that do not affect this execution", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.endsWith("/execution-plan")) {
        const preview = planResponse();
        return json({
          ...preview,
          plan: {
            ...preview.plan,
            pending_suggestions: [
              {
                key: "style:cinematic_realism_v1",
                label: "cinematic_realism_v1",
                source: "template_recommendation",
                reason: "模板选定的风格只写入项目创作档案，本次执行未使用它。",
              },
              {
                key: "genre:short_drama_romance_v1",
                label: "short_drama_romance_v1",
                source: "template_recommendation",
                reason: "题材仅作为项目档案记录；它不参与执行计划。",
              },
            ],
          },
        });
      }
      if (url.endsWith("/executions")) {
        return json({
          node_run_id: "33333333-3333-4333-8333-333333333333",
          graph_id: "44444444-4444-4444-8444-444444444444",
          graph_version_id: "55555555-5555-4555-8555-555555555555",
          status: "queued",
          plan_fingerprint: "a".repeat(64),
        });
      }
      if (url.includes("/executions/receipt")) {
        return json({ code: "NOT_FOUND", detail: "no receipt" }, 404);
      }
      return json({});
    });

    renderActions();
    fireEvent.click(screen.getByRole("button", { name: "生成画面" }));

    const suggestions = await screen.findByTestId("shot-execution-plan-suggestions");
    expect(suggestions).toHaveTextContent("本次不会使用");
    expect(screen.getByTestId("plan-suggestion-style:cinematic_realism_v1")).toHaveTextContent(
      "未使用",
    );
    expect(screen.getByTestId("plan-suggestion-genre:short_drama_romance_v1")).toHaveTextContent(
      "不参与执行计划",
    );
    // Suggestions are advisory: they neither block confirmation nor start a
    // paid create without the explicit second click.
    expect(screen.queryByTestId("shot-production-status")).not.toBeInTheDocument();
    await confirmCurrentPreflight();
    await waitFor(() => expect(screen.getByTestId("shot-production-status")).toBeInTheDocument());
  });

  it("does not claim suggestions when the plan has none", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.endsWith("/execution-plan")) return json(planResponse());
      if (url.includes("/executions/receipt")) {
        return json({ code: "NOT_FOUND", detail: "no receipt" }, 404);
      }
      return json({
        node_run_id: "33333333-3333-4333-8333-333333333333",
        graph_id: "44444444-4444-4444-8444-444444444444",
        graph_version_id: "55555555-5555-4555-8555-555555555555",
        status: "queued",
        plan_fingerprint: "a".repeat(64),
      });
    });

    renderActions();
    fireEvent.click(screen.getByRole("button", { name: "生成画面" }));

    await screen.findByTestId("shot-execution-plan-preview");
    expect(screen.queryByTestId("shot-execution-plan-suggestions")).not.toBeInTheDocument();
  });

  it("disables only the active server stage and ignores an older attempt", () => {
    renderActions(
      [],
      [
        { node_run_id: "run-new", node_key: "keyframe", status: "running" },
        { node_run_id: "run-old", node_key: "keyframe", status: "failed" },
      ],
    );

    // The running stage occupies the primary action; nothing can resubmit it.
    expect(screen.getByTestId("shot-primary-running")).toBeDisabled();
    expect(screen.getByTestId("shot-primary-running")).toHaveTextContent("画面生成中");
    expect(screen.queryByTestId("generate-keyframe")).not.toBeInTheDocument();
    expect(screen.queryByTestId("generate-video")).not.toBeInTheDocument();
  });

  it("treats a newer terminal retry as effective over an older active attempt", () => {
    renderActions(
      [],
      [
        { node_run_id: "run-new", node_key: "keyframe", status: "completed" },
        { node_run_id: "run-old", node_key: "keyframe", status: "running" },
      ],
    );

    expect(screen.getByTestId("generate-keyframe")).toBeEnabled();
    expect(screen.getByTestId("generate-keyframe")).toHaveTextContent("生成画面");
    expect(screen.queryByTestId("shot-primary-running")).not.toBeInTheDocument();
  });
});
