import { afterEach, expect, it, vi } from "vitest";
import { QueryClient } from "@tanstack/react-query";

import { previewProjectIntent, updateProject } from "../../src/features/project/api";
import { setSelectedWorkspaceId } from "../../src/lib/navigationPreferences";
import {
  needsWorkspaceRecovery,
  parseProductionChange,
  productionQueryAffected,
} from "../../src/components/sse/productionInvalidation";

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
  sessionStorage.clear();
});

it.each([previewProjectIntent, updateProject])(
  "does not send a project request after workspace changes during CSRF",
  async (request) => {
    let release!: (value: Response) => void;
    const token = new Promise<Response>((resolve) => {
      release = resolve;
    });
    const fetch = vi.fn().mockReturnValue(token);
    vi.stubGlobal("fetch", fetch);
    setSelectedWorkspaceId("workspace-1");
    const pending = request("project-1", { expected_version: 1, name: "new" }, "workspace-1");
    setSelectedWorkspaceId("workspace-2");
    release(new Response(JSON.stringify({ csrf_token: "synthetic" }), { status: 200 }));
    await expect(pending).rejects.toThrow("工作空间已切换");
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(fetch.mock.calls[0][0]).toContain("/auth/csrf");
  },
);

it("invalidates only scoped project metadata for a project change notice", () => {
  const envelope = {
    topic: "production.facts.v1",
    workspace_id: "w1",
    project_id: "p1",
    payload: {
      project_id: "p1",
      notice: { kind: "project_changed", project_id: "p1", project_version: 2 },
    },
  };
  const change = parseProductionChange(envelope, "w1");
  expect(change).not.toBeNull();
  if (!change) throw new Error("Expected a scoped change");
  expect(parseProductionChange({ ...envelope, workspace_id: "w2" }, "w1")).toBeNull();
  expect(parseProductionChange({ ...envelope, workspace_id: undefined }, "w1")).toBeNull();
  const client = new QueryClient();
  for (const [key, affected] of [
    [["project", "p1"], true],
    [["workspace-projects", "w1"], true],
    [["workspace-projects", "w2"], false],
    [["project", "p2"], false],
    [["edit-session", "p1", "s1"], false],
  ] as const) {
    client.setQueryData(key, {});
    const query = client.getQueryCache().find({ queryKey: key });
    if (!query) throw new Error("Missing test query");
    expect(productionQueryAffected(query, [change])).toBe(affected);
  }
});

it("refreshes delivery goal reads only for the project that published the result", () => {
  const client = new QueryClient();
  for (const [key, affected] of [
    [["director-goals", "p1", "page", 0], true],
    [["director-goals", "p1", "goal-1", "plans"], true],
    [["director-goals", "p2", "page", 0], false],
    [["edit-session", "p1", "s1"], false],
  ] as const) {
    client.setQueryData(key, {});
    const query = client.getQueryCache().find({ queryKey: key });
    if (!query) throw new Error("Missing test query");
    for (const kind of [
      "master_run_changed",
      "business_step_changed",
      "execution_started",
      "execution_changed",
      "delivery_facts_changed",
    ]) {
      expect(productionQueryAffected(query, [{ projectId: "p1", kind }])).toBe(affected);
    }
  }
});

it("refreshes production projections only for affected projects and recovers active work offline", () => {
  const client = new QueryClient();
  const cases = [
    ["production-summary", { running_runs: 1 }, true],
    ["production-summary", { running_runs: 0 }, false],
    ["production-run-history", { items: [{ status: "cancel_requested" }] }, true],
    ["production-run-history", { items: [{ status: "cancelled" }] }, false],
    ["production-todos", { items: [{ category: "generating" }] }, true],
    ["production-todos", { items: [{ category: "missing_formal" }] }, false],
  ] as const;
  for (const [root, data, recovers] of cases) {
    const key = [root, "p1"];
    client.setQueryData(key, data);
    const query = client.getQueryCache().find({ queryKey: key });
    if (!query) throw new Error("Missing test query");
    expect(productionQueryAffected(query, [{ projectId: "p1", kind: "execution_changed" }])).toBe(
      true,
    );
    expect(productionQueryAffected(query, [{ projectId: "p2", kind: "execution_changed" }])).toBe(
      false,
    );
    expect(needsWorkspaceRecovery(query, "p1")).toBe(recovers);
    expect(needsWorkspaceRecovery(query, "p2")).toBe(false);
  }
});
