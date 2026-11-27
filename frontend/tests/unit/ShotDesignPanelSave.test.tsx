import { selectValue } from "./selectValue";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { createRef, useLayoutEffect } from "react";

import {
  ShotDesignPanel,
  type ShotDesignDraft,
  type ShotDesignPanelHandle,
} from "../../src/features/shots/ShotDesignPanel";
import type { ShotLite } from "../../src/features/shots/api";

const PROJECT_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";

const SHOT = {
  id: "11111111-1111-4111-8111-111111111111",
  project_id: PROJECT_ID,
  scene_id: "22222222-2222-4222-8222-222222222222",
  shot_number: 1,
  shot_type: "medium",
  camera_move: "static",
  visual_description: "A waits",
  dialogue: "",
  duration_seconds: "3",
  status: "draft",
  sort_order: 1,
  version: 4,
  director_state: { framing: "medium" },
  image_prompt: "server image prompt",
  video_prompt: "server video prompt",
  formal_keyframe_artifact_id: null,
  formal_video_artifact_id: null,
  formal_composite_artifact_id: null,
} as unknown as ShotLite;

function json(body: unknown, status = 200) {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    }),
  );
}

function renderPanel(applyDraft?: ShotDesignDraft) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const onSaved = vi.fn();
  const handle = createRef<ShotDesignPanelHandle>();
  const view = render(
    <QueryClientProvider client={queryClient}>
      <ShotDesignPanel
        ref={handle}
        projectId={PROJECT_ID}
        shot={SHOT}
        onSaved={onSaved}
        applyDraft={applyDraft}
        promptsOpen
      />
    </QueryClientProvider>,
  );
  return {
    onSaved,
    handle,
    rerenderShot: (shot: ShotLite) =>
      view.rerender(
        <QueryClientProvider client={queryClient}>
          <ShotDesignPanel
            ref={handle}
            projectId={PROJECT_ID}
            shot={shot}
            onSaved={onSaved}
            promptsOpen
          />
        </QueryClientProvider>,
      ),
  };
}

function editImagePrompt(value: string) {
  fireEvent.change(screen.getByLabelText("图片提示词"), { target: { value } });
}

it("sends the accepted suggestion identity with the single explicit design save", async () => {
  const suggestion = {
    turn_id: "11111111-1111-4111-8111-111111111115",
    output_hash: "b".repeat(64),
  };
  const requests: unknown[] = [];
  const fetch = vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
    const path = String(input);
    if (path.endsWith("/auth/csrf")) return json({ csrf_token: "test" });
    if (path.endsWith("/design")) requests.push(JSON.parse(String(init?.body)));
    return json({});
  });
  try {
    const { onSaved } = renderPanel({
      image_prompt: "accepted image prompt",
      video_prompt: SHOT.video_prompt ?? "",
      director_state: SHOT.director_state ?? {},
      suggestion,
    });
    await waitFor(() =>
      expect(screen.getByLabelText("图片提示词")).toHaveValue("accepted image prompt"),
    );
    editImagePrompt("accepted and edited by owner");
    expect(requests).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "保存镜头" }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
    expect(requests).toEqual([
      expect.objectContaining({
        expected_version: SHOT.version,
        image_prompt: "accepted and edited by owner",
        suggestion,
      }),
    ]);
  } finally {
    fetch.mockRestore();
  }
});

describe("ShotDesignPanel identity changes", () => {
  afterEach(() => vi.restoreAllMocks());

  it("commits the selected project's fields immediately while keeping the form DOM mounted", () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(() => json({}));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const observations: Array<{ scope: string; visual: string; dialogue: string }> = [];
    function FirstCommit({ scope }: { scope: string }) {
      useLayoutEffect(() => {
        observations.push({
          scope,
          visual: (screen.getByLabelText("画面描述") as HTMLTextAreaElement).value,
          dialogue: (screen.getByLabelText("对白／旁白文本") as HTMLTextAreaElement).value,
        });
      }, [scope]);
      return null;
    }
    const panel = (shot: ShotLite) => (
      <QueryClientProvider client={client}>
        <ShotDesignPanel
          projectId={shot.project_id}
          shot={shot}
          production={() => <FirstCommit scope={`${shot.project_id}:${shot.id}`} />}
        />
      </QueryClientProvider>
    );
    const second = {
      ...SHOT,
      project_id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
      visual_description: "B enters",
      dialogue: "B speaks",
    };
    const view = render(panel(SHOT));
    const visual = screen.getByLabelText("画面描述");
    fireEvent.change(visual, { target: { value: "unsaved A" } });
    view.rerender(panel(second));
    expect(screen.getByLabelText("画面描述")).toBe(visual);
    view.rerender(panel({ ...SHOT, version: 7, visual_description: "latest A" }));
    expect(screen.getByLabelText("画面描述")).toBe(visual);
    expect(observations).toEqual([
      { scope: `${PROJECT_ID}:${SHOT.id}`, visual: "A waits", dialogue: "" },
      { scope: `${second.project_id}:${SHOT.id}`, visual: "B enters", dialogue: "B speaks" },
      { scope: `${PROJECT_ID}:${SHOT.id}`, visual: "latest A", dialogue: "" },
    ]);
  });

  it("keeps later A edits and the new baseline if the first A save returns after A→B→A", async () => {
    let finishSave: ((response: Response) => void) | undefined;
    const savedBodies: Array<{ expected_version: number; image_prompt: string }> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "test" });
      if (url.endsWith("/design") && init?.method === "PATCH") {
        savedBodies.push(JSON.parse(String(init.body)));
        if (savedBodies.length === 1) {
          return new Promise((resolve) => {
            finishSave = resolve;
          });
        }
      }
      return json({});
    });
    const { rerenderShot, onSaved } = renderPanel();
    editImagePrompt("sent from A's first visit");
    fireEvent.click(screen.getByTestId("save-shot-design"));
    await waitFor(() => expect(finishSave).toBeDefined());

    rerenderShot({ ...SHOT, id: "shot-b", image_prompt: "B server prompt" });
    expect(screen.getByLabelText("图片提示词")).toHaveValue("B server prompt");
    editImagePrompt("B local prompt");
    expect(screen.getByTestId("save-shot-design")).toBeEnabled();
    rerenderShot({ ...SHOT, version: 6, image_prompt: "A v6" });
    editImagePrompt("edited on A's return");
    await act(async () => finishSave?.(await json({ ...SHOT, version: 5 })));
    expect(onSaved).not.toHaveBeenCalled();
    expect(screen.queryByTestId("shot-design-message")).not.toBeInTheDocument();
    expect(screen.getByLabelText("图片提示词")).toHaveValue("edited on A's return");

    fireEvent.click(screen.getByTestId("save-shot-design"));
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
    expect(savedBodies).toMatchObject([
      { expected_version: 4, image_prompt: "sent from A's first visit" },
      { expected_version: 6, image_prompt: "edited on A's return" },
    ]);
  });

  it("ignores the first A reload after A→B→A even when its response version is higher", async () => {
    let finishReload: ((response: Response) => void) | undefined;
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "test" });
      if (url.endsWith("/design") && init?.method === "PATCH") {
        return json({ detail: { code: "CONFLICT", message: "stale" } }, 409);
      }
      if (url.endsWith("/workbench")) {
        return new Promise((resolve) => {
          finishReload = resolve;
        });
      }
      return json({});
    });
    const { rerenderShot, onSaved } = renderPanel();
    editImagePrompt("original A draft");
    fireEvent.click(screen.getByTestId("save-shot-design"));
    fireEvent.click(await screen.findByTestId("shot-design-reload-server"));
    await waitFor(() => expect(finishReload).toBeDefined());
    rerenderShot({ ...SHOT, id: "shot-b", image_prompt: "B server prompt" });
    rerenderShot({ ...SHOT, version: 7, image_prompt: "A newer baseline" });
    editImagePrompt("A newer draft");
    await act(async () =>
      finishReload?.(
        await json({
          shot: {
            ...SHOT,
            version: 8,
            image_prompt: "old visit readback",
            visual_description: "old A",
          },
        }),
      ),
    );
    expect(onSaved).not.toHaveBeenCalled();
    expect(screen.getByLabelText("图片提示词")).toHaveValue("A newer draft");
    expect(screen.getByLabelText("画面描述")).toHaveValue("A waits");
    expect(screen.queryByTestId("shot-design-message")).not.toBeInTheDocument();
  });
});

describe("ShotDesignPanel save feedback", () => {
  afterEach(() => vi.restoreAllMocks());

  it("defers closed plain-text prompt controls and still gates unresolved mentions", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation((input) =>
      String(input).endsWith("/auth/csrf") ? json({ csrf_token: "test" }) : json([]),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const panel = (shot: ShotLite) => (
      <QueryClientProvider client={client}>
        <ShotDesignPanel
          projectId={PROJECT_ID}
          shot={shot}
          promptsOpen={false}
          production={(control) => (
            <button type="button" disabled={!control.promptReferencesReady.image_keyframe}>
              生成预检
            </button>
          )}
        />
      </QueryClientProvider>
    );
    const view = render(panel(SHOT));
    const preflight = screen.getByRole("button", { name: "生成预检" });
    expect(screen.queryByLabelText("图片提示词")).not.toBeInTheDocument();
    expect(preflight).toBeEnabled();

    view.rerender(panel({ ...SHOT, version: 5, image_prompt: "@不存在的参考" }));
    const prompt = await screen.findByLabelText("图片提示词");
    expect(prompt).not.toBeVisible();
    expect(prompt).toHaveValue("@不存在的参考");
    expect(preflight).toBeDisabled();
  });

  it("shows the saved version when the draft matches the server value", () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(() => json({}));
    renderPanel();

    expect(screen.getByTestId("shot-design-saved-state")).toHaveTextContent("已保存 v4");
    expect(screen.queryByTestId("shot-design-dirty")).not.toBeInTheDocument();
  });

  it("distinguishes an unsaved draft from the saved server version", () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(() => json({}));
    renderPanel();

    editImagePrompt("local draft prompt");

    expect(screen.getByTestId("shot-design-dirty")).toBeInTheDocument();
    expect(screen.queryByTestId("shot-design-saved-state")).not.toBeInTheDocument();
  });

  it("adopts an explicitly applied external proposal through the refreshed server fact", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(() => json({}));
    const { handle, rerenderShot, onSaved } = renderPanel();
    expect(handle.current?.acceptExternalSave()).toBe(true);
    rerenderShot({ ...SHOT, version: 5, image_prompt: "approved agent proposal" });
    await waitFor(() =>
      expect(screen.getByLabelText("图片提示词")).toHaveValue("approved agent proposal"),
    );
    expect(screen.getByTestId("shot-design-saved-state")).toHaveTextContent("已保存 v5");
    expect(screen.queryByTestId("shot-design-conflict")).not.toBeInTheDocument();
    expect(onSaved).not.toHaveBeenCalled();
  });

  it.each(["图片提示词", "画面描述"])(
    "preserves a new %s edit made while external adoption waits for refetch",
    async (label) => {
      vi.spyOn(globalThis, "fetch").mockImplementation(() => json({}));
      const { handle, rerenderShot } = renderPanel();
      expect(handle.current?.acceptExternalSave()).toBe(true);
      fireEvent.change(screen.getByLabelText(label), { target: { value: "new local input" } });
      expect(handle.current?.acceptExternalSave()).toBe(false);
      rerenderShot({ ...SHOT, version: 5, image_prompt: "approved agent proposal" });
      expect(screen.getByLabelText(label)).toHaveValue("new local input");
      expect(screen.getByTestId("shot-design-dirty")).toBeInTheDocument();
      expect(screen.getByTestId("shot-design-conflict")).toHaveTextContent("本地 v4");
    },
  );

  it("saves model options through the design gate and reloads the saved Shot values", async () => {
    let savedState: Record<string, unknown> | undefined;
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.includes("model-capabilities"))
        return json({
          report: { model_id: "test/video", manifest_hash: "a".repeat(64) },
          generation_options: {
            duration_seconds: {
              parameter: {
                type: "integer",
                enum: [5, 8],
                required: false,
                sensitive: false,
                deprecated: false,
              },
              editable: true,
              inherited_value: 5,
              inherited_source: "contract_default",
            },
          },
        });
      if (init?.method === "PATCH") {
        expect(url).toContain(`/shots/${SHOT.id}/design`);
        const body = JSON.parse(String(init.body));
        expect(body.expected_version).toBe(4);
        savedState = body.director_state;
        return json({ ...SHOT, director_state: savedState, version: 5 });
      }
      return json({});
    });
    const { rerenderShot } = renderPanel();
    fireEvent.click(screen.getByText("视频生成参数"));
    const duration = await screen.findByLabelText("视频生成时长（秒）");
    await selectValue(duration, "8");
    expect(screen.getByTestId("shot-design-dirty")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("save-shot-design"));
    await waitFor(() =>
      expect(savedState).toMatchObject({
        framing: "medium",
        generation_settings: { video: { common_options: { duration_seconds: 8 } } },
      }),
    );
    rerenderShot({ ...SHOT, director_state: savedState!, version: 5 });
    await waitFor(() =>
      expect(screen.getByTestId("shot-design-saved-state")).toHaveTextContent("已保存 v5"),
    );
    expect(screen.getByLabelText("视频生成时长（秒）").closest(".ant-select")).toHaveAttribute(
      "data-selected-value",
      "8",
    );
  });

  it("preserves dirty canvas and prompt fields when the same Shot refreshes", async () => {
    const writes: Array<Record<string, unknown>> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      if (String(input).endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (init?.method === "PATCH") {
        writes.push(JSON.parse(String(init.body)) as Record<string, unknown>);
        return json({ code: "CONFLICT", detail: "shot version conflict" }, 409);
      }
      return json({});
    });
    const { rerenderShot } = renderPanel();
    fireEvent.change(screen.getByLabelText("画面描述"), {
      target: { value: "local canvas draft" },
    });
    editImagePrompt("local prompt draft");
    rerenderShot({
      ...SHOT,
      version: 5,
      visual_description: "server revised canvas",
      image_prompt: "server revised prompt",
    });
    expect(screen.getByLabelText("画面描述")).toHaveValue("local canvas draft");
    expect(screen.getByLabelText("图片提示词")).toHaveValue("local prompt draft");
    expect(screen.getByTestId("shot-design-dirty")).toBeInTheDocument();
    expect(screen.getByTestId("shot-design-conflict")).toHaveTextContent("本地 v4");
    expect(screen.getByTestId("shot-design-conflict")).toHaveTextContent("当前 v5");
    fireEvent.click(screen.getByTestId("save-shot-design"));
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      expected_version: 4,
      visual_description: "local canvas draft",
    });
    await screen.findByText(/保存失败/);
    expect(screen.getByLabelText("图片提示词")).toHaveValue("local prompt draft");
  });

  it("adopts a refresh when clean and resets drafts on a different Shot", () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(() => json({}));
    const { rerenderShot } = renderPanel();
    rerenderShot({
      ...SHOT,
      version: 5,
      visual_description: "fresh saved canvas",
      image_prompt: "fresh saved prompt",
    });
    expect(screen.getByLabelText("画面描述")).toHaveValue("fresh saved canvas");
    expect(screen.getByLabelText("图片提示词")).toHaveValue("fresh saved prompt");
    expect(screen.queryByTestId("shot-design-dirty")).not.toBeInTheDocument();
    editImagePrompt("unsaved old Shot prompt");
    rerenderShot({ ...SHOT, id: "another-shot" });
    expect(screen.getByLabelText("图片提示词")).toHaveValue(SHOT.image_prompt);
    expect(screen.getByLabelText("画面描述")).toHaveValue(SHOT.visual_description);
    expect(screen.queryByTestId("shot-design-dirty")).not.toBeInTheDocument();
  });

  it("keeps the local draft and offers an explicit reload on a version conflict", async () => {
    const reads: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (init?.method === "PATCH") {
        return json(
          {
            code: "CONFLICT",
            detail: "shot version conflict",
            details: { expected_version: 4, actual_version: 6 },
          },
          409,
        );
      }
      reads.push(url);
      return json({
        shot: {
          ...SHOT,
          version: 6,
          image_prompt: "server moved on",
          video_prompt: "server video prompt",
        },
      });
    });
    renderPanel();

    editImagePrompt("local draft prompt");
    fireEvent.click(screen.getByTestId("save-shot-design"));

    const conflict = await screen.findByTestId("shot-design-conflict");
    expect(conflict).toHaveTextContent("本地 v4");
    expect(conflict).toHaveTextContent("当前 v6");
    expect(conflict).toHaveTextContent("草稿已保留");
    // The draft is untouched while the conflict is unresolved.
    expect((screen.getByLabelText("图片提示词") as HTMLTextAreaElement).value).toBe(
      "local draft prompt",
    );

    fireEvent.click(screen.getByTestId("shot-design-reload-server"));

    await waitFor(() =>
      expect((screen.getByLabelText("图片提示词") as HTMLTextAreaElement).value).toBe(
        "server moved on",
      ),
    );
    expect(screen.queryByTestId("shot-design-conflict")).not.toBeInTheDocument();
    expect(screen.getByTestId("shot-design-message")).toHaveTextContent("已载入最新版本");
    expect(reads.some((url) => url.endsWith(`/shots/${SHOT.id}/workbench`))).toBe(true);
  });

  it("never marks the draft clean or adopts the response version on its own", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (init?.method === "PATCH") {
        return json({ id: SHOT.id, version: 99, image_prompt: "x", video_prompt: "y" });
      }
      return json({});
    });
    const { onSaved } = renderPanel();

    editImagePrompt("local draft prompt");
    fireEvent.click(screen.getByTestId("save-shot-design"));

    await waitFor(() =>
      expect(screen.getByTestId("shot-design-message")).toHaveTextContent("已保存。"),
    );
    expect(onSaved).toHaveBeenCalled();
    // Only the parent's server refetch may make the draft clean: the panel must
    // not adopt the mutation response's version (99 here) as its own truth.
    expect(screen.getByTestId("shot-design-dirty")).toBeInTheDocument();
    expect(screen.queryByTestId("shot-design-saved-state")).not.toBeInTheDocument();
  });

  it("explains a non-conflict save failure without inventing a version conflict", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (init?.method === "PATCH") {
        return json(
          { code: "VALIDATION_ERROR", detail: "director_state must be a JSON object" },
          422,
        );
      }
      return json({});
    });
    renderPanel();

    editImagePrompt("local draft prompt");
    fireEvent.click(screen.getByTestId("save-shot-design"));

    await waitFor(() =>
      expect(screen.getByTestId("shot-design-message")).toHaveTextContent("保存失败"),
    );
    expect(screen.queryByTestId("shot-design-conflict")).not.toBeInTheDocument();
    expect(screen.getByTestId("shot-design-dirty")).toBeInTheDocument();
  });
});

describe("ShotDesignPanel canvas write gate", () => {
  afterEach(() => vi.restoreAllMocks());

  /** Records every PATCH so the canvas/design split can be asserted. */
  function recordingFetch(canvasVersion = 5) {
    const patches: Array<{ url: string; body: Record<string, unknown> }> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (init?.method === "PATCH") {
        const body = JSON.parse(String(init.body ?? "{}")) as Record<string, unknown>;
        patches.push({ url, body });
        if (url.endsWith(`/shots/${SHOT.id}/canvas`)) {
          return json({
            shot: { ...SHOT, version: canvasVersion },
            revision_id: "33333333-3333-4333-8333-333333333333",
            revision_number: 1,
          });
        }
        return json({ id: SHOT.id, version: canvasVersion });
      }
      return json({});
    });
    return patches;
  }

  it("writes the canvas facts that no other endpoint can persist", async () => {
    const patches = recordingFetch();
    renderPanel();

    fireEvent.click(screen.getByText("镜头参数"));

    expect(screen.getByTestId("shot-design-camera-facts")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("画面描述"), { target: { value: "A turns" } });
    await selectValue(screen.getByLabelText("镜头类型"), "close_up");
    fireEvent.change(screen.getByLabelText("机位运动"), { target: { value: "缓慢推近" } });
    fireEvent.change(screen.getByLabelText("时长（秒）"), { target: { value: "5" } });
    fireEvent.click(screen.getByTestId("save-shot-design"));

    await waitFor(() => expect(patches.length).toBe(1));
    expect(patches[0].url).toContain(`/shots/${SHOT.id}/canvas`);
    expect(patches[0].body).toMatchObject({
      expected_version: 4,
      visual_description: "A turns",
      shot_type: "close_up",
      camera_move: "缓慢推近",
      duration_seconds: "5",
    });
    await waitFor(() =>
      expect(screen.getByTestId("shot-design-message")).toHaveTextContent("已保存。"),
    );
  });

  it("threads the canvas version into the design write instead of the stale prop", async () => {
    const patches = recordingFetch(7);
    renderPanel();

    fireEvent.change(screen.getByLabelText("画面描述"), { target: { value: "A turns" } });
    editImagePrompt("local draft prompt");
    fireEvent.click(screen.getByTestId("save-shot-design"));

    await waitFor(() => expect(patches.length).toBe(2));
    expect(patches[0].url).toContain("/canvas");
    expect(patches[0].body.expected_version).toBe(4);
    expect(patches[1].url).toContain(`/shots/${SHOT.id}/design`);
    // The canvas write produced v7, so the design gate must not reuse v4.
    expect(patches[1].body).toMatchObject({
      expected_version: 7,
      image_prompt: "local draft prompt",
    });
    await waitFor(() =>
      expect(screen.getByTestId("shot-design-message")).toHaveTextContent("已保存。"),
    );
  });

  it("keeps prompt-only saves on the design endpoint alone", async () => {
    const patches = recordingFetch();
    renderPanel();

    editImagePrompt("local draft prompt");
    fireEvent.click(screen.getByTestId("save-shot-design"));

    await waitFor(() => expect(patches.length).toBe(1));
    expect(patches[0].url).toContain(`/shots/${SHOT.id}/design`);
    expect(patches.some((patch) => patch.url.endsWith("/canvas"))).toBe(false);
  });

  it("keeps the local canvas draft when the canvas gate reports a conflict", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (init?.method === "PATCH") {
        return json(
          {
            code: "CONFLICT",
            detail: "shot canvas version conflict",
            details: { expected_version: 4, actual_version: 6 },
          },
          409,
        );
      }
      return json({});
    });
    renderPanel();

    fireEvent.change(screen.getByLabelText("画面描述"), { target: { value: "A turns away" } });
    fireEvent.click(screen.getByTestId("save-shot-design"));

    const conflict = await screen.findByTestId("shot-design-conflict");
    expect(conflict).toHaveTextContent("本地 v4");
    expect((screen.getByLabelText("画面描述") as HTMLTextAreaElement).value).toBe("A turns away");
    expect(screen.getByTestId("shot-design-dirty")).toBeInTheDocument();
  });
});

it("keeps both editable prompts in the prompts section", () => {
  renderPanel();
  expect(screen.getByLabelText("图片提示词")).toHaveValue("server image prompt");
  expect(screen.getByLabelText("视频提示词")).toHaveValue("server video prompt");
  fireEvent.change(screen.getByLabelText("视频提示词"), { target: { value: "updated motion" } });
  expect(screen.getByTestId("shot-design-dirty")).toBeInTheDocument();
  expect(screen.getByTestId("save-shot-design")).toBeEnabled();
});
