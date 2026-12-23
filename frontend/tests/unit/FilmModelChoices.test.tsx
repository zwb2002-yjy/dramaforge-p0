import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { UiProvider } from "../../src/components/ui";
import { FilmModelChoices } from "../../src/features/director/FilmModelChoices";
import { setSelectedWorkspaceId } from "../../src/lib/navigationPreferences";
import type { components } from "../../src/shared/api/generated";
import { selectOptions, selectValue } from "./selectValue";

afterEach(() => {
  setSelectedWorkspaceId(null);
  vi.restoreAllMocks();
});

const firstScope = "complete_film.media.1.motion";
const secondScope = "complete_film.media.2.motion";
const run = { id: "run", revision: 7 } as components["schemas"]["RunRead"];
const plan = {
  id: "original-plan",
  master_run_id: "run",
  revision: 1,
  plan_hash: "a".repeat(64),
  decision_status: "accepted",
  complete_film: {
    episodes: [1, 2].map((number) => ({
      episode_number: number,
      generations: [
        {
          key: "motion",
          draft_shot: { scene_number: 1, shot_number: 3 },
          execution: { stage: "video" },
        },
      ],
      generation_facts: { motion: { model_id: "same-model", binding_id: "old-binding" } },
      steps: [
        {
          key: "generate_media",
          generation_key: "motion",
          flow_key: number === 1 ? firstScope : secondScope,
          status: number === 1 ? "pending" : "succeeded",
          receipt: number === 1 ? null : { node_run_id: "old-run" },
        },
      ],
    })),
  },
} as unknown as components["schemas"]["PlanRead"];

const modelCandidate = (id: string, connection: string, enabled: boolean) => ({
  id,
  model_id: "same-model",
  connection_name: connection,
  media_type: "video",
  purpose: "video",
  enabled,
});
const json = (value: unknown, status = 200) =>
  new Response(JSON.stringify(value), { status, headers: { "Content-Type": "application/json" } });

it.each([true, false])(
  "only posts a fresh plan preview, with qualification result: %s",
  async (qualified) => {
    setSelectedWorkspaceId("workspace");
    const prepare = vi.fn();
    const onPreview = vi.fn(async () => undefined);
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const path = String(input);
      if (path.endsWith("/workspaces/workspace/model-bindings")) {
        return json([
          modelCandidate("old-binding", "连接甲", true),
          modelCandidate("new-binding", "连接乙", true),
          modelCandidate("disabled-binding", "连接丙", false),
          { ...modelCandidate("readonly", "不适用连接", true), purpose: "review" },
        ]);
      }
      if (path.endsWith("/auth/csrf")) return json({ csrf_token: "csrf" });
      if (path.endsWith("/projects/project/director/master-runs/run/plans/complete-film")) {
        prepare(init);
        if (!qualified) return json({ details: { code: "MODEL_VISIBILITY_NOT_VERIFIED" } }, 422);
        return json(
          {
            ...plan,
            id: "new-plan",
            revision: 2,
            decision_status: "pending",
            complete_film: {
              episodes: [
                {
                  episode_number: 1,
                  generation_facts: { motion: { binding_id: "new-binding" } },
                },
              ],
            },
          },
          201,
        );
      }
      throw new Error("Unexpected request: " + path);
    });
    render(
      <QueryClientProvider
        client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      >
        <UiProvider>
          <FilmModelChoices
            projectId="project"
            goal={run}
            plan={plan}
            disabled={false}
            onBusy={vi.fn()}
            onPreview={onPreview}
          />
        </UiProvider>
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "更换本次制作模型" }));
    const slots = screen.getByLabelText("要调整的制作项");
    expect(selectOptions(slots).map(({ value }) => value)).toEqual(["", firstScope]);
    await selectValue(slots, firstScope);
    expect(await screen.findByText("原模型：same-model · 连接甲")).toBeVisible();
    const models = screen.getByLabelText("另一个已配置模型");
    expect(selectOptions(models)).toEqual([
      { value: "", label: "请选择", disabled: false },
      { value: "new-binding", label: "same-model · 连接乙 · 待核验", disabled: false },
      { value: "disabled-binding", label: "same-model · 连接丙 · 已停用", disabled: true },
    ]);
    await selectValue(models, "new-binding");
    expect(prepare).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "重新预览制作方案" }));
    await waitFor(() => expect(prepare).toHaveBeenCalledTimes(1));
    expect(JSON.parse(prepare.mock.calls[0][0].body)).toEqual({
      expected_run_revision: 7,
      base: {
        kind: "accepted",
        plan_id: "original-plan",
        plan_revision: 1,
        plan_hash: "a".repeat(64),
        run_revision: 7,
      },
      model_choice: {
        episode_number: 1,
        generation_key: "motion",
        requested_binding_id: "new-binding",
      },
    });
    if (qualified) {
      await waitFor(() => expect(onPreview).toHaveBeenCalledTimes(1));
    } else {
      expect(await screen.findByText("当前连接没有核实这个账号可使用该模型。")).toBeVisible();
      expect(onPreview).not.toHaveBeenCalled();
    }
  },
);
