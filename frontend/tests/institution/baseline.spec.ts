import { randomUUID } from "node:crypto";

import { expect, test, type APIRequestContext } from "@playwright/test";

import type { components } from "../../src/shared/api/generated";

type Schema = components["schemas"];

const sourceText = "合成资料：示例古城的灯会每年举行。本段不含真实机构资料。";

async function createInstitutionProject(request: APIRequestContext) {
  const suffix = randomUUID();
  const registration = await request.post("/api/v1/auth/register", {
    data: {
      email: `institution-${suffix}@example.com`,
      password: "Synthetic-quality-password-2026",
      display_name: "机构测试用户",
    },
  });
  expect(registration.status()).toBe(201);
  const csrf = await request.get("/api/v1/auth/csrf");
  expect(csrf.ok()).toBeTruthy();
  const { csrf_token: token } = await csrf.json();
  const workspaceResponse = await request.post("/api/v1/workspaces", {
    headers: { "X-CSRF-Token": token },
    data: { name: `机构测试空间 ${suffix}` },
  });
  expect(workspaceResponse.status()).toBe(201);
  const workspace = await workspaceResponse.json();
  const headers = { "X-CSRF-Token": token, "X-Workspace-Id": workspace.id };
  const name = `机构基线 ${suffix}`;
  const projectResponse = await request.post("/api/v1/projects", {
    headers,
    data: { workspace_id: workspace.id, name, aspect_ratio: "16:9", work_type: "animation_promo" },
  });
  expect(projectResponse.status()).toBe(201);
  const project = await projectResponse.json();
  const files = `/api/v1/projects/${project.id}/files`;
  return { suffix, name, workspace, project, headers, files };
}

async function expectNoExternalDispatch(request: APIRequestContext) {
  const upstream = await request.get("http://institution-upstream-quality:9000/events");
  expect(upstream.ok()).toBeTruthy();
  expect(await upstream.json()).toEqual([]);
}

test("空项目配置导演模型后保留一句创意，显式重发一次并完成普通讨论", async ({ page }) => {
  test.setTimeout(90_000);
  const request = page.request;
  // The isolated API has no Proxy management key. Reuse the gateway bootstrap's
  // ready synthetic film model in a new, unconfigured project.
  const login = await request.post("/api/v1/auth/login", {
    data: { email: "n13-institution@example.com", password: "Synthetic-N13-journey-2026" },
  });
  expect(login.status()).toBe(200);
  const workspaces = await request.get("/api/v1/workspaces");
  expect(workspaces.ok()).toBe(true);
  const spaces: Schema["WorkspaceRead"][] = await workspaces.json();
  expect(spaces).toHaveLength(1);
  const [workspace] = spaces;
  const scope = { "X-Workspace-Id": workspace.id };
  async function writeHeaders() {
    const csrf = await request.get("/api/v1/auth/csrf");
    expect(csrf.ok()).toBe(true);
    return { ...scope, "X-CSRF-Token": (await csrf.json()).csrf_token as string };
  }
  const projectResponse = await request.post("/api/v1/projects", {
    headers: await writeHeaders(),
    data: {
      workspace_id: workspace.id,
      name: `机构首用 ${randomUUID()}`,
      aspect_ratio: "16:9",
      work_type: "animation_promo",
    },
  });
  expect(projectResponse.status()).toBe(201);
  const project: Schema["ProjectRead"] = await projectResponse.json();
  const root = `/api/v1/projects/${project.id}`;
  const projectPage = `/projects/${project.id}`;
  const upstream = "http://institution-upstream-quality:9000";
  const fixtureModel = "institution-film-fixture";
  async function read<T>(path: string): Promise<T> {
    const response = await request.get(path, {
      headers: path.startsWith("/api/v1/") ? scope : undefined,
    });
    expect(response.ok(), `${path} returned ${response.status()}`).toBe(true);
    return response.json() as Promise<T>;
  }
  const connectionsPath = `/api/v1/workspaces/${workspace.id}/provider-connections`;
  const listed = await request.get(connectionsPath, { headers: scope });
  expect(listed.ok()).toBe(true);
  const connections: Schema["ConnectionRead"][] = await listed.json();
  function fixtureTextConnection(remoteModelId: string) {
    const matching = connections.filter(
      (item) => item.gateway_ref?.remote_model_id === remoteModelId,
    );
    expect(matching).toHaveLength(1);
    const [connection] = matching;
    if (!connection.gateway_ref) throw new Error("Institution synthetic text model has no gateway");
    expect(connection).toMatchObject({
      workspace_id: workspace.id,
      provider_type: "litellm",
      protocol_profile: "openai_chat_v1",
      base_url: "http://institution-litellm-quality:4000",
      enabled: true,
      verification_status: "gateway_registered",
      gateway_ref: { state: "ready" },
    });
    return { ...connection, gateway_ref: connection.gateway_ref };
  }
  const connection = fixtureTextConnection(fixtureModel);
  const narrationDirector = fixtureTextConnection("institution-narration-director");
  const modelId = `litellm/${connection.id}/${connection.gateway_ref.alias}`;
  async function setSyntheticConnectionEnabled(target: Schema["ConnectionRead"], enabled: boolean) {
    const response = await request.patch(`${connectionsPath}/${target.id}`, {
      headers: await writeHeaders(),
      data: { enabled },
    });
    expect(response.status(), await response.text()).toBe(200);
    expect(await response.json()).toMatchObject({
      enabled,
      connection_revision_id: target.connection_revision_id,
    });
  }
  // This authorizes only the new project in the internal, fixture-only quality network.
  const cloudAccessPath = `${root}/library/cloud-access`;
  const policy = await read<Schema["ProjectCloudAccess"]>(cloudAccessPath);
  expect(policy.allow_external_cloud).toBe(false);
  const allowed = await request.put(cloudAccessPath, {
    headers: await writeHeaders(),
    data: { allow_external_cloud: true, expected_permission_revision: policy.permission_revision },
  });
  expect(allowed.status(), await allowed.text()).toBe(200);
  await page.addInitScript(
    (id) => sessionStorage.setItem("dramaforge.selected-workspace-id", id),
    workspace.id,
  );
  const messages: string[] = [];
  const isMessagePost = (method: string, url: string) => {
    const path = new URL(url).pathname;
    return (
      method === "POST" &&
      path.startsWith(`${root}/director/threads/`) &&
      path.endsWith("/messages")
    );
  };
  page.on("request", (event) => {
    if (isMessagePost(event.method(), event.url())) messages.push(event.postDataJSON().content);
  });
  const nextMessageResponse = () =>
    page.waitForResponse((response) => isMessagePost(response.request().method(), response.url()));
  const idea = "为本地家庭做一部元宵灯会宣传片。";
  const reply = "可以从一家人沿河看灯的场景开始，先讨论适合家庭观众的叙事重点。";
  const panel = page.getByRole("complementary", { name: "项目导演对话" });
  const draft = panel.getByRole("textbox", { name: "给导演的想法" });
  const send = panel.getByRole("button", { name: "发送给导演", exact: true });
  const upstreamBefore = await read<unknown[]>(`${upstream}/film-events`);
  const narrationEvents = () => read<unknown>(`${upstream}/n13-narration/events`);
  const narrationBefore = await narrationEvents();
  let threadPath: string;
  // A sole ready workspace text model resolves without a project binding. Only
  // withdraw these two synthetic text fixtures during the refusal, not speech.
  try {
    await setSyntheticConnectionEnabled(connection, false);
    await setSyntheticConnectionEnabled(narrationDirector, false);
    expect(await read<Schema["ModelRead"][]>("/api/v1/models?capability=text.generate")).toEqual(
      [],
    );
    await page.goto(projectPage);
    await draft.fill(idea);
    const sending = nextMessageResponse();
    await send.click();
    const refusal = await sending;
    expect(refusal.status()).toBe(422);
    expect(await refusal.json()).toMatchObject({
      details: { code: "MODEL_PROFILE_NO_AVAILABLE_MODEL", request_accepted: false },
    });
    threadPath = new URL(refusal.url()).pathname.replace(/\/messages$/, "");
    const receipt = await request.get(`${threadPath}/requests`, {
      headers: scope,
      params: { request_key: refusal.request().postDataJSON().request_key },
    });
    expect(receipt.status()).toBe(404);
    expect(await receipt.json()).toMatchObject({ details: { code: "AGENT_REQUEST_NOT_FOUND" } });
    expect((await read<Schema["DirectorAgentThreadRead"]>(threadPath)).total).toBe(0);
    expect(await read(`${upstream}/film-events`)).toEqual(upstreamBefore);
    expect(await narrationEvents()).toEqual(narrationBefore);
    await expect(
      panel.getByRole("alert").filter({ hasText: "没有可用的导演文本模型" }),
    ).toBeVisible();
    await expect(draft).toHaveValue(idea);
  } finally {
    try {
      await setSyntheticConnectionEnabled(narrationDirector, narrationDirector.enabled);
    } finally {
      await setSyntheticConnectionEnabled(connection, connection.enabled);
    }
  }

  await panel.getByRole("link", { name: "配置项目模型" }).click();
  const settings = page.getByTestId("global-settings-drawer");
  await settings
    .getByTestId("model-profile-settings")
    .getByRole("button", { name: "语言模型", exact: true })
    .click();
  const save = settings.getByRole("button", { name: "保存语言模型" });
  await expect(save).toBeVisible();
  await settings.getByRole("combobox", { name: "剧本", exact: true }).click();
  await page
    .getByRole("option", { name: `${fixtureModel} · ${connection.display_name}`, exact: true })
    .click();
  await save.click();
  await expect(settings.getByText("语言模型已保存。", { exact: true })).toBeVisible();
  const profile = await read<Schema["ProjectProfileRead"]>(`${root}/model-profile`);
  expect(profile.bindings).toMatchObject({
    "planning.script": { model_id: modelId, enabled: true },
  });
  await settings.getByRole("button", { name: "关闭", exact: true }).click();
  await expect(settings).toBeHidden();
  await page.reload();
  await expect(draft).toHaveValue(idea);
  await expect(send).toBeEnabled();
  expect((await read<Schema["DirectorAgentThreadRead"]>(threadPath)).total).toBe(0);
  expect(await read(`${upstream}/film-events`)).toEqual(upstreamBefore);
  await expectNoExternalDispatch(request);
  expect(messages).toEqual([idea]);

  const submitting = nextMessageResponse();
  await send.click();
  const submitted = await submitting;
  expect(submitted.status(), await submitted.text()).toBe(202);
  const accepted: Schema["AgentAcceptance"] = await submitted.json();
  expect(new URL(submitted.url()).pathname).toBe(`${threadPath}/messages`);
  expect(submitted.request().postDataJSON()).toMatchObject({
    content: idea,
    intent: "conversation",
    request_key: accepted.request_key,
  });
  expect(accepted).toMatchObject({ status: "queued", master_run_id: null });
  await expect
    .poll(async () => (await read<Schema["AgentRequestState"]>(accepted.read_url)).turn, {
      timeout: 35_000,
    })
    .toMatchObject({
      turn_id: accepted.turn_id,
      thread_id: accepted.thread_id,
      status: "completed",
      master_run_id: null,
      model_calls: 1,
      tool_calls: 0,
      proposal_ids: [],
    });
  await expect(panel.getByText(reply, { exact: true })).toBeVisible();
  await expect(draft).toHaveValue("");
  const thread = await read<Schema["DirectorAgentThreadRead"]>(threadPath);
  expect(thread.total).toBe(2);
  expect(thread.messages.map(({ role, content, turn_id }) => ({ role, content, turn_id }))).toEqual(
    [
      { role: "user", content: idea, turn_id: accepted.turn_id },
      { role: "assistant", content: reply, turn_id: accepted.turn_id },
    ],
  );
  expect(thread.messages[0].id).toBe(accepted.user_message_id);
  expect(await read(`${root}/script`)).toMatchObject({ document: null, episodes: [] });
  expect(await read(`${root}/production-history/runs`)).toMatchObject({ items: [] });
  expect(await read(`${upstream}/film-events`)).toEqual([
    ...upstreamBefore,
    {
      kind: "text",
      phase: "first-use-discussion",
      model: fixtureModel,
      path: "/n13-film/v1/chat/completions",
      episode_count: null,
    },
  ]);
  expect(await narrationEvents()).toEqual(narrationBefore);
  await expectNoExternalDispatch(request);
  expect(messages).toEqual([idea, idea]);
});

test("灯会日期表解析失败后只重试该文件，修复新版并保留原件和独立资料", async ({ page }) => {
  const request = page.request;
  const { project, workspace, headers, files } = await createInstitutionProject(request);
  const root = `/api/v1/projects/${project.id}`;
  const materials = `/projects/${project.id}?tool=materials`;
  const broken = '活动,日期\n灯会,"正月十四';
  const corrected = "活动,日期\n灯会,正月十五";
  async function upload(filename: string, data: string, replace?: { id: string; version: number }) {
    const csrf = await request.get("/api/v1/auth/csrf");
    expect(csrf.ok()).toBe(true);
    const response = await request.post(files, {
      params: {
        filename,
        request_key: randomUUID(),
        ...(replace && { file_id: replace.id, expected_version: replace.version }),
      },
      headers: {
        ...headers,
        "X-CSRF-Token": (await csrf.json()).csrf_token,
        "Content-Type": filename.endsWith(".csv") ? "text/csv" : "text/plain",
      },
      data: Buffer.from(data),
    });
    expect(response.status()).toBe(201);
    return response.json();
  }
  async function current(id: string) {
    const response = await request.get(`${files}/${id}`, { headers });
    expect(response.ok()).toBe(true);
    return response.json();
  }
  const table = await upload("festival.csv", broken);
  const note = await upload("notice.txt", "灯会以公告日期为准。");
  await page.addInitScript(
    (id) => sessionStorage.setItem("dramaforge.selected-workspace-id", id),
    workspace.id,
  );
  async function openTable() {
    await page.goto(materials);
    await page.getByRole("button", { name: /festival\.csv/ }).click();
    await page.getByRole("button", { name: "解析记录", exact: true }).click();
  }
  await openTable();
  await expect(page.getByText(/解析失败：这份表格无法读取。.*原件仍保留/u)).toBeVisible({
    timeout: 45_000,
  });
  await expect
    .poll(async () => (await current(note.id)).status, { timeout: 45_000 })
    .toBe("parsed");
  const independent = await current(note.id);
  expect(independent.current_extraction_id).toEqual(expect.any(String));
  const revision = `${root}/file-revisions/${table.revision_id}`;
  const retried = page.waitForResponse(
    (response) =>
      response.request().method() === "POST" &&
      new URL(response.url()).pathname === `${revision}/retry`,
  );
  await page.getByRole("button", { name: "重试解析", exact: true }).click();
  const accepted = await retried;
  expect(accepted.status()).toBe(202);
  expect(await accepted.json()).toMatchObject({
    file_revision_id: table.revision_id,
    accepted_attempt: 2,
  });
  await expect
    .poll(() => current(table.id), { timeout: 45_000 })
    .toMatchObject({
      revision_id: table.revision_id,
      attempt: 2,
      status: "failed",
      error_code: "source_table_invalid",
      current_extraction_id: null,
    });
  const repaired = await upload("festival.csv", corrected, table);
  expect(repaired).toMatchObject({ id: table.id, content_version: 2 });
  expect(repaired.revision_id).not.toBe(table.revision_id);
  await openTable();
  const date = page.getByTestId("source-fragment").filter({ hasText: "正月十五" });
  await expect(date).toContainText("第 2 行 · 第 2 列", { timeout: 45_000 });
  expect(await current(table.id)).toMatchObject({
    revision_id: repaired.revision_id,
    status: "parsed",
    attempt: 1,
    current_extraction_id: expect.any(String),
  });
  const original = await request.get(`${revision}/original`, { headers });
  expect(original.status()).toBe(200);
  expect(await original.text()).toBe(broken);
  const failedVersion = await request.get(revision, { headers });
  expect(failedVersion.ok()).toBe(true);
  expect(await failedVersion.json()).toMatchObject({
    source: {
      revision_number: 1,
      status: "failed",
      attempt: 2,
      error_code: "source_table_invalid",
    },
    extraction: null,
  });
  expect(await current(note.id)).toEqual(independent);
  await expectNoExternalDispatch(request);
});

test("real source upload, local analysis preview and owner isolation", async ({
  page,
  playwright,
  baseURL,
}) => {
  const request = page.request;
  const { suffix, name, workspace, project, headers, files } =
    await createInstitutionProject(request);
  await page.goto("/");
  await page.getByRole("button", { name: "设置", exact: true }).click();
  const settings = page.getByTestId("global-settings-drawer");
  await settings.getByRole("button", { name: "工作空间", exact: true }).click();
  await settings.getByRole("button", { name: workspace.name, exact: true }).click();
  await settings.getByRole("button", { name: "关闭", exact: true }).click();
  await expect(page.getByText(name, { exact: true })).toBeVisible();
  await page.goto(`/projects/${project.id}?tool=materials`);
  const accepted = page.waitForResponse(
    (response) =>
      new URL(response.url()).pathname === files && response.request().method() === "POST",
  );
  await page.locator('input[type="file"]').setInputFiles({
    name: "synthetic.txt",
    mimeType: "text/plain",
    buffer: Buffer.from(sourceText),
  });
  const upload = await accepted;
  expect(upload.status()).toBe(201);
  const file = await upload.json();
  await page.getByRole("button", { name: /synthetic\.txt/ }).click();
  await page.getByRole("button", { name: "解析记录", exact: true }).click();
  await expect(page.getByTestId("source-fragment").first()).toContainText(sourceText, {
    timeout: 45000,
  });
  const revisionRead = await request.get(
    `/api/v1/projects/${project.id}/file-revisions/${file.revision_id}`,
    { headers },
  );
  expect(revisionRead.ok()).toBeTruthy();
  const extracted = await revisionRead.json();
  expect(extracted.source.revision_id).toBe(file.revision_id);
  expect(extracted.extraction.extraction_schema_version).toBe(2);
  expect(extracted.extraction.coverage.complete).toBe(true);
  const fragmentsResponse = await request.get(
    `/api/v1/projects/${project.id}/extractions/${extracted.extraction.id}/fragments`,
    { headers },
  );
  expect(fragmentsResponse.ok()).toBeTruthy();
  const fragments = await fragmentsResponse.json();
  expect(fragments.items.map((item: { text_content: string }) => item.text_content)).toEqual([
    sourceText,
  ]);
  expect(fragments.items[0].locator.paragraph_start).toBe(0);
  await page.getByRole("button", { name: "预览该资料的研究分析" }).click();
  await expect(page.getByText(/synthetic.txt · 原件第 1 版/)).toBeVisible();
  const previewResponse = page.waitForResponse(
    (response) =>
      response.request().method() === "POST" &&
      new URL(response.url()).pathname.endsWith("/analysis-preview"),
  );
  await page.getByRole("button", { name: "分析预览" }).click();
  const response = await previewResponse;
  expect(response.ok()).toBeTruthy();
  const sent = response.request();
  expect(new URL(sent.url()).pathname).toContain(`/file-revisions/${file.revision_id}/`);
  expect(sent.postDataJSON().source_extraction_id).toBe(extracted.extraction.id);
  await expect(page.getByRole("button", { name: "确认分析" })).toHaveCount(0);
  const other = await playwright.request.newContext({ baseURL });
  try {
    const registered = await other.post("/api/v1/auth/register", {
      data: {
        email: `other-${suffix}@example.com`,
        password: "Other-synthetic-password-2026",
        display_name: "另一个用户",
      },
    });
    expect(registered.status()).toBe(201);
    const denied = await other.get(files, { headers: { "X-Workspace-Id": workspace.id } });
    expect(denied.status()).toBe(404);
    const otherWorkspacesResponse = await other.get("/api/v1/workspaces");
    expect(otherWorkspacesResponse.ok()).toBeTruthy();
    const [otherWorkspace] = await otherWorkspacesResponse.json();
    expect(otherWorkspace.id).toBeTruthy();
    for (const path of [
      files,
      `/api/v1/projects/${project.id}/file-revisions/${file.revision_id}`,
      `/api/v1/projects/${project.id}/file-revisions/${file.revision_id}/original`,
    ]) {
      const inaccessible = await other.get(path, {
        headers: { "X-Workspace-Id": otherWorkspace.id },
      });
      expect(inaccessible.status()).toBe(404);
      expect(await inaccessible.text()).not.toContain(sourceText);
    }
  } finally {
    await other.dispose();
  }
  await expectNoExternalDispatch(request);
});

test("real research revision, exact citation and explicit knowledge publication", async ({
  page,
}) => {
  const request = page.request;
  const { workspace, project, headers, files } = await createInstitutionProject(request);
  const uploaded = await request.post(files, {
    params: { filename: "synthetic.txt", request_key: randomUUID() },
    headers: { ...headers, "Content-Type": "text/plain" },
    data: Buffer.from(sourceText),
  });
  expect(uploaded.status()).toBe(201);
  const file = await uploaded.json();
  await page.addInitScript(
    (id) => sessionStorage.setItem("dramaforge.selected-workspace-id", id),
    workspace.id,
  );
  await page.goto(`/projects/${project.id}?tool=materials`);
  await page.getByRole("button", { name: /synthetic\.txt/ }).click();
  await page.getByRole("button", { name: "解析记录", exact: true }).click();
  await page.getByRole("button", { name: "引用此段进行研究" }).first().click();
  await expect(page.getByLabel("待引用原文")).toHaveText(sourceText);
  const note = "灯会是当地每年举行的活动。";
  await page.getByRole("textbox", { name: "内容", exact: true }).fill(note);
  await page.getByRole("button", { name: "保存研究条目" }).click();
  await expect(page.getByRole("heading", { name: note })).toBeVisible();
  await expect(page.getByLabel("引用来源")).toContainText(sourceText);
  const primaryCitation = page.getByLabel("引用来源");
  await expect(primaryCitation).toContainText("synthetic.txt · 文件版本 1 · 第 1 行");
  const original = await primaryCitation
    .getByRole("link", { name: "下载引用版本的原件" })
    .getAttribute("href");
  expect(new URL(original!, page.url()).pathname).toBe(
    `/api/v1/projects/${project.id}/file-revisions/${file.revision_id}/original`,
  );
  const downloaded = await page.request.get(original!);
  expect(downloaded.status()).toBe(200);
  expect((await downloaded.body()).toString("utf8")).toBe(sourceText);
  const revised = "合成资料记载，古城每年都举办灯会。";
  async function reopenResearchVersion(content: string) {
    await page.reload();
    await page.getByRole("button", { name: "研究与校订", exact: true }).click();
    const results = page.getByRole("list", { name: "研究结果列表" });
    await results.getByRole("button", { name: new RegExp(content) }).click();
    await expect(results.getByRole("button", { name: new RegExp(content) })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    const detail = page.getByRole("region", { name: "研究详情" });
    await expect(detail.getByRole("heading", { name: content })).toBeVisible();
    await expect(detail.getByLabel("引用来源")).toContainText(sourceText);
  }
  await page.getByLabel("修正内容").fill(revised);
  await page.getByRole("button", { name: "保存修正为新版本" }).click();
  await expect(page.getByRole("heading", { name: revised })).toBeVisible();
  await reopenResearchVersion(revised);
  await expect(page.getByRole("button", { name: "分析预览" })).toBeEnabled();
  await page.getByRole("button", { name: "查看版本 1", exact: true }).click();
  await expect(page.getByLabel("历史版本对照")).toContainText(note);
  await expect(page.getByLabel("历史版本对照")).toContainText(revised);
  await expect(page.getByLabel("历史版本对照").getByLabel("引用来源")).toHaveCount(2);
  await page.getByRole("button", { name: "恢复此版本为新版本" }).click();
  await expect(page.getByRole("heading", { name: note })).toBeVisible();
  await reopenResearchVersion(note);
  await expect(page.getByText("版本 3", { exact: false }).first()).toBeVisible();

  const publications: unknown[] = [];
  page.on("request", (r) => {
    if (new URL(r.url()).pathname === "/api/v1/knowledge/entries" && r.method() === "POST")
      publications.push(r.postDataJSON());
  });
  await page.getByRole("button", { name: "预览发布为知识" }).click();
  const preview = page.getByRole("dialog", { name: "知识发布预览" });
  await expect(preview).toContainText("所有工作区");
  await expect(preview).toContainText(note);
  await expect(preview).not.toContainText(sourceText);
  await preview.getByRole("button", { name: "取消" }).click();
  expect(publications).toHaveLength(0);
  const usePath = `/api/v1/projects/${project.id}/file-revisions/${file.revision_id}/source-use`;
  const observed = await request.get(usePath, { headers });
  expect(observed.ok()).toBeTruthy();
  const grant = await request.put(usePath, {
    headers: {
      ...headers,
      "X-CSRF-Token": (await (await request.get("/api/v1/auth/csrf")).json()).csrf_token,
    },
    data: {
      expected_version: (await observed.json()).version,
      request_key: randomUUID(),
      state: "declared",
      allowed_uses: ["research"],
      statement: "合成资料用于研究",
    },
  });
  expect(grant.status(), await grant.text()).toBe(200);
  await page.getByRole("button", { name: "预览发布为知识" }).click();
  await preview.getByRole("checkbox", { name: "导出交付" }).check();
  const posted = () =>
    page.waitForResponse(
      (r) =>
        new URL(r.url()).pathname === "/api/v1/knowledge/entries" &&
        r.request().method() === "POST",
    );
  const rejected = posted();
  await preview.getByRole("button", { name: "确认发布" }).click();
  expect((await rejected).status()).toBe(422);
  await expect(preview).toContainText("研究来源未允许本次用途");
  await preview.getByRole("checkbox", { name: "导出交付" }).uncheck();
  const acceptedKnowledge = posted();
  await preview.getByRole("button", { name: "确认发布" }).click();
  const published = await acceptedKnowledge;
  expect(published.status()).toBe(201);
  await expect(preview).toBeHidden();
  expect(publications).toHaveLength(2);
  const knowledge = await published.json();
  await page.goto("/knowledge");
  await page
    .getByRole("region", { name: "资料目录" })
    .getByRole("button", {
      name: new RegExp(note),
    })
    .click();
  await expect(page.getByRole("heading", { name: note, exact: true })).toBeVisible();
  const versions = await request.get(`/api/v1/knowledge/entries/${knowledge.entry_id}/revisions`, {
    headers,
  });
  expect(versions.ok()).toBeTruthy();
  const [view] = (await versions.json()).items;
  expect(view.body.text).toEqual(note);
  expect(view.allowed_uses).toEqual(["research"]);
  expect(view.shared_content_state).toEqual("complete");
  expect(JSON.stringify(view)).not.toContain(file.revision_id);
  await expectNoExternalDispatch(request);
});
