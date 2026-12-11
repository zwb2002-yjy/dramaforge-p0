import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { UiProvider } from "../../src/components/ui";
import { MediaConfigSection } from "../../src/components/provider/MediaConfigSection";
import type { ProjectProfileRead } from "../../src/features/model-controls/api";
import { selectValue } from "./selectValue";

const WORKSPACE_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const PROJECT_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const IMAGE_BINDING = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";
const FINGERPRINT = "d".repeat(64);
const profile: ProjectProfileRead = {
  id: null,
  project_id: PROJECT_ID,
  workspace_id: WORKSPACE_ID,
  version: 0,
  initialized: false,
  migration_state: "ready",
  media: { image: null, video: null, voice: null },
  bindings: {},
};

function json(body: unknown, status = 200) {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    }),
  );
}

function renderSection(current: ProjectProfileRead) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <UiProvider>
      <QueryClientProvider client={client}>
        <MediaConfigSection profile={current} />
      </QueryClientProvider>
    </UiProvider>,
  );
}

function captureSaves() {
  const writes: Array<{ url: string; body: unknown }> = [];
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/auth/csrf")) return json({ csrf_token: "csrf-test" });
      if (url.includes("/model-bindings")) {
        return json([
          {
            id: IMAGE_BINDING,
            media_type: "image",
            purpose: "keyframe",
            model_id: "unit-image",
            connection_name: "Studio",
            enabled: true,
          },
        ]);
      }
      if (init?.method === "PUT") {
        writes.push({ url, body: JSON.parse(String(init.body)) });
        return json({ ...profile, id: "new-profile", version: 1, initialized: true });
      }
      return json({ code: "NOT_FOUND" }, 404);
    }),
  );
  return writes;
}

afterEach(() => vi.unstubAllGlobals());

describe("MediaConfigSection", () => {
  it("directly saves the first exact selection through the project CAS route", async () => {
    const writes = captureSaves();
    renderSection(profile);
    const save = await screen.findByRole("button", { name: "保存媒体默认" });
    expect(save).toBeDisabled();
    await selectValue(screen.getByRole("combobox", { name: "图片默认" }), IMAGE_BINDING);
    expect(save).toBeEnabled();
    fireEvent.click(save);
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toEqual({
      url: `/api/v1/projects/${PROJECT_ID}/model-profile`,
      body: { expected_version: 0, media: { image: { model_binding_id: IMAGE_BINDING } } },
    });
  });

  it("requires three explicit decisions and the legacy fingerprint in the same save", async () => {
    const writes = captureSaves();
    renderSection({
      ...profile,
      migration_state: "needs_review",
      review_fingerprint: FINGERPRINT,
      configuration_conflicts: [
        {
          purpose: "image",
          reason: "visual.keyframe",
          model_id: "legacy-image",
          parameters: { resolution: "720p" },
          has_saved_parameters: true,
        },
      ],
    });
    expect(await screen.findByText(/legacy-image/)).toHaveTextContent(/分辨率.*720p/);
    const reconcile = screen.getByRole("button", { name: "确认并保存三项默认" });
    expect(reconcile).toBeDisabled();
    await selectValue(screen.getByRole("combobox", { name: "图片默认" }), IMAGE_BINDING);
    await selectValue(screen.getByRole("combobox", { name: "视频默认" }), "");
    expect(reconcile).toBeDisabled();
    await selectValue(screen.getByRole("combobox", { name: "语音默认" }), "");
    expect(reconcile).toBeEnabled();
    fireEvent.click(reconcile);
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]?.body).toEqual({
      expected_version: 0,
      media: { image: { model_binding_id: IMAGE_BINDING }, video: null, voice: null },
      resolve_configuration: { review_fingerprint: FINGERPRINT },
    });
  });
});
