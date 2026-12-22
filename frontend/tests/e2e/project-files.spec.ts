import { expect, test } from "@playwright/test";
import type { components } from "../../src/shared/api/generated";
import { installProfessionalMock, PROJECT_ID, WORKSPACE_ID } from "./professional-mocks";

test("the project file drawer saves allowed originals on both sides of size rejections", async ({
  page,
}) => {
  await installProfessionalMock(page);
  type Schema = components["schemas"];
  const path = `/api/v1/projects/${PROJECT_ID}/files`;
  const files = ["灯会记录.txt", "项目超限拒收.txt", "网关超限拒收.txt", "桥史补记.txt"].map(
    (name, index) => ({
      name,
      mimeType: "text/plain",
      buffer: Buffer.from(`合成测试资料 ${index}`, "utf8"),
    }),
  );
  const attempts: { name: string; key: string }[] = [];
  const accepted: Schema["LibraryItem"][] = [];
  await page.route(
    (url) => url.pathname === path,
    (route) => {
      const request = route.request();
      if (request.method() !== "POST") return route.fallback();
      const query = new URL(request.url()).searchParams;
      const name = query.get("filename")!;
      const key = query.get("request_key")!;
      const index = files.findIndex((file) => file.name === name);
      expect(index).toBeGreaterThanOrEqual(0);
      expect(request.postDataBuffer()).toEqual(files[index].buffer);
      expect(request.headers()["x-workspace-id"]).toBe(WORKSPACE_ID);
      expect(request.headers()["x-csrf-token"]).toBe("csrf-e2e");
      expect(query.get("allow_ai")).toBe("false");
      expect(key).toMatch(/^[0-9a-f]{32}$/u);
      attempts.push({ name, key });
      if (index === 1) {
        return route.fulfill({
          status: 413,
          json: { code: "SOURCE_TOO_LARGE", detail: "Source exceeds upload limit" },
        });
      }
      if (index === 2) {
        return route.fulfill({
          status: 413,
          contentType: "text/html",
          body: "<h1>413 Request Entity Too Large</h1>",
        });
      }
      const source = {
        id: `saved-${index}`,
        project_id: PROJECT_ID,
        filename: name,
        revision_id: `revision-${index}`,
        revision_number: 1,
        current_extraction_id: null,
        content_hash: String(index).repeat(64),
        content_version: 1,
        version: 1,
        attempt: 1,
        byte_size: files[index].buffer.length,
        status: "pending",
        error_code: null,
        source_available: true,
        created_at: "2026-12-19T00:00:00Z",
      } satisfies Schema["ProjectFileRead"];
      accepted.push({
        source_id: source.id,
        revision_id: source.revision_id,
        title: name,
        scope: "project",
        kind: "project_file",
        permission: "internal_only",
        permission_revision: 1,
        status: source.status,
        version: source.version,
        tags: [],
        has_original: true,
        can_edit: true,
      });
      return route.fulfill({ status: 201, json: source });
    },
  );
  await page.route("**/api/v1/library/items?**", (route) =>
    route.fulfill({ json: { items: accepted, total: accepted.length, next_offset: null } }),
  );
  await page.route("**/api/v1/library/items/*/revisions/*/chunks?**", (route) =>
    route.fulfill({ json: { items: [], total: 0, next_offset: null } }),
  );
  await page.goto(`/projects/${PROJECT_ID}?tool=materials`);
  const desk = page.getByRole("region", { name: "项目资料", exact: true });
  await desk.getByRole("combobox", { name: "新上传资料" }).selectOption("internal_only");
  await desk.getByLabel("选择资料文件").setInputFiles(files);

  await expect(desk.getByText("已保存 2 份资料。", { exact: true })).toBeVisible();
  const rejection = desk.getByRole("alert").filter({ hasText: "超过上传大小限制，未保存" });
  await expect(rejection.getByRole("listitem")).toHaveText([files[1].name, files[2].name]);
  const catalogue = desk.getByRole("region", { name: "资料目录" });
  for (const file of [files[0], files[3]]) {
    await expect(catalogue.getByRole("button", { name: new RegExp(file.name) })).toContainText(
      "仅内部存档",
    );
  }
  for (const file of [files[1], files[2]]) {
    await expect(catalogue.getByText(file.name, { exact: true })).toHaveCount(0);
  }
  await expect(desk.getByRole("button", { name: "重试剩余文件" })).toHaveCount(0);
  expect(attempts.map(({ name }) => name)).toEqual(files.map(({ name }) => name));
  expect(new Set(attempts.map(({ key }) => key)).size).toBe(files.length);
});

test("the file reader keeps each selected original and confirms unlinking its fixed version", async ({
  page,
}) => {
  await installProfessionalMock(page);
  const path = `/api/v1/projects/${PROJECT_ID}`;
  const files = ["第一份资料.txt", "第二份资料.txt"].map((filename, index) => ({
    id: `source-${index}`,
    filename,
    revision_id: `revision-${index}`,
    content_version: 2,
    version: index + 3,
    byte_size: 140,
    status: "parsed",
    source_available: true,
  }));
  let unlinked = 0;
  await page.route("**/api/v1/library/items?**", (route) => {
    const visible = files
      .filter((file) => file.source_available)
      .map((file) => ({
        source_id: file.id,
        revision_id: file.revision_id,
        title: file.filename,
        scope: "project",
        kind: "project_file",
        permission: "ai_reference",
        permission_revision: 1,
        status: file.status,
        version: file.version,
        tags: [],
        has_original: true,
        can_edit: true,
      }));
    return route.fulfill({ json: { items: visible, total: visible.length, next_offset: null } });
  });
  await page.route("**/api/v1/library/items/*/revisions/*/chunks?**", (route) =>
    route.fulfill({ json: { items: [], total: 0, next_offset: null } }),
  );
  await page.route(`**${path}/files/source-*`, (route) => {
    const id = new URL(route.request().url()).pathname.split("/").at(-1);
    if (route.request().method() !== "GET") return route.fallback();
    return route.fulfill({ json: files.find((file) => file.id === id) });
  });
  await page.route(`**${path}/file-revisions/*`, (route) =>
    route.fulfill({ json: { extraction: null } }),
  );
  await page.route(`**${path}/files/source-1?*`, (route) => {
    expect(route.request().method()).toBe("DELETE");
    expect(new URL(route.request().url()).searchParams.get("expected_version")).toBe("4");
    unlinked++;
    files[1] = { ...files[1], source_available: false };
    return route.fulfill({ json: files[1] });
  });
  await page.goto(`/projects/${PROJECT_ID}?tool=materials`);

  const rows = page.getByRole("region", { name: "资料目录" });
  await rows.getByRole("button", { name: new RegExp(files[0].filename) }).click();
  await page.getByRole("button", { name: "解析记录", exact: true }).click();
  const reader = page.getByRole("region", { name: "解析结果" });
  await expect(reader.getByRole("heading", { name: files[0].filename })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(reader).toBeHidden();
  await rows.getByRole("button", { name: new RegExp(files[1].filename) }).click();
  await page.getByRole("button", { name: "解析记录", exact: true }).click();
  await expect(reader.getByRole("heading", { name: files[1].filename })).toBeVisible();
  await expect(reader.getByRole("link", { name: "下载此版本原件" })).toHaveAttribute(
    "href",
    new RegExp(`${path}/file-revisions/revision-1/original`),
  );

  await reader.getByRole("button", { name: "解除关联" }).click();
  const dialog = page.getByRole("dialog", { name: "解除资料关联" });
  await expect(dialog).toContainText(files[1].filename);
  await expect(dialog).toContainText("已有解析和引用记录保留");
  await dialog.getByRole("button", { name: "取消" }).click();
  await expect(dialog).toBeHidden();
  expect(unlinked).toBe(0);

  await reader.getByRole("button", { name: "解除关联" }).click();
  await dialog.getByRole("button", { name: "确认解除关联" }).click();
  await expect(reader.getByRole("heading", { name: files[1].filename })).toBeVisible();
  await expect(reader.getByText("此原件已解除关联，可继续核对保留的解析记录。")).toBeVisible();
  await expect(reader.getByRole("link", { name: "下载此版本原件" })).toHaveCount(0);
  expect(unlinked).toBe(1);
});

test("the file reader distinguishes a fully parsed silent recording from a failed extraction", async ({
  page,
}) => {
  await installProfessionalMock(page);
  const path = `/api/v1/projects/${PROJECT_ID}`;
  type Schema = components["schemas"];
  const file = {
    id: "silent-audio",
    project_id: PROJECT_ID,
    filename: "静音访谈.wav",
    revision_id: "revision-silent-audio",
    revision_number: 1,
    current_extraction_id: "extraction-silent-audio",
    content_hash: "a".repeat(64),
    content_version: 1,
    version: 1,
    attempt: 1,
    byte_size: 64_044,
    status: "parsed",
    error_code: null,
    source_available: true,
    created_at: "2026-12-18T00:00:00Z",
  } satisfies Schema["ProjectFileRead"];
  const capabilities = {
    profile_revision: "b".repeat(64),
    formats: [
      {
        format: "audio",
        extensions: [".flac", ".mp3", ".ogg", ".wav"],
        available: true,
        max_bytes: 512 * 1024 * 1024,
        max_duration_ms: 60 * 60 * 1000,
        max_pixels: null,
        supported_processing: ["transcript"],
        limitations: ["machine_transcript_not_verbatim", "windowed_asr"],
      },
    ],
    components: { audio_transcript: true },
    auto_analysis: { enabled: true, requires_confirmation: true, blockers: [] },
  } satisfies Schema["SourceCapabilitiesRead"];
  await page.route(
    (url) => url.pathname === path + "/source-capabilities",
    (route) => {
      expect(route.request().method()).toBe("GET");
      return route.fulfill({ json: capabilities });
    },
  );
  const emptyPage = { items: [], total: 0, next_offset: null };
  await page.route("**/api/v1/library/items?**", (route) =>
    route.fulfill({
      json: {
        items: [
          {
            source_id: file.id,
            revision_id: file.revision_id,
            title: file.filename,
            scope: "project",
            kind: "project_file",
            permission: "ai_reference",
            permission_revision: 1,
            status: file.status,
            version: file.version,
            tags: [],
            has_original: true,
            can_edit: true,
          },
        ],
        total: 1,
        next_offset: null,
      },
    }),
  );
  await page.route("**/api/v1/library/items/*/revisions/*/chunks?**", (route) =>
    route.fulfill({ json: emptyPage }),
  );
  await page.route(`**${path}/files/${file.id}`, (route) => route.fulfill({ json: file }));
  await page.route(`**${path}/file-revisions/${file.revision_id}`, (route) =>
    route.fulfill({
      json: {
        source: file,
        source_available: file.source_available,
        extraction: {
          id: file.current_extraction_id,
          file_revision_id: file.revision_id,
          parser_key: "ffmpeg-whisper-tesseract-v1",
          parser_version: "ffmpeg-whisper-tesseract-v2",
          extraction_schema_version: 2,
          attempt: 1,
          content_hash: file.content_hash,
          completed_at: "2026-12-18T00:00:01Z",
          coverage: {
            schema_version: 1,
            complete: true,
            units_total: 1,
            units_processed: 1,
            omitted_units: 0,
            omitted_reasons: [],
            windows: 1,
            windows_with_speech: 0,
            limitations: ["no_speech_detected", "internal_fixture_limit"],
          },
        },
      } satisfies Schema["SourceRevisionRead"],
    }),
  );
  await page.route(`**${path}/extractions/${file.current_extraction_id}/fragments?*`, (route) =>
    route.fulfill({ json: emptyPage }),
  );

  await page.goto(`/projects/${PROJECT_ID}?tool=materials`);
  await page
    .getByRole("region", { name: "资料目录" })
    .getByRole("button", { name: file.filename, exact: false })
    .click();
  await page.getByRole("button", { name: "解析记录", exact: true }).click();

  const reader = page.getByRole("region", { name: "解析结果" });
  await expect(reader.getByText("已完成本地解析", { exact: true })).toBeVisible();
  await expect(reader.getByText(/覆盖\s*完整/u)).toBeVisible();
  await expect(reader.getByText("未识别到语音，未生成转写文本。", { exact: true })).toBeVisible();
  await expect(reader.getByText(/解析失败|no_speech_detected|internal_fixture_limit/u)).toHaveCount(
    0,
  );
});
