import { expect, test, type Page } from "@playwright/test";
import { readFile, stat } from "node:fs/promises";
import type { components } from "../../src/shared/api/generated";
import { installProfessionalMock, PROJECT_ID, WORKSPACE_ID } from "./professional-mocks";

// These journeys include planning, confirmation, a reload, and delivery controls.
// Per-assertion waits and the separate shot-switch performance gate stay unchanged.
test.describe.configure({ timeout: 60_000 });

type Schema = components["schemas"];
type WorkType = NonNullable<Schema["ProjectRead"]["work_type"]>;
type Episode = Schema["CompleteFilmEpisodePreview"];
type Film = Schema["CompleteFilmPreview"];
type Plan = Schema["PlanRead"];
type Run = Schema["RunRead"];
type AgentRequest = Schema["AgentRequest"];

const projectPath = `/api/v1/projects/${PROJECT_ID}`;
const directorPath = `${projectPath}/director`;
const goalsPath = `${directorPath}/master-runs`;
const goalPath = `${goalsPath}/film-run`;
const thread: Schema["DirectorAgentThreadRef"] = {
  id: "film-thread",
  scope_type: "project",
  scope_entity_id: PROJECT_ID,
};
const threadPath = `${directorPath}/threads/${thread.id}`;
const date = "2026-11-27T00:00:00Z";
const digest = "a".repeat(64);
const videoPrompt = "镜头缓慢掠过亮起的灯廊";

function step(
  key: Schema["CompleteFilmStepPreview"]["key"],
  number?: number,
  generationKey?: string,
) {
  return {
    key,
    flow_key:
      number === undefined
        ? "complete_film.story"
        : generationKey
          ? `complete_film.media.${number}.${generationKey}`
          : `complete_film.episode.${number}`,
    episode_number: number,
    generation_key: generationKey,
    status: "proposed",
    retryable: false,
  } satisfies Schema["CompleteFilmStepPreview"];
}

function filmEpisode(number: number, title: string, subtitle: string, generated: boolean): Episode {
  return {
    episode_number: number,
    title,
    story_markdown: `# 第${number}集：${title}\n## 场景1：水巷\n### 镜头1：全景\n画面：${generated ? videoPrompt : "水面映着灯火"}\n时长：5`,
    story_updates: [],
    clips: [
      {
        source: generated
          ? { kind: "generated_media", generation_key: "lantern-show" }
          : {
              kind: "asset_version",
              asset_id: `asset-${number}`,
              asset_version_id: `asset-version-${number}`,
              asset_version_reference_id: `asset-reference-${number}`,
            },
        duration_seconds: 5,
        source_in_seconds: 0,
        subtitle,
      },
    ],
    generations: generated
      ? [
          {
            key: "lantern-show",
            selection_rule: "approved_plan_technical_selection_v1",
            draft_shot: { scene_number: 1, shot_number: 1 },
            execution: {
              stage: "video",
              mode_id: "text_to_video",
              prompt: videoPrompt,
              requested_binding_id: "video-binding",
              output: { aspect_ratio: "16:9", duration_seconds: 5, resolution: "720p" },
            },
          },
        ]
      : [],
    generation_facts: generated
      ? {
          "lantern-show": {
            model_id: "fixture/video",
            model_revision: "r1",
            binding_id: "video-binding",
            connection_revision_id: "connection-r1",
            credential_revision_id: "credential-r1",
            manifest_hash: digest,
            wire_fingerprint: digest,
            effective_prompt: videoPrompt,
            output_aspect_ratio: "16:9",
            output_resolution: "720p",
            duration_seconds: 5,
            egress: {
              mode: "allowlisted",
              policy_revision: 2,
              policy_revision_id: "policy-r2",
              actual_processing_location: "external",
              destination_revision_id: "destination-r1",
              destination_host: "media.example.test",
              purpose: "video_generation",
              required_purposes: ["video_generation"],
              payload_summary: {
                text_count: 1,
                reference_count: 0,
                file_count: 0,
                fragment_count: 0,
              },
              source_eligibility: {
                allowed: true,
                status: "no_source_inputs",
                eligibility_fingerprint: digest,
              },
              blockers: [],
            },
          },
        }
      : {},
    source_facts: generated
      ? []
      : [
          {
            clip_id: "film-clip-1",
            role: "visual",
            artifact_id: `source-${number}`,
            artifact_hash: digest,
            media_kind: "image",
            display_name: `第 ${number} 集的馆藏灯影`,
          },
        ],
    outputs: subtitle ? ["mp4", "srt"] : ["mp4"],
    changes: { story: "create", editing: "create" },
    steps: [
      ...(generated
        ? [
            step("generate_media", number, "lantern-show"),
            step("adopt_media", number, "lantern-show"),
          ]
        : []),
      step("save_edit", number),
      step("queue_export", number),
      step("deliver", number),
    ],
  };
}

function filmFor(workType: WorkType, title: string): Film {
  const serial = workType === "serial_comic";
  return {
    title,
    new_provider_calls: serial ? 1 : 0,
    max_provider_calls: serial ? 1 : 0,
    input_stale_reasons: [],
    story_step: step("apply_story"),
    episodes: [
      filmEpisode(1, "水巷亮灯", workType === "animation_promo" ? "" : "灯火映水。", false),
      ...(serial ? [filmEpisode(2, "桥头灯廊", "下一集来到桥头。", true)] : []),
    ],
  };
}

function initialRun(title: string): Run {
  return {
    id: "film-run",
    project_id: PROJECT_ID,
    source_thread_id: thread.id,
    origin_turn_id: "turn-1",
    goal: title,
    status: "planning",
    desired_state: "run",
    revision: 1,
    control_epoch: 0,
    current_plan_id: null,
    current_plan_revision: null,
    wait_reason: null,
    deadline_at: null,
    finished_at: null,
    archived_at: null,
    progress: { completed_steps: 0, required_steps: 0 },
    unresolved_external_count: 0,
    available_actions: ["pause", "cancel"],
  };
}

function planFor(run: Run, film: Film, previous?: Plan): Plan {
  const revision = (previous?.revision ?? 0) + 1;
  const revisedEpisode = film.episodes.at(-1)!;
  return {
    id: `film-plan-${revision}`,
    master_run_id: run.id,
    revision,
    schema_version: "complete_film_plan_v1",
    plan_hash: digest,
    decision_ref: `film-decision-${revision}`,
    created_at: date,
    proposal_id: `film-proposal-${revision}`,
    decision_status: "pending",
    source_evidence_redacted: true,
    plan_data: {
      goal: film.title,
      ...(previous && {
        supersedes_plan_id: previous.id,
        change_reason: `调整第 ${revisedEpisode.episode_number} 集的制作要求`,
        flow_dispositions: { "unfinished-episode": "supersede" },
      }),
      decision_basis: {
        current_plan_id: run.current_plan_id,
        current_plan_revision: run.current_plan_revision,
        expected_run_revision: run.revision,
        expected_control_epoch: run.control_epoch,
      },
    },
    complete_film: film,
    film_revision: previous?.complete_film
      ? {
          base: {
            kind: "accepted",
            plan_id: previous.id,
            plan_revision: previous.revision,
            plan_hash: previous.plan_hash,
            run_revision: run.revision,
          },
          changes: [
            {
              kind: "replace_clip",
              episode_number: revisedEpisode.episode_number,
              clip_ordinal: 0,
              before: {
                hash: digest,
                summary: previous.complete_film.episodes.at(-1)!.clips[0].subtitle ?? "",
                truncated: false,
              },
              after: {
                hash: "e".repeat(64),
                summary: revisedEpisode.clips[0].subtitle ?? "",
                truncated: false,
              },
            },
          ],
          affected_generation_keys: {},
          preserved_episode_numbers: film.episodes
            .slice(0, -1)
            .map((episode) => episode.episode_number),
          provider_calls: {
            before_total: previous.complete_film.max_provider_calls,
            after_total: film.max_provider_calls,
            before_new: previous.complete_film.new_provider_calls,
            after_new: film.new_provider_calls,
          },
        }
      : null,
  };
}

function applyPlan(run: Run, plan: Plan, continueAfterApply = false) {
  plan.decision_status = "accepted";
  run.goal = String(plan.plan_data.goal);
  run.current_plan_id = plan.id;
  run.current_plan_revision = plan.revision;
  if (continueAfterApply) {
    run.desired_state = "run";
    run.status = "waiting";
  }
  run.available_actions =
    run.status === "paused" ? ["resume", "cancel", "replan"] : ["pause", "cancel", "replan"];
  run.revision++;
  run.control_epoch++;
  if (run.desired_state === "run") {
    run.status = "waiting";
    run.wait_reason = "production_pending";
  }
  const film = plan.complete_film!;
  run.progress = {
    required_steps: 1 + film.episodes.reduce((total, episode) => total + episode.steps.length, 0),
    completed_steps: 0,
  };
  if (film.story_step.status === "proposed") film.story_step.status = "pending";
  for (const episode of film.episodes) {
    for (const action of episode.steps) {
      if (action.status === "proposed") action.status = "pending";
    }
  }
}

function finishEpisode(plan: Plan, number: number) {
  expect(plan.decision_status).toBe("accepted");
  plan.complete_film!.story_step.status = "succeeded";
  const episode = plan.complete_film!.episodes.find((item) => item.episode_number === number)!;
  for (const action of episode.steps) action.status = "succeeded";
  episode.steps.find((action) => action.key === "deliver")!.receipt = {
    export_id: `film-export-${number}`,
    edit_session_id: `film-cut-${number}`,
    artifact_id: `film-video-${number}`,
    ...(episode.outputs[1] === "srt" && { subtitle_artifact_id: `film-subtitles-${number}` }),
  };
}

async function installFilmConversation(
  page: Page,
  workType: WorkType,
  title: string,
  {
    accepted = false,
    deliveredImpacts,
  }: { accepted?: boolean; deliveredImpacts?: Schema["FilmRevisionEpisodeImpact"][] } = {},
) {
  await installProfessionalMock(page);
  const run = initialRun(title);
  const initial = planFor(run, filmFor(workType, title));
  if (accepted) applyPlan(run, initial);
  const state = {
    created: accepted,
    rejectNextRevision: false,
    run,
    plan: initial,
    successor: null as { run: Run; plan: Plan } | null,
    planReads: 0,
    messages: [] as AgentRequest[],
    writes: [] as string[],
    productionWrites: [] as string[],
    confirmations: [] as Schema["PartialApplyInput"][],
  };
  const requests = new Map<string, Schema["AgentRequestState"]>();
  const project: Schema["ProjectRead"] = {
    id: PROJECT_ID,
    workspace_id: WORKSPACE_ID,
    name: title,
    stage: "production",
    aspect_ratio: "16:9",
    target_platform: "web",
    work_type: workType,
    creative_goal: title,
    audience: "本地文化展览观众",
    planned_duration_seconds: null,
    planned_episode_count: workType === "serial_comic" ? 2 : null,
    provider_dispatch_frozen: false,
    version: 1,
    creative_profile: {
      id: "film-profile",
      project_id: PROJECT_ID,
      selected_genre: null,
      selected_style_ids: [],
      selected_skill_ids: [],
      selected_shot_language: null,
      asset_slot_requirements: {},
      strategy_snapshot: {},
      version: 1,
    },
  };
  await page.route(
    (url) => url.pathname === projectPath,
    (route) => route.fulfill({ json: project }),
  );
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (
      path.startsWith(projectPath) &&
      ["POST", "PATCH", "PUT", "DELETE"].includes(request.method()) &&
      /\/(?:story|edit-sessions|final-film|production|shots)(?:\/|$)/.test(path)
    ) {
      state.productionWrites.push(path);
    }
  });

  await page.route(
    (url) => url.pathname.startsWith(directorPath + "/"),
    (route) => {
      const request = route.request();
      const url = new URL(request.url());
      const path = url.pathname;
      const method = request.method();
      const tracked =
        path.startsWith(goalsPath) ||
        path.startsWith(directorPath + "/threads") ||
        path.startsWith(directorPath + "/proposals");
      if (!tracked) return route.fallback();
      expect(request.headers()["x-workspace-id"]).toBe(WORKSPACE_ID);

      if (method === "POST" && path === `${threadPath}/messages`) {
        const message: AgentRequest = request.postDataJSON();
        state.messages.push(message);
        state.writes.push(message.intent);
        if (message.intent === "create_goal") {
          state.created = true;
          run.wait_reason = "user_decision";
        }
        if (message.intent === "revise_goal") {
          expect(message.master_run_id).toBe(run.id);
          expect(message.expected_run_revision).toBe(run.revision);
          expect(run.desired_state).toBe("pause");
          if (state.rejectNextRevision) {
            state.rejectNextRevision = false;
            run.revision++;
            return route.fulfill({
              status: 409,
              json: {
                detail: "目标版本已变化",
                details: { code: "MASTER_RUN_VERSION_CONFLICT", request_accepted: false },
              },
            });
          }
          const revised = filmFor(workType, message.content);
          revised.story_step.status = "succeeded";
          if (revised.episodes.length > 1) {
            revised.episodes[0] = {
              ...state.plan.complete_film!.episodes[0],
              changes: { story: "retain", editing: "retain" },
            };
          }
          const episode = revised.episodes.at(-1)!;
          episode.clips[0].subtitle = "桥头灯廊，延续旧街的灯俗。";
          episode.changes.story = "retain";
          if (revised.episodes.length === 1) episode.outputs = ["mp4", "srt"];
          state.plan = planFor(run, revised, initial);
        }
        const turnId = `turn-${state.messages.length}`;
        if (message.delivered_film_base) {
          expect(message.intent).toBe("create_goal");
          expect(message.delivered_film_base).toEqual({
            master_run_id: run.id,
            plan_id: initial.id,
            plan_revision: initial.revision,
            plan_hash: initial.plan_hash,
          });
          expect(run.status).toBe("succeeded");
          const successor = {
            ...initialRun(message.content),
            id: "new-film-run",
            origin_turn_id: turnId,
          };
          const successorPlan = {
            ...planFor(successor, filmFor(workType, message.content)),
            id: "new-film-plan",
            delivered_film_base: message.delivered_film_base,
          } satisfies Plan;
          state.successor = {
            run: successor,
            plan: {
              ...successorPlan,
              ...(deliveredImpacts
                ? {
                    film_revision: {
                      base: {
                        kind: "delivered",
                        plan_id: initial.id,
                        plan_revision: initial.revision,
                        plan_hash: initial.plan_hash,
                        run_revision: run.revision,
                      },
                      changes: [],
                      affected_generation_keys: {},
                      preserved_episode_numbers: [1],
                      provider_calls: {
                        before_total: 0,
                        after_total: 0,
                        before_new: 0,
                        after_new: 0,
                      },
                      episode_impacts: deliveredImpacts,
                    },
                  }
                : {}),
            },
          };
        }
        const receivedRun = message.delivered_film_base ? state.successor!.run : run;
        const receivedPlan = message.delivered_film_base ? state.successor!.plan : state.plan;
        const changesPlan = message.intent === "create_goal" || message.intent === "revise_goal";
        const belongsToGoal = !["conversation", "director"].includes(message.intent);
        const acceptance: Schema["AgentAcceptance"] = {
          thread_id: thread.id,
          turn_id: turnId,
          user_message_id: `user-${turnId}`,
          master_run_id: belongsToGoal ? receivedRun.id : null,
          status: "queued",
          accepted_revision: 1,
          read_url: `${directorPath}/turns/${turnId}`,
          request_key: message.request_key,
        };
        requests.set(message.request_key, {
          acceptance,
          turn: {
            thread_id: thread.id,
            turn_id: turnId,
            master_run_id: belongsToGoal ? receivedRun.id : null,
            status: changesPlan ? "awaiting_user" : "completed",
            transport_status: "completed",
            plan_id: changesPlan ? receivedPlan.id : null,
            proposal_ids: changesPlan ? [receivedPlan.proposal_id] : [],
            proposal_item_ids: changesPlan ? [receivedPlan.decision_ref] : [],
            retry_candidate: false,
            submission_check: null,
            next_step: null,
            model_calls: 1,
            tool_calls: changesPlan ? 1 : 0,
            version: 2,
          },
        });
        return route.fulfill({ status: 202, json: acceptance });
      }
      if (method === "GET" && path === `${threadPath}/requests`) {
        const receipt = requests.get(url.searchParams.get("request_key") ?? "");
        expect(receipt).toBeDefined();
        return route.fulfill({ json: receipt });
      }
      if (method === "GET" && path === `${directorPath}/threads`) {
        expect(url.searchParams.get("scope_entity_id")).toBe(PROJECT_ID);
        expect(url.searchParams.get("scope_type")).toBe("project");
        return route.fulfill({ json: thread });
      }
      if (method === "GET" && path === threadPath) {
        const payload: Schema["DirectorAgentThreadRead"] = {
          ...thread,
          messages: [],
          offset: 0,
          limit: 20,
          total: 0,
          has_more: false,
          has_previous: false,
        };
        return route.fulfill({ json: payload });
      }
      if (
        method === "POST" &&
        path === `${directorPath}/proposals/${state.plan.proposal_id}/apply`
      ) {
        const body: Schema["PartialApplyInput"] = request.postDataJSON();
        const decision = body.decisions[0]?.decision;
        if (decision !== "accepted" && decision !== "rejected") {
          throw new Error("Complete-film proposal requires an explicit decision");
        }
        expect(body).toEqual({
          decisions: [{ item_id: state.plan.decision_ref, decision }],
          continue_after_apply: expect.any(Boolean),
        });
        state.confirmations.push(body);
        expect(state.plan.decision_status).toBe("pending");
        const result: Required<Schema["PartialApplyResult"]> = {
          accepted: [],
          rejected: [],
          failed: [],
        };
        if (decision === "accepted") {
          applyPlan(run, state.plan, body.continue_after_apply);
          result.accepted.push(state.plan.decision_ref);
        } else {
          state.plan.decision_status = "rejected";
          result.rejected.push(state.plan.decision_ref);
        }
        state.writes.push(decision);
        return route.fulfill({ json: result });
      }
      if (
        method === "POST" &&
        [`${goalPath}/pause`, `${goalPath}/resume`, `${goalPath}/cancel`].includes(path)
      ) {
        const action = path.slice(goalPath.length + 1);
        expect(request.postDataJSON()).toEqual({ expected_revision: run.revision, reason: "" });
        const fromRevision = run.revision++;
        run.control_epoch++;
        run.status = action === "pause" ? "paused" : action === "resume" ? "waiting" : "cancelled";
        run.desired_state = action === "pause" ? "pause" : action === "resume" ? "run" : "cancel";
        run.available_actions =
          action === "pause"
            ? ["resume", "cancel", "replan"]
            : action === "resume"
              ? ["pause", "cancel", "replan"]
              : [];
        state.writes.push(action);
        const receipt: Schema["ControlReceipt"] = {
          master_run_id: run.id,
          operation: action,
          expected_revision: fromRevision,
          result_revision: run.revision,
          status: run.status,
          desired_state: run.desired_state,
          control_epoch: run.control_epoch,
          unresolved_external_count: null,
        };
        return route.fulfill({ json: receipt });
      }
      if (method === "GET" && path === goalsPath) {
        const result: Schema["RunPage"] = {
          items: state.successor ? [state.successor.run, run] : state.created ? [run] : [],
          next_offset: null,
        };
        return route.fulfill({ json: result });
      }
      if (state.successor && method === "GET" && path === `${goalsPath}/${state.successor.run.id}`)
        return route.fulfill({ json: state.successor.run });
      if (
        state.successor &&
        method === "GET" &&
        path === `${goalsPath}/${state.successor.run.id}/plans`
      )
        return route.fulfill({ json: [state.successor.plan] });
      if (method === "GET" && path === goalPath) return route.fulfill({ json: run });
      if (method === "GET" && path === `${goalPath}/plans`) {
        state.planReads++;
        const offset = Number(url.searchParams.get("offset") ?? 0);
        const plans = state.plan.id === initial.id ? [initial] : [state.plan, initial];
        return route.fulfill({
          json: state.created
            ? plans.slice(offset, offset + Number(url.searchParams.get("limit") ?? 1))
            : [],
        });
      }
      if (method === "GET" && path === `${goalPath}/plans/${initial.id}`) {
        return route.fulfill({ json: initial });
      }
      expect(method, `Unexpected Director write: ${path}`).toBe("GET");
      return route.fallback();
    },
  );
  return Object.assign(state, { project });
}

function composer(page: Page) {
  return page.getByRole("complementary", { name: "项目导演对话" });
}

async function startFilm(page: Page, text: string) {
  const panel = composer(page);
  await panel.getByRole("textbox", { name: "给导演的想法" }).fill(text);
  await panel.getByRole("button", { name: "制定完整制作方案" }).click();
  const conversation = panel.getByRole("region", { name: "本次制作方案与进度" });
  await expect(conversation.getByRole("button", { name: "确认方案并持续制作" })).toBeVisible();
  return conversation;
}

async function openGoals(page: Page) {
  const panel = composer(page);
  await panel.getByRole("button", { name: "持续目标", exact: true }).click();
  return panel.getByRole("region", { name: "项目持续目标" });
}

async function confirmPlan(page: Page, subject: ReturnType<Page["getByRole"]>, label: string) {
  await subject.getByRole("button", { name: label, exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "核对制作授权" });
  await expect(dialog).toBeVisible();
  await dialog.getByRole("button", { name: label, exact: true }).click();
  await expect(dialog).toBeHidden();
}

test("a newly created project opens central production when a plan arrives without replacing the right Director input", async ({
  page,
}) => {
  const title = "馆藏灯影的首次制作";
  const state = await installFilmConversation(page, "single_comic", title);
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.route("**/api/v1/workspaces", (route) =>
    route.fulfill({ json: [{ id: WORKSPACE_ID, name: "创作空间" }] }),
  );
  await page.route(`**/api/v1/workspaces/${WORKSPACE_ID}/projects**`, (route) =>
    route.fulfill({ json: [] }),
  );
  await page.route(`**${projectPath}/scenes`, (route) => route.fulfill({ json: [] }));
  await page.route(`**${projectPath}/shots`, (route) => route.fulfill({ json: [] }));
  await page.route(`**${projectPath}/script`, (route) =>
    route.fulfill({ json: { document: null, episodes: [], proposals: [] } }),
  );
  const creations: unknown[] = [];
  await page.route("**/api/v1/projects", (route) => {
    if (route.request().method() !== "POST") return route.fallback();
    creations.push(route.request().postDataJSON());
    return route.fulfill({ status: 201, json: state.project });
  });
  await page.goto("/");
  await expect(page.getByRole("heading", { name: "项目大厅", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "新建单集漫剧", exact: true }).click();
  await expect(page).toHaveURL(`/projects/${PROJECT_ID}`);
  expect(creations).toEqual([
    expect.objectContaining({ work_type: "single_comic", workspace_id: WORKSPACE_ID }),
  ]);

  const workspace = page.getByTestId("project-workspace");
  const director = composer(page);
  const input = director.getByRole("textbox", { name: "给导演的想法" });
  const tools = workspace.getByRole("navigation", { name: "项目工具" });
  const templates = workspace.getByRole("group", { name: "创作模板" });
  const screening = workspace.getByRole("region", { name: "作品放映台" });
  await expect(workspace).toHaveAttribute("data-layout", "initial");
  await expect(screening).toBeHidden();
  await expect(templates.getByRole("button", { name: "单集漫剧", exact: true })).toBeVisible();
  await input.evaluate((element) => element.setAttribute("data-initial-composer", "true"));
  const [left, initialCenter, right] = await Promise.all([
    tools.boundingBox(),
    templates.boundingBox(),
    director.boundingBox(),
  ]);
  expect(left!.x + left!.width).toBeLessThanOrEqual(initialCenter!.x + 1);
  expect(initialCenter!.x + initialCenter!.width).toBeLessThanOrEqual(right!.x + 1);

  await startFilm(page, title);
  await expect(workspace).toHaveAttribute("data-layout", "expanded");
  await expect(templates).toHaveCount(0);
  await expect(screening).toBeVisible();
  await expect(input).toHaveAttribute("data-initial-composer", "true");
  await expect(page.locator("#project-director-message")).toHaveCount(1);
  await expect
    .poll(async () => {
      const left = (await tools.boundingBox())!;
      const center = (await screening.boundingBox())!;
      const right = (await director.boundingBox())!;
      return (
        left.x + left.width <= center.x + 1 &&
        center.x + center.width <= right.x + 1 &&
        center.width > right.width
      );
    })
    .toBe(true);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(state.writes).toEqual(["create_goal"]);
  expect(state.confirmations).toEqual([]);
  expect(state.productionWrites).toEqual([]);
});

const cases: { workType: WorkType; title: string; episodeCount: number; output: string }[] = [
  { workType: "animation_promo", title: "水巷宣传片", episodeCount: 1, output: "MP4" },
  { workType: "single_comic", title: "灯影单集漫剧", episodeCount: 1, output: "MP4、SRT" },
  { workType: "serial_comic", title: "两集水巷灯会", episodeCount: 2, output: "MP4、SRT" },
];

for (const { workType, title, episodeCount, output } of cases) {
  test(`${title}在同一对话一次确认方案，只交付已完成的集`, async ({ page }) => {
    const state = await installFilmConversation(page, workType, title);
    await page.goto(`/projects/${PROJECT_ID}`);
    const conversation = await startFilm(page, title);
    let card = conversation.getByRole("region", { name: "完整制作方案" });
    await expect(card.getByText(`共 ${episodeCount} 集。`, { exact: false })).toBeVisible();
    await card.getByRole("button", { name: "第 1 集 · 水巷亮灯" }).click();
    await expect(
      card.getByText(new RegExp(`交付\\s*${output}。`)).filter({ visible: true }),
    ).toBeVisible();
    await card.getByRole("button", { name: "本集故事与片段安排" }).click();
    await expect(card.getByText("第 1 集的馆藏灯影")).toBeVisible();
    if (workType === "serial_comic") {
      await card.getByRole("button", { name: "第 2 集 · 桥头灯廊" }).click();
      await card.getByRole("button", { name: "第 1 项生成 · fixture/video" }).click();
      await expect(card.getByText(videoPrompt, { exact: true })).toBeVisible();
      await expect(card.getByText(/media\.example\.test/)).toBeVisible();
      await expect(card.getByText(/本次预计新增 1 次供应商操作，目标累计上限 1 次/)).toBeVisible();
    }
    expect(state.writes).toEqual(["create_goal"]);
    expect(state.messages[0]).toMatchObject({ intent: "create_goal", content: title });
    await expect(card.getByRole("link", { name: "下载本集 MP4" })).toHaveCount(0);
    await confirmPlan(page, conversation, "确认方案并持续制作");
    await expect(conversation.getByRole("button", { name: "确认方案并持续制作" })).toHaveCount(0);
    await expect(conversation.getByText("待交付", { exact: true })).toBeVisible();
    await expect(conversation.getByText("当前状态 · 等待已受理的制作任务")).toBeVisible();
    await expect(conversation.getByText(/已完成 0 \/ \d+ 项/)).toBeVisible();
    expect(state.writes).toEqual(["create_goal", "accepted"]);

    finishEpisode(state.plan, 1);
    if (episodeCount === 1) state.run.status = "succeeded";
    await page.reload();
    const goals = await openGoals(page);
    card = goals.getByRole("region", { name: "完整制作方案" });
    await card.getByRole("button", { name: "第 1 集 · 水巷亮灯" }).click();
    const first = card.getByRole("region", { name: "第 1 集成片" });
    const video = `${projectPath}/artifacts/film-video-1/content?workspace_id=${WORKSPACE_ID}`;
    await expect(first.getByLabel("第 1 集成片播放器")).toHaveAttribute("src", video);
    await expect(first.getByRole("link", { name: "下载本集 MP4" })).toHaveAttribute("href", video);
    await expect(first.getByRole("link", { name: "查看本集成片与剪辑" })).toHaveAttribute(
      "href",
      `/projects/${PROJECT_ID}?tool=editing&sessionId=film-cut-1`,
    );
    if (workType === "animation_promo") {
      await expect(first.getByRole("link", { name: "下载本集字幕" })).toHaveCount(0);
    } else {
      await expect(first.getByRole("link", { name: "下载本集字幕" })).toHaveAttribute(
        "href",
        `${projectPath}/artifacts/film-subtitles-1/content?workspace_id=${WORKSPACE_ID}`,
      );
    }
    if (workType === "serial_comic") {
      await card.getByRole("button", { name: "第 2 集 · 桥头灯廊" }).click();
      await expect(card.getByText("核验并交付文件 · 待开始")).toBeVisible();
      await expect(card.getByRole("region", { name: "第 2 集成片" })).toHaveCount(0);
      await expect(card.getByRole("link", { name: "下载本集 MP4" })).toHaveCount(1);
      await expect(goals.getByText("待交付", { exact: true })).toBeVisible();
    }
    expect(state.productionWrites).toEqual([]);
    expect(state.writes).toEqual(["create_goal", "accepted"]);
  });
}

test("拒绝待确认方案后不创建执行，也不显示成片", async ({ page }) => {
  const state = await installFilmConversation(page, "single_comic", "水巷灯影");
  await page.goto(`/projects/${PROJECT_ID}`);
  const conversation = await startFilm(page, "水巷灯影");
  await conversation.getByRole("button", { name: "拒绝计划" }).click();
  await expect(conversation.getByText("此计划已拒绝")).toBeVisible();
  await expect(conversation.getByRole("button", { name: "确认方案并持续制作" })).toHaveCount(0);
  await expect(conversation.getByRole("link", { name: "下载本集 MP4" })).toHaveCount(0);
  expect(state.run.current_plan_id).toBeNull();
  expect(state.writes).toEqual(["create_goal", "rejected"]);
  expect(state.productionWrites).toEqual([]);
});

test("宣传片从一句要求到播放和下载，查看原因、恢复、审片及局部修改都留在原对话", async ({
  page,
}) => {
  const title = "用馆藏资料做一条灯影宣传片，带字幕";
  const state = await installFilmConversation(page, "animation_promo", title);
  const expectedReviewId = "lantern-review";
  const recoveryPath = "/api/v1/maintenance/media-node-runs/original-video/replay";
  const reviewPath = `${projectPath}/shots/lantern-shot`;
  const artifactBase = `${projectPath}/artifacts`;
  const videoFixture = "public/examples/lantern-scene.mp4";
  let recoveries = 0;
  let reviews = 0;
  const waitingStep = step("adopt_media", 1, "lantern-show") as Schema["CompleteFilmStepPreview"];
  await page.route(
    (url) => url.pathname === recoveryPath,
    (route) => {
      expect(route.request().postDataJSON()).toEqual({
        project_id: PROJECT_ID,
        expected_failed_at: date,
      });
      recoveries++;
      state.run.wait_reason = "review_required";
      waitingStep.wait_reason = "REVIEW_REQUIRED";
      waitingStep.review_target = {
        shot_id: "lantern-shot",
        artifact_id: "lantern-candidate",
        stage: "video",
        review_node_run_id: expectedReviewId,
        reason: "REVIEW_REQUIRED",
      };
      return route.fulfill({
        json: { kind: "media_node_run", id: "original-video", applied: true, replayed_at: date },
      });
    },
  );
  await page.route(
    (url) => url.pathname === `${reviewPath}/review-summary`,
    (route) => {
      const params = new URL(route.request().url()).searchParams;
      expect(params.get("artifact_id")).toBe("lantern-candidate");
      expect(params.get("stage")).toBe("formal_video");
      return route.fulfill({
        json: {
          artifact_id: "lantern-candidate",
          review_node_run_id: expectedReviewId,
          review_artifact_id: "lantern-review-evidence",
          shot_version: 4,
          machine_status: "needs_human",
        },
      });
    },
  );
  await page.route(
    (url) => url.pathname === `${reviewPath}/review-decisions`,
    (route) => {
      const body = route.request().postDataJSON();
      expect(body).toMatchObject({
        artifact_id: "lantern-candidate",
        review_node_run_id: expectedReviewId,
        expected_shot_version: 4,
        decision: "approved",
      });
      reviews++;
      waitingStep.status = "succeeded";
      waitingStep.wait_reason = null;
      waitingStep.review_target = null;
      state.run.wait_reason = "production_pending";
      return route.fulfill({ json: { ...body, id: "lantern-decision" } });
    },
  );
  await page.route(
    (url) => url.pathname === `${artifactBase}/lantern-candidate/content`,
    (route) => route.fulfill({ contentType: "video/mp4", path: videoFixture }),
  );
  await page.route(
    (url) => url.pathname.startsWith(`${artifactBase}/director-ia-download.`),
    (route) => route.continue(),
  );

  await page.goto(`/projects/${PROJECT_ID}`);
  const conversation = await startFilm(page, title);
  const panel = composer(page);
  const draft = panel.getByRole("textbox", { name: "给导演的想法" });
  await expect(conversation.getByRole("region", { name: "完整制作方案" })).toBeVisible();
  expect(state.writes).toEqual(["create_goal"]);
  await confirmPlan(page, conversation, "确认方案并持续制作");

  waitingStep.status = "waiting_user";
  waitingStep.wait_reason = "PROVIDER_MEDIA_DOWNLOAD_FAILED";
  waitingStep.receipt = { download_recovery: { node_run_id: "original-video", failed_at: date } };
  state.plan.complete_film!.episodes[0].steps.unshift(waitingStep);
  state.run.wait_reason = "media_download_failed";
  await expect(conversation.getByText("供应商已返回结果，素材下载失败。")).toBeVisible();
  await draft.fill("为什么卡住了？");
  await panel.getByTestId("director-agent-send").click();
  await expect(draft).toHaveValue("");
  expect(state.messages.at(-1)).toMatchObject({
    intent: "director",
    master_run_id: state.run.id,
    expected_run_revision: state.run.revision,
  });
  expect(recoveries).toBe(0);
  await conversation.getByRole("button", { name: "重新下载原素材" }).click();
  await conversation.getByRole("button", { name: "查看这次候选并作出审片决定" }).click();
  await expect(conversation.getByLabel("本次制作的视频候选")).toHaveAttribute(
    "src",
    /lantern-candidate/,
  );
  await expect(conversation.getByRole("button", { name: "通过并设为正式" })).toHaveCount(0);
  await conversation.getByRole("textbox", { name: "视频审片判断理由" }).fill("已核对当前镜头");
  await conversation.getByRole("button", { name: "通过此素材" }).click();
  await expect(conversation.getByText("当前状态 · 等待已受理的制作任务")).toBeVisible();

  await conversation.getByRole("button", { name: "暂停目标" }).click();
  await expect(conversation.getByText("已暂停", { exact: true })).toBeVisible();
  const change = "只改片尾字幕，其余保留";
  await draft.fill(change);
  await panel.getByRole("button", { name: "按这条要求调整制作方案" }).click();
  await expect(conversation.getByText("当前计划 v1，待确认 v2。")).toBeVisible();
  await confirmPlan(page, conversation, "确认更换并继续制作");
  expect(state.run.current_plan_revision).toBe(2);

  finishEpisode(state.plan, 1);
  const receipt = state.plan.complete_film!.episodes[0].steps.find(
    (entry) => entry.key === "deliver",
  )!.receipt!;
  receipt.artifact_id = "director-ia-download.mp4";
  receipt.subtitle_artifact_id = "director-ia-download.srt";
  receipt.timeline_version = 2;
  state.run.status = "succeeded";
  state.run.wait_reason = null;
  state.run.available_actions = [];
  state.run.last_verification = {
    source: "system",
    satisfied: true,
    checks: [
      {
        rule_id: "fixture_delivery",
        satisfied: true,
        evidence_refs: [
          {
            episode_id: "lantern-episode",
            episode_number: 1,
            export_id: "film-export-1",
            mp4_artifact_id: "director-ia-download.mp4",
            srt_artifact_id: "director-ia-download.srt",
            blockers: [],
          },
        ],
      },
    ],
  };
  const delivery = conversation.getByRole("region", { name: "第 1 集成片" });
  await expect(delivery.getByText("第 1 集 · 剪辑 v2")).toBeVisible();
  const player = delivery.getByLabel("第 1 集成片播放器");
  await player.evaluate(async (element) => {
    const video = element as HTMLVideoElement;
    video.muted = true;
    await video.play();
  });
  await expect
    .poll(() => player.evaluate((element) => (element as HTMLVideoElement).currentTime))
    .toBeGreaterThan(0);
  const track = player.locator("track[kind='subtitles']");
  await expect(track).toHaveAttribute("src", /^blob:/);
  await expect
    .poll(() =>
      track.evaluate((element) => {
        const textTrack = (element as HTMLTrackElement).track;
        const cue = textTrack.cues?.[0];
        return cue instanceof VTTCue
          ? [textTrack.mode, cue.startTime, cue.endTime, cue.text]
          : null;
      }),
    )
    .toEqual(["showing", 0, 3, "桥头灯廊，延续旧街的灯俗。"]);
  for (const [label, filename] of [
    ["下载本集 MP4", "episode-1.mp4"],
    ["下载本集字幕", "episode-1.srt"],
  ]) {
    const [download] = await Promise.all([
      page.waitForEvent("download"),
      delivery.getByRole("link", { name: label }).click(),
    ]);
    expect(download.suggestedFilename()).toBe(filename);
    expect(await download.failure()).toBeNull();
    const downloaded = (await download.path())!;
    if (filename.endsWith(".mp4"))
      expect((await stat(downloaded)).size).toBe((await stat(videoFixture)).size);
    else expect(await readFile(downloaded, "utf8")).toContain("桥头灯廊，延续旧街的灯俗。");
  }
  await expect(page).toHaveURL(new RegExp(`/projects/${PROJECT_ID}$`));
  expect(recoveries).toBe(1);
  expect(reviews).toBe(1);
  expect(state.productionWrites).toEqual([`${reviewPath}/review-decisions`]);
  expect(state.writes).toEqual([
    "create_goal",
    "accepted",
    "continue_goal",
    "pause",
    "revise_goal",
    "accepted",
  ]);
});

test("从原交付版本继续修改，刷新保留草稿，同一对话创建独立待确认目标", async ({ page }) => {
  const state = await installFilmConversation(page, "single_comic", "已交付的灯会", {
    accepted: true,
  });
  finishEpisode(state.plan, 1);
  state.run.status = "succeeded";
  state.run.available_actions = [];
  const originalId = state.run.id;
  const originalVersion = state.run.revision;
  await page.goto(`/projects/${PROJECT_ID}`);
  const panel = composer(page);
  const text = "把开头缩短，片尾加上现在已经有许可的桥头静图。";
  const editor = panel.getByRole("textbox", { name: "给导演的想法" });
  await editor.fill(text);
  const old = await openGoals(page);
  await old.getByRole("button", { name: "在这版成片上修改", exact: true }).click();
  const revision = panel.getByRole("group", { name: "已交付修改依据" });
  await expect(revision).toContainText("已交付的灯会");
  await expect(editor).toHaveValue(text);
  expect(state.writes).toEqual([]);
  await page.reload();
  await expect(revision).toBeVisible();
  await expect(editor).toHaveValue(text);
  await panel.getByRole("button", { name: "按这版制定新方案", exact: true }).click();
  await expect(
    panel
      .getByRole("region", { name: "本次制作方案与进度" })
      .getByRole("button", { name: "确认方案并持续制作", exact: true }),
  ).toBeVisible();
  await expect(revision).toHaveCount(0);
  expect(state.writes).toEqual(["create_goal"]);
  expect(state.messages).toHaveLength(1);
  expect(state.messages[0]).toMatchObject({
    content: text,
    intent: "create_goal",
    delivered_film_base: {
      master_run_id: originalId,
      plan_id: state.plan.id,
      plan_revision: state.plan.revision,
      plan_hash: state.plan.plan_hash,
    },
  });
  expect(state.messages[0].master_run_id).toBeUndefined();
  expect(state.successor?.run.id).not.toBe(originalId);
  expect([state.run.status, state.run.revision]).toEqual(["succeeded", originalVersion]);
  expect(state.plan.decision_status).toBe("accepted");
  await panel.getByRole("button", { name: "查看原方案", exact: true }).click();
  await expect(panel.getByRole("heading", { name: "已交付的灯会", exact: true })).toBeVisible();
  expect(state.productionWrites).toEqual([]);
});

test("确认字幕修订时区分原交付和仅需重导的分集", async ({ page }) => {
  const shared = { story: "retain", visuals: "retain", audio: "retain" } as const;
  const state = await installFilmConversation(page, "serial_comic", "古桥灯影", {
    accepted: true,
    deliveredImpacts: [
      {
        ...shared,
        episode_number: 1,
        subtitles: "retain",
        editing: "retain",
        export: "retain",
        caption_only: false,
        new_provider_calls: 0,
      },
      {
        ...shared,
        episode_number: 2,
        subtitles: "redo",
        editing: "redo",
        export: "redo",
        caption_only: true,
        new_provider_calls: 0,
      },
    ],
  });
  finishEpisode(state.plan, 1);
  finishEpisode(state.plan, 2);
  state.run.status = "succeeded";
  state.run.available_actions = [];
  await page.goto(`/projects/${PROJECT_ID}`);
  const panel = composer(page);
  const editor = panel.getByRole("textbox", { name: "给导演的想法" });
  await editor.fill("只改第二集一个错字，不改画面或原音轨。");
  const old = await openGoals(page);
  await old.getByRole("button", { name: "在这版成片上修改", exact: true }).click();
  await panel.getByRole("button", { name: "按这版制定新方案", exact: true }).click();
  const proposed = panel.getByRole("region", { name: "本次制作方案与进度" });
  await proposed.getByRole("button", { name: "确认方案并持续制作", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "核对制作授权" });
  const rows = dialog.getByRole("list", { name: "逐集修改影响" }).getByRole("listitem");
  await expect(rows).toHaveCount(2);
  await expect(rows.nth(0)).toContainText("第 1 集 · 保留原交付文件");
  await expect(rows.nth(1)).toContainText("第 2 集 · 只改字幕，重新导出本集");
  await expect(rows.nth(1)).toContainText("画面保留");
  await expect(rows.nth(1)).toContainText("音轨保留");
  await expect(rows.nth(1)).toContainText("本集不新增供应商操作");
  expect(state.writes).toEqual(["create_goal"]);
  expect(state.productionWrites).toEqual([]);
});

test("收到其他项目的目标回执时不读取其方案", async ({ page }) => {
  const state = await installFilmConversation(page, "single_comic", "水巷灯影");
  state.run.project_id = "other-project";
  await page.goto(`/projects/${PROJECT_ID}`);
  const panel = composer(page);
  const draft = panel.getByRole("textbox", { name: "给导演的想法" });
  await draft.fill("制定水巷灯影的制作方案");
  await Promise.all([
    page.waitForResponse((response) => new URL(response.url()).pathname === goalPath),
    panel.getByRole("button", { name: "制定完整制作方案" }).click(),
  ]);
  await expect(draft).toHaveValue("");
  await expect(panel.getByRole("region", { name: "完整制作方案" })).toHaveCount(0);
  expect(state.planReads).toBe(0);
  expect(state.productionWrites).toEqual([]);
});

for (const continueAfterApply of [false, true]) {
  test(`暂停仍可讨论，修改冲突保留草稿，原地确认替换${continueAfterApply ? "并继续制作" : "保持暂停"}`, async ({
    page,
  }) => {
    const state = await installFilmConversation(page, "serial_comic", "两集水巷灯会", {
      accepted: true,
    });
    finishEpisode(state.plan, 1);
    await page.goto(`/projects/${PROJECT_ID}`);
    const goalsList = await openGoals(page);
    const panel = composer(page);
    const draft = panel.getByRole("textbox", { name: "给导演的想法" });
    await goalsList.getByRole("button", { name: "暂停目标" }).click();
    await expect(goalsList.getByText("已暂停", { exact: true })).toBeVisible();
    await goalsList.getByRole("button", { name: "继续讨论这个目标" }).click();
    const goals = panel.getByRole("region", { name: "本次制作方案与进度" });
    await draft.fill("核对第二集字幕的文化用语");
    await page.reload();
    await expect(draft).toHaveValue("核对第二集字幕的文化用语");
    await expect(panel.getByText("继续讨论 · 两集水巷灯会")).toBeVisible();
    expect(state.writes).toEqual(["pause"]);
    await panel.getByTestId("director-agent-send").click();
    await expect(draft).toHaveValue("");
    expect(state.messages[0]).toMatchObject({
      content: "核对第二集字幕的文化用语",
      intent: "director",
      master_run_id: state.run.id,
      expected_run_revision: state.run.revision,
    });
    await expect(goals.getByText("已暂停", { exact: true })).toBeVisible();

    const instruction = "保留第一集的成片，调整第二集的字幕";
    const oldRevision = state.run.revision;
    state.rejectNextRevision = true;
    await draft.fill(instruction);
    await panel.getByRole("button", { name: "按这条要求调整制作方案" }).click();
    await expect(
      panel.getByText("制作目标已更新，请按最新目标调整方案。", { exact: true }),
    ).toBeVisible();
    await expect(draft).toHaveValue(instruction);
    expect(state.plan.id).toBe("film-plan-1");
    expect(state.messages[1]).toMatchObject({
      intent: "revise_goal",
      master_run_id: state.run.id,
      expected_run_revision: oldRevision,
      content: instruction,
    });

    await panel.getByRole("button", { name: "按这条要求调整制作方案" }).click();
    await expect(goals.getByText("当前计划 v1，待确认 v2。")).toBeVisible();
    expect(state.messages[2]).toMatchObject({
      intent: "revise_goal",
      master_run_id: state.run.id,
      expected_run_revision: oldRevision + 1,
      content: instruction,
    });
    expect(state.run.current_plan_id).toBe("film-plan-1");
    const changes = goals.getByRole("region", { name: "本次方案修改" });
    await expect(changes.getByText("未改动：第 1 集。")).toBeVisible();
    await changes.getByRole("button", { name: "第 2 集 · 第 1 个剪辑片段" }).click();
    await expect(changes.getByText("下一集来到桥头。", { exact: true })).toBeVisible();
    await expect(changes.getByText("桥头灯廊，延续旧街的灯俗。", { exact: true })).toBeVisible();
    const card = goals.getByRole("region", { name: "完整制作方案" });
    await card.getByRole("button", { name: "第 1 集 · 水巷亮灯" }).click();
    await expect(card.getByText("保留已有剪辑。")).toBeVisible();
    await card.getByRole("button", { name: "第 2 集 · 桥头灯廊" }).click();
    await card.getByRole("button", { name: "本集故事与片段安排" }).last().click();
    await expect(card.getByText("5 秒 · 桥头灯廊，延续旧街的灯俗。")).toBeVisible();
    expect(state.writes).toEqual(["pause", "continue_goal", "revise_goal", "revise_goal"]);

    await confirmPlan(page, goals, continueAfterApply ? "确认更换并继续制作" : "确认更换计划");
    await expect(goals.getByRole("article", { name: instruction })).toBeVisible();
    expect(state.confirmations).toEqual([
      {
        decisions: [{ item_id: state.plan.decision_ref, decision: "accepted" }],
        continue_after_apply: continueAfterApply,
      },
    ]);
    await expect(card.getByRole("region", { name: "第 1 集成片" })).toBeVisible();
    expect(state.run.current_plan_id).toBe("film-plan-2");
    if (continueAfterApply) {
      await goals.getByRole("button", { name: "查看历史方案" }).click();
      await expect(goals.getByRole("button", { name: "v1 · 已确认" })).toBeVisible();
    }
    if (!continueAfterApply) {
      await expect(goals.getByText("已暂停", { exact: true })).toBeVisible();
      await goals.getByRole("button", { name: "恢复目标" }).click();
    }
    await expect(goals.getByText("待交付", { exact: true })).toBeVisible();
    await goals.getByRole("button", { name: "取消目标" }).click();
    const cancel = page.getByRole("dialog", { name: "取消目标" });
    await expect(cancel.getByText(/已完成的成果和回执会保留/)).toBeVisible();
    await cancel.getByRole("button", { name: "返回" }).click();
    await expect(cancel).toBeHidden();
    expect(state.writes).toEqual([
      "pause",
      "director",
      "revise_goal",
      "revise_goal",
      "accepted",
      ...(!continueAfterApply ? ["resume"] : []),
    ]);
    await draft.fill("这份尚未发出的目标草稿");
    await goals.getByRole("button", { name: "取消目标" }).click();
    await cancel.getByRole("button", { name: "确认取消目标" }).click();
    await expect(goals.getByText("已取消", { exact: true })).toBeVisible();
    await expect(
      panel.getByText("这项制作目标已结束。草稿已保留，退出目标讨论后可以继续。"),
    ).toBeVisible();
    await expect(panel.getByTestId("director-agent-send")).toBeDisabled();
    await expect(draft).toHaveValue("这份尚未发出的目标草稿");
    await panel.getByRole("button", { name: "退出目标讨论", exact: true }).click();
    await expect(draft).toHaveValue("这份尚未发出的目标草稿");
    await draft.fill("另讨论展览导语");
    await panel.getByTestId("director-agent-send").click();
    await expect.poll(() => state.messages.length).toBe(4);
    expect(state.messages[3]).toMatchObject({ intent: "director", content: "另讨论展览导语" });
    expect(state.messages[3]).not.toHaveProperty("master_run_id");
    expect(state.productionWrites).toEqual([]);
  });
}

test("窄屏能键盘查看授权，返回时保留草稿且没有发起制作", async ({ page }) => {
  const title = "两集水巷灯会";
  const state = await installFilmConversation(page, "serial_comic", title);
  await page.route(
    (url) => [`${projectPath}/shots`, `${projectPath}/assets`].includes(url.pathname),
    (route) => route.fulfill({ json: [] }),
  );
  await page.goto(`/projects/${PROJECT_ID}`);
  await startFilm(page, title);
  const draft = composer(page).getByRole("textbox", { name: "给导演的想法" });
  await draft.fill("保留这条补充要求");
  await page.setViewportSize({ width: 640, height: 600 });
  const panel = composer(page);
  await expect(draft).toBeVisible();
  await expect(draft).toHaveValue("保留这条补充要求");
  const confirm = panel.getByRole("button", { name: "确认方案并持续制作", exact: true });
  await confirm.focus();
  await page.keyboard.press("Enter");
  const decision = page.getByRole("dialog", { name: "核对制作授权" });
  await expect(decision.getByText(/本次预计新增 1 次供应商操作/)).toBeVisible();
  expect(state.confirmations).toEqual([]);
  await page.keyboard.press("Escape");
  await expect(decision).toBeHidden();
  await expect(page.getByTestId("director-authorization")).toHaveCount(0);
  await expect(confirm).toBeFocused();
  await expect(draft).toHaveValue("保留这条补充要求");
  expect(state.writes).toEqual(["create_goal"]);
  expect(state.productionWrites).toEqual([]);
});

test("较早对话以当前项目线程分页且不重复最新一页", async ({ page }) => {
  // Both pages must scroll: returning from the shorter page queues a real scroll event.
  await page.setViewportSize({ width: 1440, height: 580 });
  const state = await installFilmConversation(page, "single_comic", "水巷灯影");
  const messages: Schema["DirectorAgentMessageRead"][] = Array.from({ length: 27 }, (_, index) => ({
    id: `message-${index}`,
    turn_id: null,
    role: "user",
    content: `剧情讨论第 ${index + 1} 条`,
    created_at: date,
  }));
  await page.route(
    (url) => url.pathname === threadPath,
    (route) => {
      const offset = Number(new URL(route.request().url()).searchParams.get("offset") ?? 7);
      return route.fulfill({
        json: {
          ...thread,
          messages: messages.slice(offset, offset + 20),
          offset,
          limit: 20,
          total: 27,
          has_more: offset < 7,
          has_previous: offset > 0,
        },
      });
    },
  );
  await page.goto(`/projects/${PROJECT_ID}`);
  const log = composer(page).getByRole("log", { name: "项目对话记录" });
  await expect(log.getByText("剧情讨论第 27 条", { exact: true })).toBeVisible();
  const latestHeight = await log.evaluate((element) => element.scrollHeight);
  await log.getByRole("button", { name: "查看更早的对话" }).click();
  await expect(log.getByText("剧情讨论第 1 条", { exact: true })).toBeVisible();
  await expect(log.getByText("剧情讨论第 8 条", { exact: true })).toHaveCount(0);
  await expect.poll(() => log.evaluate((element) => element.scrollTop)).toBe(0);
  const olderSize = await log.evaluate((element) => ({
    content: element.scrollHeight,
    viewport: element.clientHeight,
  }));
  expect(olderSize.content).toBeGreaterThan(olderSize.viewport);
  expect(latestHeight).toBeGreaterThan(olderSize.content);
  await log.getByRole("button", { name: "返回最新对话" }).click();
  await expect(log.getByText("剧情讨论第 8 条", { exact: true })).toBeVisible();
  await expect
    .poll(() =>
      log.evaluate((element) => element.scrollHeight - element.clientHeight - element.scrollTop),
    )
    .toBeLessThan(2);
  expect(state.writes).toEqual([]);
});

test("授权确认前重新读取计划并阻止已经失效的版本", async ({ page }) => {
  const title = "两集水巷灯会";
  const state = await installFilmConversation(page, "serial_comic", title);
  // Start from an existing pending plan; creation's completion refresh is a separate flow.
  state.created = true;
  state.run.wait_reason = "user_decision";
  await page.goto(`/projects/${PROJECT_ID}`);
  const conversation = await openGoals(page);
  const open = conversation.getByRole("button", { name: "确认方案并持续制作", exact: true });
  await expect(open).toBeEnabled();
  state.plan.complete_film!.input_stale_reasons = ["story_changed"];
  await open.click();
  const dialog = page.getByRole("dialog", { name: "核对制作授权" });
  await expect(dialog.getByText("计划或目标状态已变化，请返回核对。")).toBeVisible();
  await expect(dialog.getByRole("button", { name: "确认方案并持续制作" })).toBeDisabled();
  await dialog.getByRole("button", { name: "返回核对方案" }).click();
  await expect(conversation.getByRole("button", { name: "按最新状态重新拟定方案" })).toBeVisible();
  expect(state.writes).toEqual([]);
  expect(state.confirmations).toEqual([]);
  expect(state.productionWrites).toEqual([]);
});
