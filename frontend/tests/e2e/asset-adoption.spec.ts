import { expect, test, type Request } from "@playwright/test";
import type { components } from "../../src/shared/api/generated";
import { installProfessionalMock, PROJECT_ID } from "./professional-mocks";

const assetId = "4a2b44da-8800-4367-9024-04377b8a3301";
const artifactId = "e5687df1-d090-4d89-8277-4cf90c200e30";
const versionId = "2ef03dd1-029a-4fc0-ac14-67d8a2d39962";
const publicationId = "e0979456-bd77-4746-9432-839a3a4aa191";
const assetPath = `/projects/${PROJECT_ID}?tool=assets`;
const date = "2026-11-25T00:00:00Z";
const privateAsset = {
  id: assetId,
  project_id: PROJECT_ID,
  name: "仅项目可见的城市场景",
  description: "私人说明与设定",
  kind: "scene",
  status: "active",
  version: 3,
  tags: ["项目原标签"],
  created_at: date,
  updated_at: date,
};

function applyRequest(request: Request) {
  return { key: request.headers()["idempotency-key"], body: request.postDataJSON() };
}

test("a generated result is adopted into the existing asset and registered in one workbench action", async ({
  page,
}) => {
  const state = await installProfessionalMock(page);
  state.assets.push({ ...privateAsset });
  const submissions: ReturnType<typeof applyRequest>[] = [];
  const productionSubmissions: unknown[] = [];
  const productionInput: components["schemas"]["AssetImagePlanInput"] = {
    stage: "asset_image",
    request: {
      expected_asset_version: privateAsset.version,
      requirements: { schema_version: 1, summary: "雨后灯光映在街道上" },
      mode_id: "text_to_image",
      operation: "image_generate",
      output_count: 1,
    },
  };
  const productionPlan: components["schemas"]["AssetExecutionPlanRead"] = {
    stage: "asset_image",
    target: { kind: "asset", asset_id: assetId, asset_version: privateAsset.version },
    plan_fingerprint: "b".repeat(64),
    binding_id: "local-test-image-binding",
    model_id: "synthetic-image-model",
    provider_type: "fixture",
    capability: "image.generate",
    prompt: "雨后灯光映在街道上",
    parameters: {},
    output_count: 1,
    references: [],
    max_provider_operations: 1,
    egress: {
      mode: "local_only",
      policy_revision: 1,
      policy_revision_id: null,
      actual_processing_location: "local",
      destination_revision_id: null,
      destination_host: null,
      purpose: "image_generation",
      required_purposes: ["image_generation"],
      payload_summary: { text_count: 1, reference_count: 0, file_count: 0, fragment_count: 0 },
      source_eligibility: {
        allowed: true,
        status: "no_source_inputs",
        eligibility_fingerprint: "c".repeat(64),
      },
      blockers: [],
    },
  };
  await page.route(`**/assets/${assetId}/execution-plan`, (route) => {
    expect(route.request().method()).toBe("POST");
    expect(route.request().postDataJSON()).toEqual(productionInput);
    return route.fulfill({ json: productionPlan });
  });
  await page.route(`**/assets/${assetId}/executions`, (route) => {
    if (route.request().method() === "POST") {
      productionSubmissions.push(route.request().postDataJSON());
      return route.fulfill({
        status: 202,
        json: { node_run_id: "local-synthetic-image-run", status: "queued" },
      });
    }
    expect(route.request().method()).toBe("GET");
    return route.fulfill({
      json: productionSubmissions.length
        ? [
            {
              node_run_id: "local-synthetic-image-run",
              attempt_no: 1,
              status: "succeeded",
              stage: "asset_image",
              media_kind: "image",
              result_artifact_id: artifactId,
            },
          ]
        : [],
    });
  });
  await page.route("**/assets/adoption-eligibility?*", (route) => {
    expect(new URL(route.request().url()).searchParams.get("artifact_id")).toBe(artifactId);
    expect(route.request().method()).toBe("GET");
    return route.fulfill({
      json: {
        status: "available",
        generated_member_count: 1,
        generated_members: [{ media_kind: "image", reference_role: null, available: true }],
        eligibility_fingerprint: "a".repeat(64),
      },
    });
  });
  await page.route("**/assets/from-artifact", (route) => {
    submissions.push(applyRequest(route.request()));
    return route.fulfill({
      status: 201,
      json: {
        asset_id: assetId,
        asset_version_id: "added-version",
        accepted_asset_revision: 4,
        publication_id: publicationId,
      },
    });
  });
  await page.goto(assetPath);
  const asset = page.getByTestId("asset-card").filter({ hasText: privateAsset.name });
  await asset.getByRole("button", { name: "制作图片" }).click();
  await asset.getByRole("textbox", { name: "图片制作要求" }).fill("雨后灯光映在街道上");
  await asset.getByRole("button", { name: "预览图片制作" }).click();
  const confirmProduction = asset.getByRole("button", { name: "确认按此预览生成图片" });
  await expect(confirmProduction).toBeEnabled();
  expect(productionSubmissions).toHaveLength(0);
  await confirmProduction.click();
  await asset.getByRole("button", { name: "加入素材" }).click();
  expect(productionSubmissions).toEqual([
    {
      stage: productionInput.stage,
      request: { ...productionInput.request, plan_fingerprint: productionPlan.plan_fingerprint },
    },
  ]);
  const dialog = page.getByRole("dialog", { name: "将生成结果加入素材" });
  await expect(dialog.getByRole("radio", { name: "保存为当前素材的新版本" })).toBeChecked();
  await expect(dialog.getByTestId("asset-adoption-target")).toContainText(privateAsset.name);
  await expect(dialog.getByLabel("素材名称")).toHaveCount(0);
  await expect(dialog.getByRole("list", { name: "本次登记的生成素材" })).toHaveText("图片 · 可用");
  await expect(dialog).toContainText("同一账号的各个工作区");
  await expect(dialog.getByLabel("库中显示名称")).toHaveValue("");
  await expect(dialog.getByLabel("库中简短说明")).toHaveValue("");
  await expect(dialog.getByLabel("库中标签")).toHaveValue("");
  const confirm = dialog.getByRole("button", { name: "采用并登记到公共资产库" });
  await expect(confirm).toBeDisabled();
  expect(submissions).toHaveLength(0);
  await dialog.getByLabel("库中显示名称").fill("城市场景");
  await dialog.getByLabel("库中简短说明").fill("用于城市故事的合成场景");
  await dialog.getByLabel("库中标签").fill("城市，布景");
  await confirm.click();
  await expect(dialog.getByTestId("add-asset-result")).toContainText("已登记到公共资产库");
  await expect(dialog.getByTestId("add-asset-result")).toContainText("的新正式版本");
  await expect(page.getByTestId("asset-card")).toHaveCount(1);
  expect(submissions).toHaveLength(1);
  expect(submissions[0].key).toMatch(/^asset-from-artifact:/);
  expect(submissions[0].body).toMatchObject({
    artifact_id: artifactId,
    name: privateAsset.name,
    kind: privateAsset.kind,
    target_asset_id: assetId,
    expected_asset_version: 3,
    eligibility_fingerprint: "a".repeat(64),
    public_display: {
      name: "城市场景",
      description: "用于城市故事的合成场景",
      style_labels: ["城市", "布景"],
    },
  });
});

test("a version keeps its confirmed restricted registration and idempotency after a lost response", async ({
  page,
}) => {
  const state = await installProfessionalMock(page);
  const asset = { ...privateAsset };
  state.assets.push(asset);
  const candidate = {
    id: versionId,
    asset_id: assetId,
    version_number: 2,
    name: "私有混合候选",
    status: "candidate",
    is_primary: false,
    created_at: date,
  };
  const submissions: unknown[] = [];
  await page.route(`**/assets/${assetId}/versions`, (route) =>
    route.fulfill({ json: [candidate] }),
  );
  await page.route(`**/assets/${assetId}/card`, (route) =>
    route.fulfill({
      json: { missing_reference_roles: [], metadata: { private_input: "未公开的原件" } },
    }),
  );
  await page.route("**/assets/adoption-eligibility?*", (route) => {
    expect(new URL(route.request().url()).searchParams.get("asset_version_id")).toBe(versionId);
    return route.fulfill({
      json: {
        status: candidate.status === "formal" ? "available" : "restricted",
        generated_member_count: 1,
        generated_members: [
          {
            media_kind: "image",
            reference_role: "layout_reference",
            available: candidate.status === "formal",
          },
        ],
        eligibility_fingerprint: (candidate.status === "formal" ? "f" : "b").repeat(64),
      },
    });
  });
  await page.route(`**/assets/${assetId}/versions/${versionId}/promote`, (route) => {
    submissions.push(route.request().postDataJSON());
    if (submissions.length === 1) {
      candidate.status = "formal";
      asset.version += 1;
      return route.abort();
    }
    return route.fulfill({
      json: {
        asset_id: assetId,
        asset_version_id: versionId,
        accepted_asset_revision: asset.version,
        publication_id: publicationId,
      },
    });
  });
  const openVersions = async () => {
    const row = page.getByTestId("asset-card");
    await row.getByRole("button", { name: "管理素材" }).click();
    await row.getByRole("button", { name: "版本", exact: true }).click();
    return row;
  };

  await page.goto(assetPath);
  await (await openVersions()).getByRole("button", { name: "设为正式版本" }).click();
  const dialog = page.getByRole("dialog", { name: "采用素材版本" });
  await expect(dialog.getByRole("list", { name: "本次登记的生成素材" })).toHaveText(
    "图片 · 空间布局 · 受限",
  );
  await expect(dialog).toContainText("受限素材暂不可取用");
  await expect(dialog).not.toContainText("未公开的原件");
  await expect(dialog.getByLabel("库中显示名称")).toHaveValue("");
  expect(submissions).toHaveLength(0);
  await dialog.getByLabel("库中显示名称").fill("保留登记");
  await dialog.getByLabel("库中简短说明").fill("可显示的说明");
  await dialog.getByLabel("库中标签").fill("概念");
  await dialog.getByRole("button", { name: "采用并登记到公共资产库" }).click();
  await expect(dialog).toContainText("采用结果待核对");
  expect(submissions).toHaveLength(1);
  await page.reload();
  await (await openVersions()).getByRole("button", { name: "核对采用结果" }).click();
  await expect(dialog.getByLabel("库中显示名称")).toHaveValue("保留登记");
  await expect(dialog.getByLabel("库中显示名称")).toBeDisabled();
  await expect(dialog.getByRole("list", { name: "本次登记的生成素材" })).toHaveText(
    "图片 · 空间布局 · 受限",
  );
  expect(submissions).toHaveLength(1);
  await dialog.getByRole("button", { name: "核对本次采用" }).click();
  await expect(
    page.getByRole("status").filter({ hasText: "已采用为正式版本，并登记到公共资产库。" }),
  ).toContainText("本次登记受限");
  expect(submissions).toHaveLength(2);
  expect(submissions[1]).toEqual(submissions[0]);
  expect(submissions[0]).toEqual({
    expected_asset_version: 3,
    request_key: expect.any(String),
    eligibility_fingerprint: "b".repeat(64),
    public_display: { name: "保留登记", description: "可显示的说明", style_labels: ["概念"] },
  });
});

test("a changed member set needs a fresh preview and a new explicit adoption decision", async ({
  page,
}) => {
  const state = await installProfessionalMock(page);
  state.assets.push({ ...privateAsset });
  await page.route(`**/assets/${assetId}/versions`, (route) =>
    route.fulfill({
      json: [
        {
          id: versionId,
          asset_id: assetId,
          version_number: 2,
          name: "混合候选",
          status: "candidate",
          is_primary: false,
          created_at: date,
        },
      ],
    }),
  );
  await page.route(`**/assets/${assetId}/card`, (route) =>
    route.fulfill({ json: { missing_reference_roles: [] } }),
  );
  let changed = false;
  await page.route("**/assets/adoption-eligibility?*", (route) => {
    const members = [{ media_kind: "image", reference_role: "layout_reference", available: true }];
    if (changed) {
      members.push({ media_kind: "image", reference_role: "lighting_reference", available: true });
    }
    return route.fulfill({
      json: {
        status: "available",
        generated_member_count: members.length,
        generated_members: members,
        eligibility_fingerprint: (changed ? "d" : "c").repeat(64),
      },
    });
  });
  const submissions: { request_key: string; eligibility_fingerprint: string }[] = [];
  await page.route(`**/assets/${assetId}/versions/${versionId}/promote`, (route) => {
    submissions.push(route.request().postDataJSON());
    if (submissions.length === 1) {
      changed = true;
      return route.fulfill({
        status: 409,
        json: {
          code: "CONFLICT",
          details: { code: "ASSET_ADOPTION_ELIGIBILITY_CHANGED", request_accepted: false },
        },
      });
    }
    return route.fulfill({
      json: {
        asset_id: assetId,
        asset_version_id: versionId,
        accepted_asset_revision: 4,
        publication_id: publicationId,
      },
    });
  });
  await page.goto(assetPath);
  const row = page.getByTestId("asset-card");
  await row.getByRole("button", { name: "管理素材" }).click();
  await row.getByRole("button", { name: "版本", exact: true }).click();
  await row.getByRole("button", { name: "设为正式版本" }).click();
  const dialog = page.getByRole("dialog", { name: "采用素材版本" });
  const members = dialog.getByRole("list", { name: "本次登记的生成素材" }).getByRole("listitem");
  await expect(members).toHaveCount(1);
  await dialog.getByLabel("库中显示名称").fill("持续保留的登记草稿");
  const confirm = dialog.getByRole("button", { name: "采用并登记到公共资产库" });
  await confirm.click();
  await expect(dialog).toContainText("可登记范围已变化");
  await expect(members).toHaveCount(2);
  await expect(dialog.getByLabel("库中显示名称")).toHaveValue("持续保留的登记草稿");
  expect(submissions).toHaveLength(1);
  expect(submissions[0].eligibility_fingerprint).toBe("c".repeat(64));
  await confirm.click();
  await expect(
    page.getByRole("status").filter({ hasText: "已采用为正式版本，并登记到公共资产库。" }),
  ).toBeVisible();
  expect(submissions).toHaveLength(2);
  expect(submissions[1].eligibility_fingerprint).toBe("d".repeat(64));
  expect(submissions[1].request_key).not.toBe(submissions[0].request_key);
});
