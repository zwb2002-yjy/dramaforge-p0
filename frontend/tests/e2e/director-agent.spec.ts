import { expect, test, type Page } from "@playwright/test";

import type { components } from "../../src/shared/api/generated";
import { directorTurnSummary } from "../fixtures/directorTurnSummary";
import {
  EDIT_SESSION_ID,
  installProfessionalMock,
  PROJECT_ID,
  SCENE_ID,
  SECOND_SHOT_ID,
  SHOT_ID,
  WORKSPACE_ID,
} from "./professional-mocks";

const BASE = `/api/v1/projects/${PROJECT_ID}/director`;
const PROMPT = "保留石桥原有拱洞，以平视中景呈现人物的犹豫。";
const DATE = "2026-11-11T00:00:00Z";
const PROJECT_THREAD = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa0";
const THREADS: Record<string, string> = {
  [SHOT_ID]: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1",
  [SECOND_SHOT_ID]: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2",
};
const PROJECT = `/api/v1/projects/${PROJECT_ID}`;
type AgentStatus = "thinking" | "completed" | "cancelled";
type RecordedRequest = {
  method: string;
  path: string;
  search: string;
  workspace: string | undefined;
  body: Record<string, unknown> | null;
};
type Round = {
  shotId: string;
  threadId: string;
  requestKey: string;
  content: string;
  status: AgentStatus;
  transportStatus: "submission_started" | "succeeded" | "unknown_submission";
  version: number;
  baseVersion: number;
  proposalStatus: "pending" | "applied" | "decided";
  itemStatus: "pending" | "accepted" | "rejected";
};

async function installAgentMock(
  page: Page,
  options: {
    loseResponse?: boolean;
    running?: boolean;
    receiptVisible?: boolean;
    beforeApplyReply?: () => Promise<void>;
  } = {},
) {
  const professional = await installProfessionalMock(page);
  const requests: RecordedRequest[] = [];
  const rounds = new Map<string, Round>();
  const state = { receiptVisible: options.receiptVisible ?? true };
  if (options.running) {
    rounds.set(THREADS[SHOT_ID], {
      shotId: SHOT_ID,
      threadId: THREADS[SHOT_ID],
      requestKey: "legacy-request",
      content: "过去已受理的镜头讨论",
      status: "thinking",
      transportStatus: "submission_started",
      version: 3,
      baseVersion: professional.shotVersion,
      proposalStatus: "pending",
      itemStatus: "pending",
    });
  }
  await page.route("**/api/v1/auth/me", (route) =>
    route.fulfill({
      json: { id: "agent-owner", email: "owner@example.com", display_name: "创作者" },
    }),
  );
  await page.route("**/api/v1/workspaces", (route) =>
    route.fulfill({ json: [{ id: WORKSPACE_ID, name: "文化工作空间" }] }),
  );
  const turnId = (round: Round) =>
    round.shotId === SHOT_ID
      ? "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb1"
      : "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb2";
  const proposalId = (round: Round) =>
    round.shotId === SHOT_ID
      ? "cccccccc-cccc-4ccc-8ccc-ccccccccccc1"
      : "cccccccc-cccc-4ccc-8ccc-ccccccccccc2";
  const itemId = (round: Round) =>
    `dddddddd-dddd-4ddd-8ddd-ddddddddddd${round.shotId === SHOT_ID ? 1 : 2}`;
  const receipt = (round: Round) => ({
    turn_id: turnId(round),
    thread_id: round.threadId,
    status: round.status,
    transport_status: round.transportStatus,
    assistant_message_id: round.status === "completed" ? "assistant-message" : null,
    proposal_ids: round.status === "completed" ? [proposalId(round)] : [],
    stop_reason:
      round.status === "completed"
        ? "completed"
        : round.status === "cancelled"
          ? "user_stop"
          : null,
    usage: { total_tokens: 15 },
    model_calls: round.status === "completed" ? 2 : 1,
    tool_calls: round.status === "completed" ? 2 : 1,
    version: round.version,
  });
  const acceptance = (round: Round) => ({
    thread_id: round.threadId,
    turn_id: turnId(round),
    user_message_id: `ffffffff-ffff-4fff-8fff-fffffffffff${round.shotId === SHOT_ID ? 1 : 2}`,
    master_run_id: null,
    status: "queued",
    accepted_revision: 1,
    read_url: `${BASE}/threads/${round.threadId}/requests?request_key=${encodeURIComponent(round.requestKey)}`,
    request_key: round.requestKey,
  });
  const turn = (round: Round): components["schemas"]["DirectorTurnRead"] => ({
    ...receipt(round),
    id: turnId(round),
    project_id: PROJECT_ID,
    workspace_id: WORKSPACE_ID,
    actor_id: "agent-owner",
    turn_kind: "agent",
    origin_agent_turn_id: null,
    scope_type: round.threadId === PROJECT_THREAD ? "project" : "shot",
    scope_entity_id: round.threadId === PROJECT_THREAD ? PROJECT_ID : round.shotId,
    request_key: round.requestKey,
    context_hash: "a".repeat(64),
    input_versions: { [`shot:${round.shotId}`]: round.baseVersion },
    intent_snapshot: {},
    model_resolution: { model_id: "litellm/owned/director" },
    transport_record_id: null,
    engine_version: "python:director-agent-loop-v1",
    state_schema_version: "director-agent-loop-v1",
    runtime_execution_id: "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
    runtime_revision: 1,
    request_summary: {},
    source_evidence_redacted: false,
    response_summary: {},
    token_usage: { total_tokens: 15 },
    reported_cost: null,
    cost_status: "unknown",
    currency: "USD",
    output_hash: "b".repeat(64),
    output_snapshot: { proposal_ids: receipt(round).proposal_ids },
    wait_reason: receipt(round).stop_reason,
    revision: round.version,
    proposal_id: receipt(round).proposal_ids[0] ?? null,
    dispatched_command_key: null,
    node_run_ids: [],
    step_count: 2,
    schema_repair_count: 0,
    deadline: null,
    last_error: null,
    created_at: DATE,
    updated_at: DATE,
  });

  await page.route(`**${BASE}/**`, async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const method = request.method();
    const path = url.pathname;
    const body = request.postDataJSON() as Record<string, unknown> | null;
    const workspace = request.headers()["x-workspace-id"];
    requests.push({ method, path, search: url.search, workspace, body });
    if (workspace !== WORKSPACE_ID) {
      await route.fulfill({ status: 404, json: { detail: "Project not found" } });
      return;
    }
    if (path === `${BASE}/capabilities`) {
      await route.fulfill({
        json: {
          effective_engine: "python",
          runtime_turns_available: true,
          manual_production_available: true,
        },
      });
      return;
    }
    if (path === `${BASE}/threads`) {
      if (method === "POST")
        expect(body).toEqual({ scope_type: "project", scope_entity_id: PROJECT_ID });
      await route.fulfill({
        status: method === "POST" ? 201 : 200,
        json: { id: PROJECT_THREAD, scope_type: "project", scope_entity_id: PROJECT_ID },
      });
      return;
    }
    const threadMatch = path.match(/\/threads\/([^/]+)(?:\/(messages|requests))?$/);
    if (threadMatch) {
      const [, threadId, action] = threadMatch;
      const projectThread = threadId === PROJECT_THREAD;
      const historicShot = Object.keys(THREADS).find((id) => THREADS[id] === threadId)!;
      if (action === "messages" && method === "POST") {
        expect(projectThread).toBe(true);
        expect(body?.request_key).toEqual(expect.any(String));
        const context = body?.ui_context as { selected_refs?: Array<{ kind: string; id: string }> };
        const shotId = context.selected_refs?.find((ref) => ref.kind === "shot")?.id;
        expect(shotId).toBeTruthy();
        expect(body?.expected_versions).toMatchObject({
          [`shot:${shotId}`]: professional.shotVersion,
        });
        const round: Round = {
          shotId: shotId!,
          threadId,
          requestKey: String(body?.request_key),
          content: String(body?.content),
          status: options.running ? "thinking" : "completed",
          version: 3,
          transportStatus: options.running ? "submission_started" : "succeeded",
          baseVersion: professional.shotVersion,
          proposalStatus: "pending",
          itemStatus: "pending",
        };
        rounds.set(threadId, round);
        if (options.loseResponse) await route.abort("failed");
        else await route.fulfill({ status: 202, json: acceptance(round) });
        return;
      }
      const round = rounds.get(threadId);
      if (action === "requests" && method === "GET") {
        // The panel probes the receipt as soon as a request is pending, before
        // the POST round exists. Only a known round owns a key to compare.
        if (round) expect(url.searchParams.get("request_key")).toBe(round.requestKey);
        if (!round || !state.receiptVisible) {
          await route.fulfill({
            status: 404,
            json: { code: "AGENT_REQUEST_NOT_FOUND", detail: "Request not found" },
          });
        } else
          await route.fulfill({
            json: { acceptance: acceptance(round), turn: receipt(round) },
          });
        return;
      }
      if (!action && method === "GET") {
        const messages = round
          ? [
              {
                id: "user-message",
                turn_id: turnId(round),
                role: "user",
                content: round.content,
                created_at: DATE,
              },
              ...(round.status === "completed"
                ? [
                    {
                      id: "assistant-message",
                      turn_id: turnId(round),
                      role: "assistant",
                      content: "已准备提示词提案，请审阅后采纳。",
                      created_at: DATE,
                    },
                  ]
                : []),
            ]
          : [];
        await route.fulfill({
          json: {
            id: threadId,
            scope_type: projectThread ? "project" : "shot",
            scope_entity_id: projectThread ? PROJECT_ID : historicShot,
            messages,
            offset: 0,
            limit: 30,
            total: messages.length,
            has_more: false,
            has_previous: false,
          },
        });
        return;
      }
    }
    const round = [...rounds.values()].find(
      (value) => path.includes(turnId(value)) || path.includes(proposalId(value)),
    );
    if (round && path === `${BASE}/turns/${turnId(round)}/tools`) {
      await route.fulfill({
        json: {
          turn_id: turnId(round),
          offset: 0,
          limit: 30,
          tools: [
            {
              call_id: "read-shot",
              step: 1,
              name: "shot_get",
              version: "1",
              status: "completed",
              schema_hash: "c".repeat(64),
              args_hash: "d".repeat(64),
              result_hash: "e".repeat(64),
              ok: true,
              error: null,
              observed_versions: { [`shot:${round.shotId}`]: round.baseVersion },
              provenance: { source: "dramaforge", risk: "READ" },
              latency_ms: 12,
              created_at: DATE,
            },
          ],
        },
      });
      return;
    }
    if (round && path === `${BASE}/turns/${turnId(round)}` && method === "GET") {
      await route.fulfill({ json: turn(round) });
      return;
    }
    if (round && path === `${BASE}/agent/turns/${turnId(round)}/stop` && method === "POST") {
      expect(body?.expected_revision).toBe(round.version);
      expect(body?.request_key).toEqual(expect.any(String));
      round.status = "cancelled";
      if (round.transportStatus === "submission_started")
        round.transportStatus = "unknown_submission";
      round.version += 1;
      await route.fulfill({ json: receipt(round) });
      return;
    }
    if (round && path === `${BASE}/proposals/${proposalId(round)}/apply` && method === "POST") {
      const decisions = body?.decisions as Array<{ item_id: string; decision: string }>;
      expect(decisions).toHaveLength(1);
      expect(decisions[0].item_id).toBe(itemId(round));
      if (decisions[0].decision === "accepted" && round.itemStatus === "pending") {
        expect(professional.shotVersion).toBe(round.baseVersion);
        professional.imagePrompt = PROMPT;
        professional.shotVersion += 1;
        round.itemStatus = "accepted";
        round.proposalStatus = "applied";
      } else if (decisions[0].decision === "rejected") {
        round.itemStatus = "rejected";
        round.proposalStatus = "decided";
      }
      await options.beforeApplyReply?.();
      await route.fulfill({
        json: {
          accepted: round.itemStatus === "accepted" ? [itemId(round)] : [],
          rejected: round.itemStatus === "rejected" ? [itemId(round)] : [],
          failed: [],
        },
      });
      return;
    }
    if (round && path === `${BASE}/proposals/${proposalId(round)}` && method === "GET") {
      await route.fulfill({
        json: {
          id: proposalId(round),
          project_id: PROJECT_ID,
          thread_id: round.threadId,
          scope_type: "shot",
          scope_entity_id: round.shotId,
          status: round.proposalStatus,
          created_at: DATE,
          items: [
            {
              id: itemId(round),
              command: "shot.update_image_prompt",
              payload: { shot_id: round.shotId, image_prompt: PROMPT },
              expected_target_version: round.baseVersion,
              status: round.itemStatus,
              rationale: "保留地方文化资料中的石桥结构。",
              benefit: "",
              cost: "",
              risk: "",
              impact: "",
            },
          ],
        },
      });
      return;
    }
    if (path === `${BASE}/turns` && method === "GET") {
      await route.fulfill({
        json: [...rounds.values()]
          .filter(
            (value) =>
              value.threadId !== PROJECT_THREAD &&
              value.shotId === url.searchParams.get("scope_entity_id"),
          )
          .map((round) => directorTurnSummary(turn(round))),
      });
      return;
    }
    await route.fallback();
  });
  return { professional, requests, rounds, state };
}

async function revealProjectDirector(page: Page) {
  // The project director conversation is a permanent rail inside the workbench
  // (aside#project-chat-rail, data-testid="creative-direction"); there is no
  // separate expand control to click any more.
  await expect(page.getByTestId("creative-direction")).toBeVisible();
}

async function openAgent(page: Page) {
  // The conversation rail must stay interactive, so the project tools stay closed and
  // the shot scope is carried by sceneId/shotId.
  await page.goto(`/projects/${PROJECT_ID}?sceneId=${SCENE_ID}&shotId=${SHOT_ID}&focus=director`);
  await revealProjectDirector(page);
  const rail = page.locator("#project-chat-rail");
  await expect(rail).toHaveAccessibleName("项目导演对话");
  // Current scope label reads 当前讨论 · 第<N>镜 · <scene location>.
  await expect(rail.getByTestId("director-current-scope")).toContainText(/第1镜\s*·\s*雨夜街口/);
  const composer = page.getByLabel("给导演的想法", { exact: true });
  await expect(composer).toHaveCount(1);
  await expect(composer).toBeVisible();
  await expect(page.getByRole("radio", { name: "对话协作", exact: true })).toHaveCount(0);
}

async function sendInstruction(page: Page) {
  await page
    .getByLabel("给导演的想法", { exact: true })
    .fill("先核对当前镜头，再建议更克制的提示词。");
  await page.getByTestId("director-agent-send").click();
}

async function openStudio(page: Page) {
  // The scene workspace lives in the production tool drawer and needs a scene focus.
  if (
    !(await page
      .getByTestId("scene-workspace")
      .isVisible()
      .catch(() => false))
  ) {
    await page.goto(
      `/projects/${PROJECT_ID}?tool=production&focus=structure&sceneId=${SCENE_ID}&shotId=${SHOT_ID}`,
    );
  }
  await expect(page.getByTestId("scene-workspace")).toBeVisible({ timeout: 15_000 });
}

async function openPrompts(page: Page) {
  await openStudio(page);
  if (!(await page.getByLabel("图片提示词", { exact: true }).isVisible())) {
    await page
      .getByTestId("shot-design-prompts")
      .getByRole("button", { name: "提示词", exact: true })
      .click();
  }
  await expect(page.getByLabel("图片提示词", { exact: true })).toBeVisible();
}

function barrier() {
  let release!: () => void;
  const reached = new Promise<void>((resolve) => {
    release = resolve;
  });
  return { reached, release };
}

test("Project conversation requires explicit Apply to save the selected shot's prompt", async ({
  page,
}) => {
  const mock = await installAgentMock(page);
  const original = mock.professional.imagePrompt;
  await openAgent(page);
  await sendInstruction(page);
  await expect(page.getByTestId("director-agent-proposal")).toBeVisible();
  await expect(page.getByTestId("director-agent-before")).toContainText(original);
  await expect(page.getByTestId("director-agent-after")).toContainText(PROMPT);
  expect(mock.professional.shotVersion).toBe(1);
  expect(mock.requests.filter((item) => item.path.endsWith("/apply"))).toEqual([]);
  await page.getByTestId("director-agent-apply").click();
  await expect.poll(() => mock.professional.shotVersion).toBe(2);
  expect(mock.professional.imagePrompt).toBe(PROMPT);
  await openPrompts(page);
  await expect(page.getByLabel("图片提示词", { exact: true })).toHaveValue(PROMPT);
  await expect(page.getByTestId("shot-design-dirty")).toHaveCount(0);
  await expect(page.getByTestId("shot-design-conflict")).toHaveCount(0);
  await expect(page.getByTestId("shot-primary-save")).toHaveCount(0);
  await expect(
    page.getByTestId("shot-inspector").getByTestId("shot-design-saved-state"),
  ).toBeVisible();
  expect(
    mock.requests.filter((item) => item.method === "POST" && item.path.endsWith("/apply")),
  ).toHaveLength(1);
  expect(
    mock.professional.editing.requests.filter(
      (item) =>
        item.method !== "GET" && /\/(design|executions|execution-plan|formal)$/.test(item.path),
    ),
  ).toEqual([]);
});

test("five-shot prompt review accepts a mixed decision and survives focus changes and reload", async ({
  page,
}) => {
  const mock = await installAgentMock(page);
  const proposalId = "cccccccc-cccc-4ccc-8ccc-ccccccccccc1";
  const items = [1, 2, 4, 5].map((number) => ({
    id: `edit-${number}`,
    command: "shot.update_image_prompt",
    payload: {
      shot_id: number === 1 ? SHOT_ID : number === 2 ? SECOND_SHOT_ID : `shot-${number}`,
      image_prompt: `第${number}镜保留人物服装，调整为傍晚光线。`,
      prompt_basis: { scene_id: SCENE_ID, shot_number: number, before: `原来的第${number}镜。` },
    },
    expected_target_version: 1,
    status: "pending",
    rationale: "统一外景光线。",
    benefit: "",
    cost: "",
    risk: "",
    impact: "",
  }));
  const writes: unknown[] = [];
  await page.route(`**${BASE}/proposals/${proposalId}`, (route) =>
    route.fulfill({
      json: {
        id: proposalId,
        project_id: PROJECT_ID,
        thread_id: PROJECT_THREAD,
        scope_type: "scene",
        scope_entity_id: SCENE_ID,
        status: "pending",
        items,
        kept_shots: [
          {
            shot_id: "shot-3",
            expected_version: 1,
            shot_number: 3,
            scene_id: SCENE_ID,
            rationale: "室内不受自然光变化影响。",
          },
        ],
      },
    }),
  );
  await page.route(`**${BASE}/proposals/${proposalId}/apply`, async (route) => {
    const body = route.request().postDataJSON();
    writes.push(body);
    for (const { item_id, decision } of body.decisions) {
      const item = items.find((row) => row.id === item_id);
      if (item) item.status = decision;
    }
    await route.fulfill({
      json: { accepted: ["edit-1", "edit-2"], rejected: ["edit-4"], failed: [] },
    });
  });

  await openAgent(page);
  await page
    .getByLabel("给导演的想法", { exact: true })
    .fill("把这一场所有外景改成傍晚，保留人物、服装和对白。");
  await page.getByTestId("director-agent-send").click();
  const card = page.getByTestId("director-agent-proposal");
  await expect(card).toContainText("已核对 5 个镜头");
  await expect(card).toContainText("室内不受自然光变化影响");
  await expect(card).toContainText("新增媒体生成 0 次");
  await card.getByRole("button", { name: "采纳第 1 镜" }).click();
  await card.getByRole("button", { name: "采纳第 2 镜" }).click();
  await card.getByRole("button", { name: "拒绝第 4 镜" }).click();
  expect(writes).toEqual([]);
  await card.getByRole("button", { name: "确认所选决定（3）" }).click();
  await expect.poll(() => writes.length).toBe(1);
  expect(writes).toEqual([
    {
      decisions: [
        { item_id: "edit-1", decision: "accepted" },
        { item_id: "edit-2", decision: "accepted" },
        { item_id: "edit-4", decision: "rejected" },
      ],
      continue_after_apply: false,
    },
  ]);
  await expect(card.getByText("已采纳", { exact: true })).toHaveCount(2);
  await page.getByTestId(`shot-strip-card-${SECOND_SHOT_ID}`).click();
  await expect(card).toContainText("已拒绝");
  await page.reload();
  await expect(card.getByRole("button", { name: "采纳第 5 镜" })).toBeVisible();
  await expect(card.getByText("已采纳", { exact: true })).toHaveCount(2);
  expect(writes).toHaveLength(1);
  expect(
    mock.professional.editing.requests.filter(
      (item) =>
        item.method !== "GET" && /\/(design|executions|execution-plan|formal)$/.test(item.path),
    ),
  ).toEqual([]);
});

test("unsaved shot drafts block Agent send and Apply without discarding local edits", async ({
  page,
}) => {
  const mock = await installAgentMock(page);
  await openAgent(page);
  await sendInstruction(page);
  await expect(page.getByTestId("director-agent-proposal")).toBeVisible();
  // The shot design lives in the tool surface; the conversation rail stays usable beside it.
  await openStudio(page);
  await page.getByLabel("画面描述", { exact: true }).fill("尚未保存的地方文化画面修改");
  await expect(page.getByTestId("director-agent-dirty-guard")).toBeVisible();
  await expect(page.getByTestId("director-agent-send")).toBeDisabled();
  await expect(page.getByTestId("director-agent-apply")).toBeDisabled();
  await expect(page.getByLabel("画面描述", { exact: true })).toHaveValue(
    "尚未保存的地方文化画面修改",
  );
  expect(mock.professional.shotVersion).toBe(1);
  expect(mock.requests.filter((item) => item.path.endsWith("/apply"))).toEqual([]);
});

test("edits made while Apply is pending survive its response and server refetch", async ({
  page,
}) => {
  const submitted = barrier();
  const response = barrier();
  const mock = await installAgentMock(page, {
    beforeApplyReply: async () => {
      submitted.release();
      await response.reached;
    },
  });
  try {
    await openAgent(page);
    await sendInstruction(page);
    await expect(page.getByTestId("director-agent-proposal")).toBeVisible();
    await openPrompts(page);
    await page.getByTestId("director-agent-apply").click();
    await submitted.reached;
    const newDraft = "等待采纳回复期间，我新写的镜头提示词。";
    const newVisual = "等待期间新增的地方文化画面描述。";
    await page.getByLabel("图片提示词", { exact: true }).fill(newDraft);
    await page.getByLabel("画面描述", { exact: true }).fill(newVisual);
    await expect(page.getByTestId("director-agent-dirty-guard")).toBeVisible();
    response.release();
    await expect(page.getByTestId("director-agent-proposal")).toHaveCount(0);
    await expect(page.getByTestId("shot-design-conflict")).toBeVisible();
    await expect(page.getByLabel("图片提示词", { exact: true })).toHaveValue(newDraft);
    await expect(page.getByLabel("画面描述", { exact: true })).toHaveValue(newVisual);
    await expect(page.getByTestId("shot-design-dirty")).toBeVisible();
    expect(mock.professional.imagePrompt).toBe(PROMPT);
    expect(mock.professional.shotVersion).toBe(2);
    expect(
      mock.requests.filter((item) => item.method === "POST" && item.path.endsWith("/apply")),
    ).toHaveLength(1);
    expect(
      mock.professional.editing.requests.filter(
        (item) => item.method === "PATCH" && /\/(design|canvas)$/.test(item.path),
      ),
    ).toEqual([]);
  } finally {
    response.release();
  }
});

test("lost Agent response is recovered by the same request key using only GET, including reload", async ({
  page,
}) => {
  const mock = await installAgentMock(page, { loseResponse: true, receiptVisible: false });
  await openAgent(page);
  await sendInstruction(page);
  const refresh = page.getByRole("button", { name: "重新读取本次回执" });
  await expect(refresh).toBeVisible();
  await expect(page.getByTestId("director-agent-send")).toBeDisabled();
  // The panel fetches CSRF before the message POST; poll instead of racing it.
  const messageOf = () =>
    mock.requests.find((item) => item.method === "POST" && item.path.endsWith("/messages"));
  await expect.poll(() => Boolean(messageOf())).toBe(true);
  const message = messageOf()!;
  expect(message.body?.request_key).toEqual(expect.any(String));
  mock.state.receiptVisible = true;
  await refresh.click();
  await expect(page.getByTestId("director-agent-proposal")).toBeVisible();
  const writes = mock.requests.filter((item) => item.method === "POST").length;
  await page.reload();
  await revealProjectDirector(page);
  await expect(page.getByTestId("director-agent-proposal")).toBeVisible();
  expect(mock.requests.filter((item) => item.method === "POST")).toHaveLength(writes);
  expect(
    mock.requests.filter((item) => item.path.endsWith("/messages") && item.method === "POST"),
  ).toHaveLength(1);
  const lookups = mock.requests.filter((item) => item.path.endsWith("/requests"));
  expect(lookups.length).toBeGreaterThan(0);
  for (const lookup of lookups) {
    expect(lookup.method).toBe("GET");
    expect(new URLSearchParams(lookup.search).get("request_key")).toBe(message.body?.request_key);
  }
});

test("restored Agent identity never follows another shot or workspace", async ({ page }) => {
  const mock = await installAgentMock(page);
  await openAgent(page);
  await sendInstruction(page);
  await expect(page.getByTestId("director-agent-proposal")).toBeVisible();
  const writes = mock.requests.filter((item) => item.method === "POST").length;
  await page.getByTestId(`shot-strip-card-${SECOND_SHOT_ID}`).click();
  // Scope label format: 当前讨论 · 第<N>镜 · <scene location>.
  await expect(page.getByTestId("director-current-scope")).toContainText("第2镜");
  await expect(page.getByTestId("director-agent-proposal")).toHaveCount(0);
  await expect(page.getByLabel("给导演的想法", { exact: true })).toHaveValue("");
  expect(mock.requests.filter((item) => item.method === "POST")).toHaveLength(writes);
  await openAgent(page);
  await expect(page.getByTestId("director-agent-proposal")).toBeVisible();
  await page.evaluate(() => {
    sessionStorage.setItem("dramaforge.selected-workspace-id", "workspace-other");
    localStorage.setItem("dramaforge.selected-workspace-id", "workspace-other");
    window.dispatchEvent(new Event("dramaforge:selected-workspace-changed"));
  });
  await expect(page.getByTestId("director-agent-proposal")).toHaveCount(0);
  await expect(page.getByLabel("给导演的想法", { exact: true })).toHaveValue("");
  expect(
    mock.requests.filter(
      (item) =>
        item.workspace === "workspace-other" &&
        (item.method === "POST" || item.path.includes("/requests")),
    ),
  ).toEqual([]);
});

test("an active recovered Agent turn stops through its own stop endpoint", async ({ page }) => {
  const mock = await installAgentMock(page, { running: true });
  await openAgent(page);
  await expect(page.getByTestId("director-agent-panel")).toHaveCount(0);
  await page.getByRole("button", { name: "过往镜头对话与提案" }).click();
  await expect(page.getByTestId("director-agent-panel")).toContainText("过去已受理的镜头讨论");
  await expect(page.getByTestId("director-agent-stop")).toBeEnabled();
  await page.getByTestId("director-agent-stop").click();
  await expect(page.getByTestId("director-agent-status")).toContainText(/停止|取消/);
  const stops = mock.requests.filter(
    (item) => item.method === "POST" && item.path.endsWith("/stop"),
  );
  expect(stops).toHaveLength(1);
  expect(stops[0].path).toContain("/director/agent/turns/");
  expect(
    mock.requests.some((item) => item.method === "POST" && item.path.includes("/runtime/")),
  ).toBe(false);
  expect(mock.professional.shotVersion).toBe(1);
});

test("Agent controls and proposal comparison remain accessible in a narrow workbench", async ({
  page,
}) => {
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.setViewportSize({ width: 768, height: 1000 });
  await installAgentMock(page);
  await openAgent(page);
  const input = page.getByRole("textbox", { name: "给导演的想法", exact: true });
  await input.fill("检查角色的镜头表现。");
  const send = page.getByTestId("director-agent-send");
  await expect(send).toHaveAccessibleName(/发送|导演|建议/);
  await send.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByTestId("director-agent-proposal")).toBeVisible();
  await expect(page.getByTestId("director-agent-apply")).toHaveAccessibleName(/采纳|应用|保存/);
  await expect(page.getByTestId("director-agent-reject")).toHaveAccessibleName(/拒绝|不采纳/);
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    .toBe(true);
  const panel = await page.getByRole("complementary", { name: "项目导演对话" }).boundingBox();
  expect(panel).not.toBeNull();
  expect(panel!.x).toBeGreaterThanOrEqual(0);
  expect(panel!.x + panel!.width).toBeLessThanOrEqual(769);
  expect(errors).toEqual([]);
});

async function installProjectConversation(page: Page) {
  const bodyLog: Record<string, unknown>[] = [];
  const messages: Array<Record<string, unknown>> = [];
  const accepted = new Map<string, components["schemas"]["AgentRequestState"]>();
  const thread = { id: PROJECT_THREAD, scope_type: "project", scope_entity_id: PROJECT_ID };
  await page.route(
    (url) => url.pathname.startsWith(`${BASE}/threads`),
    async (route) => {
      const req = route.request();
      const url = new URL(req.url());
      if (url.pathname === `${BASE}/threads`) {
        expect(req.method()).toBe("GET");
        expect(url.searchParams.get("scope_type")).toBe("project");
        return route.fulfill({ json: thread });
      }
      expect(url.pathname.split("/")[7]).toBe(PROJECT_THREAD);
      if (url.pathname.endsWith("/messages")) {
        const body = req.postDataJSON() as Record<string, unknown>;
        const requestKey = String(body.request_key);
        bodyLog.push(body);
        const turnId = `echo-${bodyLog.length}`;
        const assistantId = `${turnId}-assistant`;
        const userMessage = {
          id: `${turnId}-user`,
          turn_id: turnId,
          role: "user",
          content: body.content,
          context: body.ui_context,
          created_at: DATE,
        };
        messages.push(userMessage, {
          id: assistantId,
          turn_id: turnId,
          role: "assistant",
          content: `已读取：${String(body.content)}`,
          created_at: DATE,
        });
        const acceptance: components["schemas"]["AgentAcceptance"] = {
          thread_id: PROJECT_THREAD,
          turn_id: turnId,
          request_key: requestKey,
          user_message_id: userMessage.id,
          status: "queued",
          accepted_revision: 1,
          read_url: `${BASE}/threads/${PROJECT_THREAD}/requests?request_key=${encodeURIComponent(requestKey)}`,
        };
        accepted.set(requestKey, {
          acceptance,
          turn: {
            thread_id: PROJECT_THREAD,
            turn_id: turnId,
            assistant_message_id: assistantId,
            status: "completed",
            transport_status: "succeeded",
            retry_candidate: false,
            model_calls: 1,
            tool_calls: 0,
            version: 2,
          },
        });
        return route.fulfill({ status: 202, json: acceptance });
      }
      if (url.pathname.endsWith("/requests")) {
        const receipt = accepted.get(url.searchParams.get("request_key") ?? "");
        if (!receipt) return route.fulfill({ status: 404, json: { detail: "Request not found" } });
        return route.fulfill({ json: receipt });
      }
      return route.fulfill({ json: { ...thread, messages } });
    },
  );
  await page.route(
    (url) => url.pathname.startsWith(`${BASE}/turns/echo-`),
    (route) =>
      route.fulfill({
        json: { thread_id: PROJECT_THREAD, status: "completed", output_snapshot: {} },
      }),
  );
  return bodyLog;
}

test("a project draft persists into a scene and only the explicitly attached candidate contributes pixels", async ({
  page,
}) => {
  const professional = await installProfessionalMock(page);
  const artifacts = [
    { id: "candidate-river", hash: "a".repeat(64) },
    { id: "candidate-bridge", hash: "b".repeat(64) },
  ];
  professional.candidates = artifacts.map((asset) => ({
    artifact_id: asset.id,
    stage: "image_keyframe",
    artifact_type: "image",
    status: "completed",
    storage_state: "available",
    content_hash: asset.hash,
  }));
  const bodies = await installProjectConversation(page);
  const image =
    '<svg xmlns="http://www.w3.org/2000/svg" width="4" height="4"><rect width="4" height="4" fill="black"/></svg>';
  await page.route(
    (u) => u.pathname.endsWith("/vision-preview"),
    (route) => route.fulfill({ contentType: "image/svg+xml", body: image }),
  );
  await page.goto(`/projects/${PROJECT_ID}`);
  await revealProjectDirector(page);
  const panel = page.getByRole("complementary", { name: "项目导演对话" });
  const composer = panel.getByRole("textbox", { name: "给导演的想法" });
  await composer.fill("河岸候选如何取景？");
  await openAgent(page);
  await expect(composer).toHaveValue("河岸候选如何取景？");
  // Candidates live in the screening room's 候选对比 mode.
  await page
    .getByRole("region", { name: "作品放映台" })
    .getByRole("button", { name: "候选对比", exact: true })
    .click();
  const first = page.getByTestId(`shot-candidate-select-${artifacts[0].id}`);
  await first.click();
  await expect(panel.getByAltText("当前选中的画面")).toHaveAttribute(
    "src",
    new RegExp(artifacts[0].id),
  );
  expect(bodies).toHaveLength(0);
  await panel.getByTestId("director-agent-send").click();
  await expect(panel.getByText("已读取：河岸候选如何取景？")).toBeVisible();
  await expect(composer).toHaveValue("");
  expect(bodies[0]).toMatchObject({
    ui_context: {
      episode_id: "episode-1",
      selected_refs: [
        { kind: "scene", id: SCENE_ID },
        { kind: "shot", id: SHOT_ID },
        { kind: "artifact", id: artifacts[0].id },
      ],
    },
    expected_versions: { [`scene:${SCENE_ID}`]: 1, [`shot:${SHOT_ID}`]: professional.shotVersion },
  });
  expect(bodies[0]).not.toHaveProperty("media_parts");

  await panel.getByRole("button", { name: "附上这张图片" }).click();
  await expect(panel.getByAltText("将随消息发送的画面")).toHaveAttribute(
    "src",
    new RegExp(artifacts[0].hash),
  );
  await page.getByTestId(`shot-candidate-select-${artifacts[1].id}`).click();
  await expect(panel.getByAltText("将随消息发送的画面")).toHaveCount(0);
  expect(bodies).toHaveLength(1);
  await panel.getByRole("button", { name: "附上这张图片" }).click();
  await composer.fill("请看石桥这一张。");
  await panel.getByTestId("director-agent-send").click();
  await expect(panel.getByText("已读取：请看石桥这一张。")).toBeVisible();
  await expect(panel.getByText("已读取：河岸候选如何取景？")).toBeVisible();
  expect(bodies).toHaveLength(2);
  expect(bodies[1]).toMatchObject({
    ui_context: {
      selected_refs: [
        { kind: "scene", id: SCENE_ID },
        { kind: "shot", id: SHOT_ID },
        { kind: "artifact", id: artifacts[1].id },
      ],
    },
    media_parts: [
      {
        kind: "artifact",
        artifact_id: artifacts[1].id,
        expected_content_hash: artifacts[1].hash,
      },
    ],
  });
});

test("switching the persisted edit preserves the project thread and binds each reply to the current episode", async ({
  page,
}) => {
  const professional = await installProfessionalMock(page);
  const cuts = [
    {
      ...professional.editing.session,
      id: EDIT_SESSION_ID,
      episode_id: "episode-1",
      name: "剪辑第一集",
    },
    {
      ...professional.editing.session,
      id: "33333333-3333-4333-8333-333333333334",
      episode_id: "episode-2",
      name: "剪辑第二集",
    },
  ];
  await page.route(
    (url) => url.pathname === PROJECT,
    (route) =>
      route.fulfill({
        json: {
          id: PROJECT_ID,
          workspace_id: WORKSPACE_ID,
          name: "灯会连续片",
          work_type: "serial_comic",
        },
      }),
  );
  await page.route(
    (url) => url.pathname === `${PROJECT}/script`,
    (route) =>
      route.fulfill({
        json: {
          document: null,
          episodes: cuts.map((cut, i) => ({
            id: cut.episode_id,
            episode_number: i + 1,
            title: i === 0 ? "点灯" : "送灯",
            scenes: [],
          })),
        },
      }),
  );
  await page.route(
    (url) => url.pathname.startsWith(`${PROJECT}/edit-sessions`),
    (route) => {
      const path = new URL(route.request().url()).pathname;
      if (path === `${PROJECT}/edit-sessions`) {
        return route.fulfill({ json: cuts.map((cut) => ({ ...cut, clip_count: 1 })) });
      }
      const cut = cuts.find((row) => path === `${PROJECT}/edit-sessions/${row.id}`);
      return cut ? route.fulfill({ json: cut }) : route.fallback();
    },
  );
  const bodies = await installProjectConversation(page);
  await page.goto(`/projects/${PROJECT_ID}?sessionId=${cuts[0].id}`);
  await revealProjectDirector(page);
  const panel = page.getByRole("complementary", { name: "项目导演对话" });
  const composer = panel.getByRole("textbox", { name: "给导演的想法" });
  await expect(panel.getByTestId("director-current-scope")).toHaveText("当前讨论 · 第 1 集 · 点灯");
  await composer.fill("第一集的开场需检查。");
  await panel.getByTestId("director-agent-send").click();
  await expect(panel.getByText("已读取：第一集的开场需检查。")).toBeVisible();
  await expect(composer).toHaveValue("");
  expect(bodies[0]).toMatchObject({ ui_context: { episode_id: "episode-1", selected_refs: [] } });
  await composer.fill("下一集的结尾需检查。");
  // Switching sessions happens in the editing tool; close it to talk to the director.
  await page.locator('[data-project-tool="editing"]').click();
  await page.getByRole("button", { name: "切换已有剪辑" }).click();
  await page.getByRole("button", { name: /剪辑第二集/ }).click();
  await page.keyboard.press("Escape");
  await expect(page.getByTestId("editing-workspace")).toHaveCount(0);
  await expect(panel.getByTestId("director-current-scope")).toHaveText("当前讨论 · 第 2 集 · 送灯");
  await expect(composer).toHaveValue("下一集的结尾需检查。");
  expect(bodies).toHaveLength(1);
  await panel.getByTestId("director-agent-send").click();
  await expect(panel.getByText("已读取：下一集的结尾需检查。")).toBeVisible();
  await expect(panel.getByText("已读取：第一集的开场需检查。")).toBeVisible();
  expect(bodies).toHaveLength(2);
  expect(bodies[1]).toMatchObject({ ui_context: { episode_id: "episode-2", selected_refs: [] } });
  expect(bodies[1]).not.toHaveProperty("media_parts");
});
