import { expect, test } from "@playwright/test";
import { EDIT_SESSION_ID, installProfessionalMock, PROJECT_ID } from "./professional-mocks";

test("续聊绑定同一持续目标，退出后回到普通项目对话", async ({ page }) => {
  await installProfessionalMock(page);
  const prefix = `/api/v1/projects/${PROJECT_ID}/director`;
  const thread = { id: "same-thread", scope_type: "project", scope_entity_id: PROJECT_ID };
  const receipts: Record<string, unknown>[] = [];
  const normal = {
    id: "active",
    goal: "核对项目资料",
    status: "waiting",
    desired_state: "run",
    current_plan_id: null,
    source_thread_id: thread.id,
  };
  const paused = {
    ...normal,
    id: "paused",
    goal: "暂停中的剪辑",
    status: "paused",
    desired_state: "pause",
  };
  await page.route(
    (url) => url.pathname.startsWith(prefix + "/master-runs"),
    (route) =>
      route.fulfill({
        json: new URL(route.request().url()).pathname.endsWith("/plans")
          ? []
          : new URL(route.request().url()).pathname.endsWith("/active")
            ? normal
            : { items: [normal, paused], next_offset: null },
      }),
  );
  await page.route(
    (url) => url.pathname.startsWith(prefix + "/threads"),
    (route) => {
      const req = route.request();
      const path = new URL(req.url()).pathname;
      if (req.method() === "POST" && path.endsWith("/messages")) {
        expect(path).toBe(prefix + "/threads/" + thread.id + "/messages");
        receipts.push(req.postDataJSON());
        return route.fulfill({ status: 202, json: { thread_id: thread.id, turn_id: "turn" } });
      }
      if (path.endsWith("/requests")) {
        return route.fulfill({ json: { turn: { status: "completed" } } });
      }
      return route.fulfill({ json: { ...thread, messages: [] } });
    },
  );
  await page.goto(`/projects/${PROJECT_ID}`, { waitUntil: "domcontentloaded" });
  const rail = page.getByRole("complementary", { name: "项目导演对话" });
  const draft = rail.getByRole("textbox", { name: "给导演的想法" });
  await rail.getByRole("button", { name: "创意助手工具" }).click();
  await page.getByRole("menuitem", { name: "持续目标", exact: true }).click();
  await rail.getByRole("button", { name: "暂停中的剪辑", exact: true }).click();
  await expect(rail.getByRole("button", { name: "继续讨论这个目标" })).toHaveCount(0);
  await rail.getByRole("button", { name: "核对项目资料", exact: true }).click();
  await draft.fill("先核对资料来源");
  await rail.getByRole("button", { name: "继续讨论这个目标" }).click();
  await expect(draft).toHaveValue("先核对资料来源");
  expect(receipts).toHaveLength(0);
  await rail.getByTestId("director-agent-send").click();
  await expect.poll(() => receipts.length).toBe(1);
  expect(receipts[0]).toMatchObject({
    intent: "continue_goal",
    master_run_id: normal.id,
    content: "先核对资料来源",
  });
  await expect(draft).toHaveValue("");
  await rail.getByRole("button", { name: "退出目标讨论" }).click();
  await draft.fill("另说一句");
  await rail.getByTestId("director-agent-send").click();
  await expect.poll(() => receipts.length).toBe(2);
  expect(receipts[1]).toMatchObject({ intent: "conversation", content: "另说一句" });
  expect(receipts[1]).not.toHaveProperty("master_run_id");
});

test("从目标进入剧本后只将点选的分集采纳绑定到该计划", async ({ page }) => {
  await installProfessionalMock(page);
  const base = `/api/v1/projects/${PROJECT_ID}`;
  const root = base + "/director/master-runs";
  const goal = {
    id: "goal",
    goal: "按剧本确定两集",
    progress: { completed_steps: 0, required_steps: 1 },
    status: "waiting",
    desired_state: "run",
    current_plan_id: "plan",
    control_epoch: 3,
    available_actions: ["pause", "cancel"],
    revision: 5,
  };
  await page.route(
    (u) => u.pathname.startsWith(root),
    (r) => {
      const path = new URL(r.request().url()).pathname;
      if (path.endsWith("/plans"))
        return r.fulfill({
          json: [
            {
              id: "plan",
              revision: 1,
              decision_status: "accepted",
              delivery_check: {
                rule_id: "project_delivery_ready_v1",
                work_type: "serial_comic",
                targets: [],
                planned_episode_count: 2,
                output_slot: {
                  flow_key: "episode_arrangement",
                  step_key: "apply_episodes",
                  field: "episode_ids",
                },
              },
            },
          ],
        });
      return r.fulfill({ json: path === root ? { items: [goal], next_offset: null } : goal });
    },
  );
  let applies = 0;
  await page.route(
    (u) => u.pathname === base + "/story/proposals",
    (r) =>
      r.fulfill({
        json:
          r.request().method() === "GET"
            ? []
            : {
                id: "story",
                project_id: PROJECT_ID,
                status: "pending",
                summary: "两集",
                created_at: new Date().toISOString(),
                operations: [1, 2].map((n) => ({
                  id: "e" + n,
                  command: "story.upsert_episode",
                  action: "create",
                  key: "episode:" + n,
                  payload: { episode_number: n, title: "灯会" + n, action: "create" },
                  impact: "episode:" + n,
                  rationale: "创建分集",
                })),
              },
      }),
  );
  await page.route(
    (u) => u.pathname === base + "/story/proposals/story/apply",
    (r) => {
      expect(r.request().postDataJSON()).toEqual({
        decisions: [{ item_id: "e1", decision: "accepted" }],
        arrangement_plan: { master_run_id: "goal", plan_id: "plan", control_epoch: 3 },
      });
      applies++;
      return r.fulfill({ json: { accepted: ["e1"], rejected: [], failed: [] } });
    },
  );
  await page.goto(`/projects/${PROJECT_ID}`);
  await page.getByRole("button", { name: "创意助手工具" }).click();
  await page.getByRole("menuitem", { name: "持续目标", exact: true }).click();
  await page.getByRole("link", { name: "按此计划采纳分集" }).click();
  await expect(page.getByText(/此次采纳的分集将作为交付核验依据/)).toBeVisible();
  await page.getByLabel("故事方向").fill("两集灯会");
  await page.getByRole("button", { name: "手工编辑或导入" }).click();
  await page.getByLabel("剧本文本").fill("# 第 1 集 — 灯会");
  await page.getByTestId("story-proposal-create").click();
  await expect(page.getByTestId("story-proposal-preview")).toBeVisible();
  expect(applies).toBe(0);
  await page.getByLabel("采用 分集 2", { exact: true }).uncheck();
  await page.getByTestId("story-proposal-apply-selected").click();
  await expect.poll(() => applies).toBe(1);
});

test("从已确认的未来分集计划进入剪辑，显式导出绑定同一计划", async ({ page }) => {
  const state = await installProfessionalMock(page);
  const base = `/api/v1/projects/${PROJECT_ID}`;
  const master = base + "/director/master-runs";
  const goal = {
    id: "goal",
    goal: "交付灯会两集",
    status: "waiting",
    desired_state: "run",
    current_plan_id: "plan",
    control_epoch: 1,
    available_actions: ["pause", "cancel"],
    revision: 2,
  };
  const plan = {
    id: "plan",
    decision_status: "accepted",
    revision: 1,
    delivery_check: {
      rule_id: "project_delivery_ready_v1",
      work_type: "serial_comic",
      targets: [],
      planned_episode_count: 2,
      output_slot: {
        flow_key: "episode_delivery",
        step_key: "collect_exports",
        field: "episode_exports",
      },
    },
  };
  await page.route(
    (url) => url.pathname.startsWith(master),
    (route) => {
      const path = new URL(route.request().url()).pathname;
      return route.fulfill({
        json: path.endsWith("/plans")
          ? [plan]
          : path.endsWith("/goal")
            ? goal
            : { items: [goal], next_offset: null },
      });
    },
  );
  const cut = { ...state.editing.session, episode_id: "episode-2", name: "灯会第二集" };
  await page.route(
    (url) => url.pathname === base + "/edit-sessions",
    (route) => route.fulfill({ json: [{ ...cut, clip_count: 1 }] }),
  );
  await page.route(
    (url) => url.pathname === base + "/edit-sessions/" + EDIT_SESSION_ID,
    (route) => route.fulfill({ json: cut }),
  );
  let rendered = 0;
  await page.route(
    (url) => url.pathname === base + "/final-film/render",
    async (route) => {
      expect(route.request().postDataJSON()).toEqual({
        edit_session_id: EDIT_SESSION_ID,
        expected_timeline_version: cut.version,
        name: "V1 Final Film",
        delivery_plan: { master_run_id: "goal", plan_id: "plan", control_epoch: 1 },
      });
      expect(await route.request().headerValue("Idempotency-Key")).toBe(
        "plan-plan-1-" + "a".repeat(64),
      );
      rendered++;
      return route.fulfill({
        status: 202,
        json: { status: "queued", node_run_id: "slot-run", attempt_no: 1 },
      });
    },
  );
  await page.goto(`/projects/${PROJECT_ID}`);
  await page.getByRole("button", { name: "创意助手工具" }).click();
  await page.getByRole("menuitem", { name: "持续目标", exact: true }).click();
  await expect(page.getByText(/依次交付第 1 至 2 集/)).toBeVisible();
  await page.getByRole("link", { name: "按此计划导出分集" }).click();
  await page.getByRole("button", { name: /灯会第二集/ }).click();
  await expect(page.getByText(/本次分集导出将绑定已确认的计划/)).toBeVisible();
  expect(rendered).toBe(0);
  await page.getByTestId("export-final-film").click();
  await expect.poll(() => rendered).toBe(1);
});

test("用户确认交付范围后查看系统核对结果和缺集原因", async ({ page }) => {
  await installProfessionalMock(page);
  const prefix = `/api/v1/projects/${PROJECT_ID}/director`;
  let created = false,
    confirmed = false;
  const targets = [1, 2].map((n) => ({ episode_id: `e${n}`, episode_number: n }));
  await page.route(
    (url) => url.pathname.startsWith(prefix + "/master-runs"),
    (route) => {
      const path = new URL(route.request().url()).pathname;
      expect(route.request().method()).toBe("GET");
      if (path.endsWith("/plans"))
        return route.fulfill({
          json: [
            {
              id: "p",
              revision: 1,
              proposal_id: "proposal",
              decision_ref: "item",
              decision_status: confirmed ? "accepted" : "pending",
              delivery_check: {
                rule_id: "project_delivery_ready_v1",
                work_type: "serial_comic",
                targets,
              },
            },
          ],
        });
      const goal = {
        id: "run",
        goal: "核对灯会两集交付",
        status: confirmed ? "waiting" : "planning",
        current_plan_id: confirmed ? "p" : null,
        desired_state: "run",
        revision: confirmed ? 3 : 1,
        available_actions: ["pause", "cancel"],
        last_verification: confirmed
          ? {
              source: "system",
              satisfied: false,
              checks: [
                {
                  rule_id: "project_delivery_ready_v1",
                  satisfied: false,
                  evidence_refs: [
                    { episode_number: 2, blockers: ["DELIVERY_CURRENT_EXPORT_MISSING"] },
                  ],
                },
              ],
            }
          : null,
      };
      return route.fulfill({ json: { items: created ? [goal] : [], next_offset: null } });
    },
  );
  await page.route(
    (url) => url.pathname === prefix + "/proposals/proposal/apply",
    (route) => {
      expect(route.request().postDataJSON()).toEqual({
        decisions: [{ item_id: "item", decision: "accepted" }],
      });
      confirmed = true;
      return route.fulfill({ json: { accepted: ["item"], rejected: [], failed: [] } });
    },
  );
  await page.route(
    (url) => url.pathname.startsWith(prefix + "/threads"),
    (route) => {
      const req = route.request();
      const path = new URL(req.url()).pathname;
      if (path.endsWith("/messages") && req.method() === "POST") {
        expect(req.postDataJSON().intent).toBe("create_goal");
        created = true;
        return route.fulfill({
          status: 202,
          json: { thread_id: "thread", turn_id: "turn", status: "queued" },
        });
      }
      if (path.endsWith("/requests"))
        return route.fulfill({ json: { turn: { status: "completed" } } });
      return route.fulfill({
        json: { id: "thread", scope_type: "project", scope_entity_id: PROJECT_ID, messages: [] },
      });
    },
  );
  await page.goto(`/projects/${PROJECT_ID}`);
  const panel = page.getByRole("complementary", { name: "项目导演对话" });
  await panel.getByRole("button", { name: "创意助手工具" }).click();
  await page.getByRole("menuitem", { name: "持续目标", exact: true }).click();
  await expect(panel.getByText("暂无持续目标")).toBeVisible();
  await panel.getByRole("textbox", { name: "给导演的想法" }).fill("核对灯会两集交付");
  await panel.getByRole("button", { name: "按这次要求持续推进" }).click();
  await expect(panel.getByText(/计划 v1.*第 1 集、第 2 集/)).toBeVisible();
  expect(confirmed).toBe(false);
  await panel.getByRole("button", { name: "确认交付范围" }).click();
  await expect(panel.getByRole("button", { name: "核验已确认计划" })).toHaveCount(0);
  await expect(panel.getByText("第 2 集 · 当前剪辑尚无对应成片")).toBeVisible();
  await page.reload();
  await panel.getByRole("button", { name: "创意助手工具" }).click();
  await page.getByRole("menuitem", { name: "持续目标", exact: true }).click();
  await expect(panel.getByText("第 2 集 · 当前剪辑尚无对应成片")).toBeVisible();
});

test("在项目导演中控制同一目标并显式采用变更后的交付计划", async ({ page }) => {
  await installProfessionalMock(page);
  const prefix = `/api/v1/projects/${PROJECT_ID}/director`;
  const writes: string[] = [];
  const originalGoal = "核对原定两集";
  const newGoal = "核对三集成片";
  const currentCheck = {
    rule_id: "project_delivery_ready_v1",
    work_type: "serial_comic",
    targets: [1, 2].map((n) => ({ episode_id: `e${n}`, episode_number: n })),
  };
  const original = {
    id: "p1",
    revision: 1,
    decision_status: "accepted",
    delivery_check: currentCheck,
  };
  const replacement = {
    id: "p2",
    revision: 2,
    proposal_id: "replacement",
    decision_ref: "item",
    decision_status: "pending",
    delivery_check: {
      rule_id: "project_delivery_ready_v1",
      work_type: "serial_comic",
      planned_episode_count: 3,
      output_slot: { field: "episode_exports" },
    },
    plan_data: {
      goal: newGoal,
      supersedes_plan_id: original.id,
      change_reason: "节目增加一集",
      flow_dispositions: {},
      decision_basis: {
        current_plan_id: original.id,
        current_plan_revision: original.revision,
        expected_run_revision: 5,
        expected_control_epoch: 3,
      },
    },
  };
  let status = "waiting";
  let epoch = 2;
  let revision = 4;
  let prepared = false;
  let adopted = false;
  await page.route(
    (url) => url.pathname.startsWith(prefix + "/master-runs"),
    (route) => {
      const req = route.request();
      const path = new URL(req.url()).pathname;
      if (req.method() === "POST") {
        const action = path.split("/").at(-1);
        if (!action) throw new Error("目标操作路径缺失");
        writes.push(action);
        if (action === "plans") {
          expect(req.postDataJSON()).toEqual({
            expected_revision: 5,
            current_plan_id: "p1",
            goal: newGoal,
            change_reason: "节目增加一集",
            scope: "current_delivery",
          });
          prepared = true;
          return route.fulfill({ status: 201, json: replacement });
        }
        expect(req.postDataJSON()).toEqual({ expected_revision: revision, reason: "" });
        const expected = revision++;
        epoch++;
        status = action === "pause" ? "paused" : action === "resume" ? "waiting" : "cancelled";
        return route.fulfill({
          json: {
            master_run_id: "run",
            operation: action,
            expected_revision: expected,
            result_revision: revision,
            control_epoch: epoch,
            status,
          },
        });
      }
      if (path.endsWith("/plans")) {
        return route.fulfill({
          json: [
            prepared
              ? {
                  ...replacement,
                  decision_status: adopted ? "accepted" : "pending",
                }
              : original,
          ],
        });
      }
      if (path.endsWith("/plans/p1")) return route.fulfill({ json: original });
      return route.fulfill({
        json: {
          next_offset: null,
          items: [
            {
              id: "run",
              goal: adopted ? newGoal : originalGoal,
              status,
              revision,
              control_epoch: epoch,
              current_plan_id: adopted ? "p2" : "p1",
              current_plan_revision: adopted ? 2 : 1,
              desired_state:
                status === "paused" ? "pause" : status === "cancelled" ? "cancel" : "run",
              available_actions:
                status === "paused"
                  ? ["resume", "cancel", "replan"]
                  : status === "cancelled"
                    ? []
                    : ["pause", "cancel"],
            },
          ],
        },
      });
    },
  );
  await page.route(prefix + "/proposals/replacement/apply", (route) => {
    expect(route.request().postDataJSON()).toEqual({
      decisions: [{ item_id: "item", decision: "accepted" }],
    });
    writes.push("apply");
    adopted = true;
    revision++;
    epoch++;
    return route.fulfill({ json: { accepted: ["item"], rejected: [], failed: [] } });
  });

  await page.goto(`/projects/${PROJECT_ID}`);
  const director = page.getByRole("complementary", { name: "项目导演对话" });
  await director.getByRole("button", { name: "创意助手工具" }).click();
  await page.getByRole("menuitem", { name: "持续目标", exact: true }).click();
  const goal = director.getByRole("article");
  await expect(goal.getByText(/计划 v1.*第 1 集、第 2 集/)).toBeVisible();
  expect(writes).toEqual([]);
  await goal.getByRole("button", { name: "暂停目标" }).click();
  await expect(goal.getByText("已暂停")).toBeVisible();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(writes).toEqual(["pause"]);

  await goal.getByRole("button", { name: "调整目标或范围" }).click();
  const editor = page.getByRole("dialog", { name: "拟定新计划" });
  await expect(editor.getByRole("textbox", { name: "新目标" })).toHaveValue(originalGoal);
  await editor.getByRole("textbox", { name: "新目标" }).fill(newGoal);
  await editor.getByRole("combobox", { name: "新计划的交付范围" }).click();
  await page.getByText("按当前作品安排更新范围", { exact: true }).last().click();
  await editor.getByRole("textbox", { name: "调整说明" }).fill("节目增加一集");
  expect(writes).toEqual(["pause"]);
  await editor.getByRole("button", { name: "拟定交付计划" }).click();
  await expect(editor).toBeHidden();
  await expect(goal.getByText(originalGoal, { exact: true })).toBeVisible();
  await expect(goal.getByText(/当前计划 v1.*第 1 集、第 2 集/)).toBeVisible();
  await expect(goal.getByText(/计划 v2.*第 1 至 3 集/)).toBeVisible();
  expect(writes).toEqual(["pause", "plans"]);

  await goal.getByRole("button", { name: "确认更换计划" }).click();
  await expect(goal.getByText(newGoal, { exact: true })).toBeVisible();
  await expect(goal.getByText("已暂停")).toBeVisible();
  await expect(goal.getByRole("link", { name: "按此计划导出分集" })).toHaveCount(0);
  await goal.getByRole("button", { name: "恢复目标" }).click();
  await expect(goal.getByRole("link", { name: "按此计划导出分集" })).toHaveAttribute(
    "href",
    /planId=p2/,
  );
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(writes).toEqual(["pause", "plans", "apply", "resume"]);

  await goal.getByRole("button", { name: "取消目标" }).click();
  const cancel = page.getByRole("dialog", { name: "取消目标" });
  await expect(cancel.getByText(/已完成的成果和回执会保留/)).toBeVisible();
  await cancel.getByRole("button", { name: "返回" }).click();
  await expect(cancel).toBeHidden();
  expect(writes).toEqual(["pause", "plans", "apply", "resume"]);
  await goal.getByRole("button", { name: "取消目标" }).click();
  await cancel.getByRole("button", { name: "确认取消目标" }).click();
  await expect(goal.getByText("已取消")).toBeVisible();
  expect(writes).toEqual(["pause", "plans", "apply", "resume", "cancel"]);
});
