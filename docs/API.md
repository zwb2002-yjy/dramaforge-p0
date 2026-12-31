# API — HTTP 表面权威

Status: current
Source: backend/app/api/v1 and generated OpenAPI
Updated: 2026-11-27
Migration authority: [DATA_MODEL.md](DATA_MODEL.md)
（入口见 [CURRENT.md](CURRENT.md)）

## Contract rules

N13 expands the existing project Director surfaces. `AgentRequest.intent` supports durable `supplement` linked to a predecessor and explicit `revise_goal` bound to the current goal revision. `continue_goal` with `purpose=discussion` permits scoped discussion while paused without resuming execution. Acceptance and result reads retain predecessor, goal, retry origin, proposal-item identifiers and bounded context/usage evidence.

`POST /projects/{project_id}/director/agent/turns/{turn_id}/retry` requires `expected_revision` and a new `request_key`; the original submitted intent is read server-side and already-effectful calls are not replayed. A turn that stopped on a pre-submission context change (`stale`) has sent nothing to the provider, so it is retryable under the same rule. A turn whose transport is `unknown_submission` or still `submission_started` is indeterminate: retrying it requires `confirm_unknown_submission=true`, which accepts a separate request built from the recorded intent; the original turn keeps its recorded transport status and is not resubmitted; without the flag it is refused with 409 `DIRECTOR_AGENT_RETRY_CONFIRMATION_REQUIRED`. `GET /projects/{project_id}/director/turns/{turn_id}/skill-product` reads an owned successful method result by `call_id`.

`PlanRead.complete_film` projects the typed per-episode production scope, frozen sources and generation facts, changes, outputs and instance-scoped step receipts. Each episode's `story_updates` shows the verified current text and proposed replacement for adopted objects. Confirming its existing proposal item authorizes the listed operations. A paused replacement may include the explicit `continue_after_apply` choice. `POST /projects/{project_id}/director/master-runs/{run_id}/retry-step` requires current revision, instance and step identity. `RunRead.retryable_steps` identifies eligible targets, and `production_stop` reports original operations after cancellation. Exact schema and optional fields are defined by the current generated OpenAPI.

Complete-film clips accept `audio_source` through a licensed project asset-version or
public-library reference, an approved `generated_media` speech slot, or an exact
`delivered_media` reference from the selected original export. Fixed source facts declare
their `visual` or `audio` role and selected artifact hash. Editing verifies the selected
audio during Save and Export, including clips whose visual is still a generation slot.

A speech slot uses the existing draft-shot generation shape with `execution.stage=voice`,
`mode_id=speech`, the adopted shot's full dialogue, explicit Binding, voice ID, rate and
speaking character AssetVersion. The preview freezes `VoiceExecutionSpec` and the egress
decision, and counts one new provider operation. Apply authorizes its persisted BusinessFlow
attempt. The voice worker rechecks the approved plan, shot, speaker and destination before
sending. Its audio Artifact is selected into the typed timeline through the original receipt.
Subsequent goals can retain this take under the original export identity and current rights.

`PlanRead.film_revision` is the typed local-edit comparison: exact base identity, actual before/after summaries with truncation flags, preserved episodes, affected generation keys and operation-count changes. It does not authorize execution or replace the complete new plan preview. The existing exact-plan GET remains the read-only source for the original plan.

Source proofs remain internal. Plan, production, Director, editing/export and OpenCut reads use explicit safe projections and expose `source_evidence_redacted` when source evidence was omitted. Stored payloads, original plan/input hashes, user-authored text, supported vendor options and public material identities are preserved. Typed film preview facts do not expose the internal context grants.

`ShotDesignUpdate.suggestion` binds an accepted suggestion by `turn_id` and `output_hash`. When a selected suggestion is pending for that shot, the normal design Save requires the exact association and records provenance only after a real prompt write. The existing Director decision route also accepts `discard_draft` to abandon a still-pending selection; it does not erase the original decision or saved provenance. Draft recovery and UI navigation retain the same shot-specific reference.

The shipped gateway bounds login/register requests by TCP peer address. Excess
requests return 429 Problem Details (`AUTH_RATE_LIMITED`) with `Retry-After: 12`
and `Cache-Control: no-store`; no user identity or password is included. The API
listener is private to Compose and does not trust forwarded client headers.

- FastAPI OpenAPI is the only HTTP contract source.
- Frontend types are generated into frontend/src/shared/api/generated.ts.
- Frontend modules consume those schemas as `components["schemas"][...]`; they
  never re-declare a generated schema by hand. `npm run --prefix frontend
  api:authority` (CI `frontend-fast` and the container gate) rejects both
  same-name schema copies and differently named hand-written DTOs exported by
  API client modules. Its narrow allowlist contains only composed frontend state.
- User-facing access is the frontend gateway at port 8080; the API process is
  an internal Compose service on port 8000.
- No compatibility endpoint is kept for retired product concepts.
- `backend/app/api/v1/router.py` owns router registration and exposes `/status`.

Frontend business HTTP clients belong to each `features/*/api.ts` (or the
domain's named API module). `lib/api.ts` owns transport, CSRF, errors, health
and Artifact/SSE URL construction. Query hooks consume those domain clients;
request and response shapes derive from generated OpenAPI schemas.

### 机构版公开入口与退役边界

方法和路径以本候选生成的 OpenAPI 为准。以下旧名称仅供识别退役入口。

| 退出当前产品的表面 | 机构版仍可完成的业务 |
|---|---|
| 项目三档的 `PATCH …/creative-profile`、建项档位与旧主动建议写口 | 一个项目导演接受明确请求；计划、提案、单次制作授权及历史回执各有独立身份 |
| 旧短剧模板建项轴及其请求／返回字段 | 项目保存作品类型、目标、受众、时长或集数；风格与生产模板按实际使用场景冻结 |
| 旧项目 `PUT …/provider-bindings/{purpose}`、workspace 媒体继承和字符串选模 writer | 平台管理精确连接及 Binding，项目读写当前模型配置，单次选择锁定实际目的地与参数；旧身份仅供核对 |
| `…/workflow-overview`、`…/shots/{s}/workflow-state` 和旧投影类型 | `…/production-workflow/overview` 和 `…/shots/{s}/production-workflow` 是生产事实只读投影；流程编排由 BusinessFlow 承担 |
| `…/experiments` 系列、独立导演板 `…/director-board` | 当前镜头内比较候选、审片与 Formal；已发生的分支和运行从受项目权限保护的生产历史查看，原导演板状态保留在备份范围内 |
| 普通审片写入 `demo_confirmed`、手工启动交付核验 | 人工通过／拒绝及显式采用；系统基于已确认的范围核对成片、字幕和回执，早期演练／验收记录可解释 |

分集或镜头范围的就绪统计、编译后的批量执行预览承担不同职责。只有经当前执行预览确认的指纹、项目范围和操作上限可受理批量生产。保存剪辑、准备素材、确认导出及下载已经完成的成片同样是不同操作；只读访问不隐式提交制作任务。

### Retained surfaces without a current browser producer

Runtime route registration and generated OpenAPI are compared by method/path;
frontend calls are matched after resolving conditional/template paths. A missing
browser call does not establish absence of external traffic. The following
contracts remain owned by their domain; Workers call services rather than these
HTTP endpoints. None of these classifications authorizes deleting stored facts.

| Surface | Consumer/lifecycle decision |
|---|---|
| `POST/GET …/shots/{shot_id}/change-proposals`, `POST …/change-proposals/{proposal_id}/confirm` | Retained typed proposal/version-checked confirmation and history contracts; no current browser producer. Confirmation remains explicit. |
| `GET …/shots/{shot_id}/canvas-revisions`, `GET …/story/proposals/{proposal_id}` | Exact historical lookup; current UI uses current Canvas or proposal collection. Unused client wrapper removed. |
| `POST/PATCH …/assets[/{asset_id}]`, `POST …/asset-tags` | Asset/tag management contracts; UI currently uses extraction/promotion, candidates and tag assignment. Unused tag-create client removed. |
| `POST …/scenes/{scene_id}/{reorder,split,merge}-preview` |只读预览返回 `preview_fingerprint`；排序另返回每个受影响场景的新旧序号。拆分参数含分界镜头及新场景信息，合并参数含本集被吸收场景 ID。|
| `POST …/scenes/{scene_id}/copy` | 在本集创建独立草稿。保留场景与镜头原文、提示词、可编辑的构图和调度信息；副本使用新的 Scene/Shot 身份。原正式产物、参考绑定、执行记录、冻结模型合同及模型参数只归原场景。|
| `POST …/scenes/{scene_id}/{reorder,split,merge}` | 原预览参数及必填 `preview_fingerprint`。服务在同一项目、分集和内容行锁内核对指纹后应用，过期返回 409 `SCENE_PREVIEW_STALE`。排序可移动到已有序号，保留中间场景的相对顺序。场景墙拖放只打开排序差异预览，确认后提交。拆分和合并保留为管理 API。|
| `GET /projects/{project_id}/episodes/{episode_id}/scene-merge-history` | 经所属项目授权的分页历史，limit 默认 20，上限 100，可传 offset。按时间倒序返回合并时保留／吸收场景的原文、设计、版本、镜头原归属与顺序，及原场次排列。合并回执含 `merge_history_id`。|
| `GET /workspaces/{workspace_id}`, `GET …/provider-connections/{connection_id}`, `DELETE …/model-profiles/{profile_id}` | Exact management operations; UI uses scoped collections and profile save. Unused profile-delete client removed. |
| `GET /projects/{project_id}/provider-bindings` | Read-only historical project binding records. Current project media selections are written through `PUT …/model-profile`. |
| `POST …/model-bindings/{model_binding_id}/quality-evidence` | Exact Binding/NodeRun/Artifact quality evidence management; no current browser writer and no paid probe. Unused client removed. |
| `POST …/director/runtime/turns`, `POST …/turns/{turn_id}/resume` | Headless Director protocol; UI uses scoped Shot suggestion/delegation into the same Runtime. |
| `GET/HEAD /provider-references/{token}` | External Provider reference delivery via expiring opaque grants; not a browser command. |
| `GET …/snapshot`, `POST …/compile-preview`, `GET …/generations/{run_id}/snapshot` | Read-only production/compile/frozen-execution diagnostics; browser uses bounded summaries and execution-plan preview. |
| `GET /capabilities`, `GET /models/{model_id:path}`, `GET …/shots/{shot_id}/production-workflow` | Read-only inspection; browser uses scoped Binding/capability and workflow-overview projections. Unused workflow client removed. |
| `POST /worker/tick`, `GET /status`, `GET /metrics` | Development-token tick and operational reads; gateway/internal-listener policy applies, not browser production dispatch. |

The table uses `/api/v1` and project/workspace prefixes where omitted. Common
401/403/404/409/422 Problem Details are produced by authorization/domain handlers,
even where OpenAPI's per-operation response list declares only validation 422.
Declared responses alone are not the observed error/permission contract; negative
HTTP and PostgreSQL isolation tests cover the authorization paths.

## Route ownership

LLM management uses the owned workspace connection surface; writes require CSRF:

| Method | Workspace-relative path | Contract |
|---|---|---|
| POST | `/provider-connections/gateway` | `GatewayModelWrite` binds a durable request ID and upstream model ID/URL/Key. `parallel_calls` defaults to false and requires a tools contract. Returns a non-secret connection reference |
| PUT | `/provider-connections/{id}/gateway` | New immutable target version; old references remain readable |
| PUT | `/provider-connections/{id}/gateway/credential` | `GatewayKeyWrite`; same model/alias, new upstream Key revision |
| POST | `/provider-connections/{id}/gateway/reconcile` | Read back exact Proxy deployment ID; never repeats submission |
| GET | `/provider-connections/{id}/gateway/configuration` | Read current URL/model from Proxy authority; never returns Key |

The prefix is `/api/v1/workspaces/{workspace_id}`. Pending/unknown writes return
202 and explicit `gateway_ref.state`; ready means configuration identity matched,
not upstream authentication or live generation acceptance. Global Proxy URL/data
credential changes require an explicit data-plane migration. Validation Problem
Details retain error locations/types/messages, excluding submitted inputs and
exception contexts so invalid passwords and Keys are not echoed.

素材引用仍使用 `ShotReferenceBinding` 的 CRUD 与 `references/resolve`。
解析结果明确返回 `binding_id`、`stage`、Artifact ID、真实 MIME 和内容指纹；前端不从名字或
展示标签猜测绑定身份。`@标签` 在同一 Shot 内唯一，非法/重复标签分别返回
`REFERENCE_LABEL_INVALID` / `REFERENCE_LABEL_CONFLICT`，更新继续要求 `expected_version`。
`execution-plan` 根据保存的绑定顺序和 AssetVersionReference 顺序编译编号，将原始提示词
保存在 `semantic_intent.source_prompt`，标签到 Artifact/版本/编号映射保存在
`semantic_intent.prompt_reference_map`。未解析标签拒绝预检；顺序、标签及绑定版本变化影响计划指纹。
已接受 NodeRun 的 Worker 继续消费冻结提示词及完整 Artifact 列表，不再解析可变资产名称或当前版本。
预检按所选能力及输入合同校验项目比例；固定/枚举输出比例冲突返回
`MODEL_OUTPUT_ASPECT_RATIO_UNSUPPORTED`，不会创建 NodeRun 或调用 Provider。提交继续重验同一合同，
不通过改写比例或替换模型修复冲突。

当前 `POST …/shots/{shot_id}/execution-plan` 返回冻结的语义计划、`plan_fingerprint`，
以及可选的 `compiler_contract_preview`（`readiness`、`redacted_wire`、
`wire_fingerprint`）。后者由实际 Provider Compiler 只读计算：
将参考素材的传输地址/二进制内容规范化为带顺序、Artifact ID 和内容指纹的槽位，
其余有效 wire 字段参与 SHA-256 确认指纹。无法验证的组合明确阻断，
不读取用户凭证、不创建 NodeRun/ProviderOperation，也不调用付费 Provider。

`POST …/shots/{shot_id}/executions` 接受前端明确确认的
`compiler_wire_fingerprint`，在重建语义计划后再次使用同一 Compiler 校验。
缺少或不匹配的确认以 `COMPILER_WIRE_CONFIRMATION_REQUIRED` 拒绝，不入队。
确认指纹冻结在 NodeRun 中；Worker 核验真实素材的不可变哈希、
编译真实请求后再校验脱敏结构指纹，不一致以
`COMPILER_WIRE_FINGERPRINT_MISMATCH` 阻断付费提交。
临时 URL/媒体字节属于晚绑定传输值，预检成功不代表真实账号、可达性或供应商传输实测通过；
同一命令的回执/重试复用 Idempotency-Key，用户明确再次创建另用新命令身份。

使用正式首帧的新镜头视频预检与确认会拒绝该精确产物的最新人工身份驳回
（`REVIEW_APPROVAL_REQUIRED`，`reason=REVIEW_DECISION_REJECTED`）。排队后、首次提交标记前，Worker
按冻结首帧和同一项目锁复核；已提交任务继续查询原任务，未知提交不重放。驳回不回写旧正式指针，
也不改变既有确认回执；旧正式素材无审片结论时保持兼容。

`DELETE /api/v1/projects/{project_id}?expected_version=N` requires Owner workspace access
and CSRF. Stale versions and active NodeRun/Director work return 409. Success returns 204,
hides the project from lists and denies subsequent workbench access. Historical execution,
provider evidence and media are retained; no old interface or recovery route is introduced.

Sessions are signed, stateless cookies with a 14-day maximum age; `POST /api/v1/auth/logout`
clears the session and CSRF cookies, and rotating `SESSION_SECRET` invalidates outstanding
tokens. There is no server-side session store or per-token revocation list.

Project deletion is a soft delete that retains execution/provider/media facts. Workspace
deletion therefore requires the workspace to have no project rows at all, including
soft-deleted ones; there is no project-undelete endpoint. The retained rows, not a hidden
project count, are the reason a used workspace stays undeletable.

| Surface | Module | Current responsibility |
|---|---|---|
| Auth and workspaces | auth.py | session, CSRF, owner bootstrap, workspace CRUD |
| Projects and Shot workbench | projects.py | project shell, creative direction, voice options and confirmed project deletion; workspace state, Shot design and workbench read, execution-plan preview, explicit execution dispatch and receipt, formal keyframe/video selection, per-shot `trace`, staged repair (`repair-plan`, `repairs`, `repairs/{id}`, `repairs/{id}/step-plan`, `repairs/{id}/steps`, `repairs/{id}/close`) |
| Story, scenes, shots and assets | storyboard.py | proposal-first Story authoring: generate, preview and partial apply through the shared command registry; script import; Shot canvas and change proposals; scene workspace with reorder, copy, split and merge; Asset / AssetVersion / asset cards and tags with asset execution plans; explicit ShotReferenceBinding CRUD and `@Asset` resolution |
| Director Assistant | director.py | conversation threads, messages and requests; proposal read and Apply; personal creative skill; proposal-only Shot suggestion (`/director/shots/{shot_id}/suggestion`); turn interjection, stop, retry, live read, read-only tools and skill product; bounded runtime turns and shot executions with decision and resume signals; read-only runtime capabilities |
| Review, editing and delivery | review_editing.py | evidence annotations and annotation decisions, plus the human review decision (`review-summary`, `review-decisions`, `review-evidence`) that admits an exact Artifact; EditSession timeline, episode, preview plan, user-directed suggestion, export and rendered content; episode deliveries; OpenCut manifest; Final Film bound to a timeline version (prepare, render, runs) |
| Production, MasterRun and capabilities | production.py | Artifact bytes, frames and vision previews and project snapshot; production summary, readiness, history, node-run status and cancel; read-only per-Shot plan preview, explicit bounded Owner batch dispatch through the canonical command path, and server-fact-driven production todos; MasterRun plans and control (`pause`, `resume`, `cancel`, `retry-step`) with BusinessFlow reads; read-only production workflow overview and the creative-capability catalog, provenance and freeze. Queue dispatch belongs to Workers, not a second user command |
| Models and providers | models.py | read-only model catalog/capabilities/manifest, workspace model profiles (binding validation is an invariant of the save path, not a separate endpoint), effective bindings, execution-model preflight, read-only candidates, compile preview and run snapshot, connection/gateway/credential revisions, capability probe, provider destinations and reference delivery; media generation has no second write surface |
| Knowledge, files and public assets | knowledge.py | knowledge entries and revisions, project knowledge references, project files, revisions and extractions with source use, research results and analyses, public assets and project links, egress policy, and library items, search, originals and permissions |
| Events | events.py | SSE subscription with Last-Event-ID resume |
| Maintenance | maintenance.py | Owner-only recovery: list persisted failures; replay one Director wakeup, Outbox dead letter, or `POST /maintenance/media-node-runs/{node_run_id}/replay` with the expected failure identity. Media replay reuses the frozen operation/result and never creates a new paid generation. Also serves the token-protected development-only `/worker/tick` used when no separate Arq worker is running; unavailable outside development |

Scene workspace 与 Shot workbench 的每镜头 `trace` 共用查询：按 NodeRun 的
`created_at DESC, attempt_no DESC, id DESC` 返回，默认每镜头最近 20 条（项目扫描上限
2000 条）。前端自动打开返回范围内第一条失败执行；“最新”指执行创建顺序，不能按
`finished_at` 重排，否则旧任务晚结束会覆盖新任务。用户手动选择执行后保留该选择。

## Read-only Model Capability / Prompt Compiler

- Provider connection create accepts `auth_mode=bearer|none` (default bearer).
  Bearer requires an API key; none accepts no key and is available only for explicitly
  supported media profiles. Read responses expose the mode and credential presence, never
  the key. Plugins expose `auth_modes` and `manual_model_ids` for the existing form.
  A manual remote ID plus a published generic contract saves an unverified binding;
  a successful exact-ID directory observation is required before new Create.
- GET /provider-plugins retains exact catalog revisions and adds optional typed `knowledge`
  with field evidence, referenced sources, implementation/product/account distinctions and
  `new_create_blocker`. Knowledge never substitutes the selected Binding revision.
- Connection model-bindings GET adds nullable `generation_evidence` with the exact
  `connection_revision_id` and `verified` result. This proves a successful matching
  unified ProviderOperation/NodeRun and a retained available Artifact record, not
  browser playback or quality approval. Directory and probe flags cannot substitute it.
  The route authorizes the selected workspace. The evidence query selects non-deleted projects
  and available result Artifacts in that workspace and matches the exact connection revision.
  It does not switch project context, create execution, or open a privileged reader.
- GET /models reports `available=false` and `availability_reason` for blocked bindings while
  preserving their connection/configuration facts; directory visibility does not qualify a contract.
- GET /projects/{project_id}/model-capabilities: exactly one explicit model_id, current media
  stage, or text slot; returns manifest facts, bounded public controls, source/lifecycle annotations.
  Known blocked current bindings remain inspectable with their original Hash and blocker.
    Explicit model queries use the project's workspace registry. Current-stage reads add the
    sanitized execution resolution, connection label and `generation_options`: parameter schema,
    inherited value/source, editability and fixed/sensitive/deprecated/compiler-unavailable reason.
    This read-only projection does not establish generation qualification. Saved Shot options may
    bind `source_contract_hash`; a different resolved manifest blocks preflight with
    `MODEL_OPTIONS_CONTRACT_CHANGED` until explicit review and Save.
- POST /projects/{project_id}/shots/{shot_id}/compile-preview: ExecutionPlanBody with a current
  shot version, saved creative inputs only; refuses model-supplied approximation acceptance.
  Reuses the execution-plan compiler service and the Worker's single frozen Plan-to-Intent
  conversion, including Profile/Shot options and the resolved input contract. Plan/Wire hashes
  and effective options match execution-plan; diagnostics omit the prompt-bearing redacted Wire.
  Uses placeholder references, never a Provider or production writer.
- GET /projects/{project_id}/shots/{shot_id}/generations/{run_id}/snapshot: safe requested /
  planned / compiled / observed evidence from the exact authorized run, no raw payload or secrets.

Ownership: api/v1/models.py → production/model_inspection.py → existing resolvers,
Workbench reads and provider compilers. Account status remains not_checked; compiler acceptance
is not executable readiness. No new schema migration or second generation write path.

## Single authoritative write entry

Each product concept has exactly one write entry point. These writers were
retired as duplicate surfaces; the underlying domain logic stays where an
internal caller still needs it:

| Retired surface | Kept as the sole authority |
|---|---|
| `PUT/GET …/provider-credentials` | the current ProviderConnection credential revision path, plus explicitly configured deployment-level LiteLLM text sources; no retired credential writer |
| legacy `shot_ids` experiment creation DTO | `ExperimentCreateBody` -> shared ExperimentBranch draft service (also used by Director); no old creation response union |
| `POST …/dispatch`, `POST …/node-runs/{id}/enqueue` | Workbench executions / staged Repair for user intent; dispatcher, Worker and qualified maintenance recovery for delivery/recovery |
| `POST …/shots/{shot_id}/workflow-template`, `POST …/shots/{shot_id}/participation-plan` | the workflow/participation domain used by Director and Workbench |
| `POST /model-profiles/validate` | `validate_bindings`, enforced on the profile save path |
| `POST`/`GET`/`cancel /projects/{id}/generations` | the Workbench execution path (`execution-plan` -> `executions` -> NodeRun) is the only media generation writer; `generations.py` keeps only the read-only catalog |

## Deliberately absent

The following route families are not present in the current OpenAPI:

- Quick project mode and Quick design preview;
- Creation Brief/Plan confirmation or Plan-to-media materialization;
- controlled Director workflow, budget, approval, trial, production-batch,
  repair-authorization, and old export commands;
- synchronous characters/lead registration;
- direct Shot start/rerun/approve/reject/lock/manual-media commands.

The replacements are explicit POST /projects, Story proposals, script import,
AssetVersion and ShotReferenceBinding, Workbench execution-plan/executions,
Review/Repair, Artifact delivery, and EditSession export.

## Admission gates on the write surface

The write paths below refuse to continue until a stored fact says they may. Each is
validated server-side; a disabled button is never the only guard.

| Write path | Requirement | Refusal |
|---|---|---|
| `POST …/formal-keyframe`, `POST …/formal-video` | a stored human `approved` decision for that exact Artifact (`human_review_decisions`) | 422 `REVIEW_APPROVAL_REQUIRED` with `reason` (`REVIEW_AWAITING_HUMAN`, `REVIEW_DECISION_MISSING`, `REVIEW_DECISION_REJECTED`, `REVIEW_DECISION_STALE`) |
| `POST …/final-film/render` | the same decision for every clip Artifact on the frozen Timeline | 422 `DELIVERY_REVIEW_REQUIRED` with the offending `artifact_id` and `reason` |
| `POST …/repairs/{id}/steps` | mandatory displayed `expected_plan_fingerprint`, `expected_step_ordinal` and `idempotency_key`; previous exact candidate must pass human review and explicit Formal adoption | 409 stale plan/step or reused command; 422 `REPAIR_STEP_REQUIRES_REVIEW` |
| `POST …/repairs/{id}/close` | `completed` requires final reviewed/Formal candidate; `abandoned` ends only this repair, not remote work; neither closes an active or unknown-submission run | 409 `REPAIR_NOT_COMPLETE` / `REPAIR_RUN_ACTIVE` / `REPAIR_SUBMISSION_UNKNOWN` |

机构审片的新判断仅接受 `approved`、`rejected`。历史 `demo_confirmed` 可读，表示演练，始终不满足 Formal 或真实媒体放行。工程验收不在普通审片页面提供新的演练写入。

从指定素材审片进入修复时，`POST …/repair-plan` 接收 Artifact ID、审片阶段及预期镜头版本（有已知哈希时一并核对）。
预览只取绑定到该 Artifact 的开放批注，并可复用该产物最新、可按原证据核对的人工驳回，
不另写批注。返回服务端冻结的 `target` 和 v2 `plan_hash`；哈希包含驳回决定的身份与原证据摘要。
`POST …/repairs` 确认时原样提交 `target`，服务端在原确认锁内复查镜头版本、产物哈希和计划。
无法核对批注或驳回不会回退为整镜头修复；由驳回触发的计划在第一次新生成前还要核对原驳回。
未指定目标的镜头级 v1 预览和历史回执保留。精确审片对象只限定问题证据，不替换生成素材，
也不代替本步执行、外发、预算或采用确认。普通审片驳回后可保留已通过的正式版本、查看其他候选或
主动预览修复；重新判断须写新理由，修复生成的新产物仍要独立审片和显式采用。

`GET …/batch-production/preview` is side-effect free. It classifies every Shot in scope as
`ready`, `skipped` (`ALREADY_FORMAL`, `STAGE_ALREADY_ACTIVE`, `CANDIDATE_AWAITING_REVIEW`,
`CANDIDATE_AWAITING_FORMAL`, `FORMAL_KEYFRAME_REQUIRED`) or
`blocked` (preflight / resolver code) and returns `ready_count`, `skipped_count` and
`blocked_count`. `POST …/batch-production` requires the exact preview fingerprint,
`max_provider_calls` (1–500, at least the ready count) and `owner_authorized=true`; it dispatches
only `ready` Shots (409 `BATCH_PREVIEW_STALE`, 422 `BATCH_CALL_LIMIT_EXCEEDED`). Each accepted
NodeRun stores that concrete authorization (batch key, preview fingerprint, actor, time, call index
and count). There is no money field: provider pricing is settled by the provider account.

Review steps are human actions: the review page records the decision, and the
Formal selection stays a separate user action. A machine `needs_human` result is
evidence, never an approval.

## Cross-layer consistency contracts

- Asset status is `draft | active | recycled`; AssetVersion status is
  `candidate | formal | historical | rejected`. Ordinary Asset creation makes
  v1 Formal and stores it in `current_version_id`; `archived` is rejected.
- Scene summaries include `pending_review_count`, `generating_count`,
  `failed_count` and `unknown_count`, counting Shots with each independent fact.
  Workspace `overview` exposes the corresponding typed flags by Shot ID.
  `risk_count` counts Shots with a failed/blocked latest media attempt or an
  unknown Provider outcome. This read projection replaces the old raw
  Shot.status risk heuristic; it does not write lifecycle state or imply Formal.
  Superseded attempts and decisions follow the same ordering and fingerprint
  rules as the workbench. `SceneSummaryService` lives in `app/workbench/scene_summary.py`.
- Asset create/update accepts top-level `tags`. `asset_tags` and
  `asset_tag_links` are the only tag query source; `metadata.tags` has no
  runtime meaning.
- `PATCH …/edit-sessions/{session_id}/timeline` requires
  `expected_session_version`, locks the row, and returns 409 without mutation
  when the loaded version is stale.
- `POST …/edit-sessions/{session_id}/preview-plan` accepts the same editable
  timeline and `expected_session_version`. It only reads project-owned Formal
  references and returns the export's millisecond trim/duration/subtitle map,
  selected existing voice identity, clip volume and unsupported effects.
  It does not Save, prepare a tail, queue a NodeRun or create a Provider operation.
  Stale baselines and invalid media use the existing validation errors.
  Optional `voice_fit_clip_id` checks only that selected clip using the resolved, existing
  project media, current creation permission and stored duration evidence. A simple cut
  can suggest extending the picture to fit the voice only when there is enough original
  footage or a selected still. Unknown or revoked sources, cropped starts, retiming,
  fades, and insufficient picture never trigger a change. The user can accept the
  difference only into the draft; the original Save gate still applies. This check
  does not judge spoken content, emotion, or audiovisual synchrony.
  `audio_volume` defaults to 1 when absent; Save, preview and render validate
  its finite 0–1 range and a boolean `muted`. Source video audio is replaced by
  selected/default voice or silence unless the editor explicitly sets `retain_source_audio: true`
  on a schema 2 clip pointing to a fixed, already adopted private video member. This choice
  is mutually exclusive with silence or a separate clip audio source. Preview uses the
  qualified video directly, not a separate audio asset. Local exports verify the same
  frozen version, hash and source use and retain its one embedded audio stream on the
  same trim, speed and transition clock as the picture. Missing or multiple streams
  require an explicit different choice; preview does not infer source track count.
  Older clips and render snapshots without the flag preserve their original behavior.
- Authenticated Artifact content supports single HTTP byte ranges (206 and
  `Content-Range`) for native seek; invalid ranges return 416. Project ownership
  is checked before delivery. MinIO uses native offset/length reads and a
  metadata-only stat to compare the stored total with Artifact.byte_size.
  A mismatch (including zero metadata for nonempty bytes) returns 422 with
  `ARTIFACT_SIZE_MISMATCH`; a short range read fails the same way. Only the
  requested segment is buffered; full responses still buffer the entire object.
- `GET …/creative-capabilities/catalog` projects Genre, Style, Shot Language,
  Quality Policy, Skills, and staged strategies from the backend registries;
  the same registries validate Freeze requests.

## Idempotent submissions

Retries must not create a second operation:

| Endpoint | Key |
|---|---|
| `POST …/executions` | `Idempotency-Key`; the client derives it from the frozen plan fingerprint and reads `GET …/executions/receipt` before resubmitting |
| `POST …/assets/from-artifact` | `Idempotency-Key`; same key and input returns the original card, same key with different input is 409 `ASSET_CREATION_REQUEST_REUSED` |
| `POST …/review-decisions` | required `Idempotency-Key`; same key and input returns the original decision |
| `POST …/repairs`, `POST …/repairs/{id}/steps` | request key and per-step command key; a retry resumes the same step |
| `POST …/final-film/render` | `Idempotency-Key` plus a request fingerprint; reuse with a different body is rejected |

## API 验证范围

完整质量门包含 OpenAPI 客户端同步、前端格式、迁移一致性以及后端单元和集成测试。
单个 API 切片按 [DEVELOPMENT](DEVELOPMENT.md) 的实际影响选择检查，公开 schema 变化
补生成客户端检查，数据库行为变化补对应 PG 回归；不因修改 API 文件默认执行全部测试。

The authoritative dependency installation and command execution are defined by
docker-compose.quality.yml (backend/Dockerfile.quality and
frontend/Dockerfile.quality). Application dependencies and tests run in containers;
source initialization and native orchestration checks follow DEVELOPMENT's host-tool boundary.

## 创作体验改进：目标 API 扩展

**状态：待实现/待验收。** 本节是开发约束，不是当前 OpenAPI；语义字段清单不预先
宣称具体 DTO 或 endpoint 已存在。需求与回归见 [主链工程约束](ARCHITECTURE_MAPPING.md#creation-improvement-contract)、
MODEL_PROVIDER 的 MP-01–MP-12 和 FRONTEND_WORKBENCH 的 UI-01–UI-13。
优先演进 Route ownership 中的现有领域入口，禁止另建通用生成/任务/模型代理 API。

### 连接、发现与默认模型

| 现有入口族 | 目标请求/响应语义 | 副作用与拒绝边界 |
|---|---|---|
| Provider plugins/catalog | 协议、发现策略、能力/参数/UI schema、官方或协议来源、版本与 hash | 只读；不返回 Key 或可执行代码；目录不等于实测可用 |
| Connection create/update/credential | 具名连接、明确协议与 base URL；响应返回规范化来源、connection/credential revision 及非秘密状态 | 保存与换 Key 是显式写入；同协议多连接共存；不自动 probe/create；Key 只写不读 |
| Probes | 分开表达认证、目录读取及已支持模式的受控验证；返回范围、revision、时间、结果/错误 | 用户明确触发；读取目录不调用生成；付费合同未实现前保持现有拒绝 |
| Model bindings | 精确远端 ID、连接修订、已知合同/模式；目录选择或手动登记的来源 | 手动登记不提升认证/实测状态；未知能力不产生可执行绑定 |
| Model profiles/effective/preflight | 默认与项目/镜头覆盖、继承来源、解析出的完整身份及字段级阻塞原因 | 保存与执行使用同一 resolver；不能按模型名静默选择连接或更换模型 |

URL+Key 可以在同一向导提交，但 UI 必须明确各写入结果。若实现沿用“创建连接→保存凭证”
的多请求流程，第二步失败要保留并返回原 connection ID，可继续保存，不能提示整体成功或
重试时制造重复连接。新增原子请求应仍调用现有领域服务并验证事务，不创建另一套凭证存储。

无目录接口按 MP-04 区分“未提供目录”与“认证拒绝”。首次计费验证须绑定精确合同、模型、
输入、授权和幂等命令，走既有生产事实；明确 401/403、无合同、无权限/授权仍拒绝。
普通生成不因手动输入 ID 自动获得首次验证豁免。该演进必须补齐 ADR 0005 的适用说明。

### 最终请求预览、提交与回执

扩展现有 `execution-plan`，由同一 Compiler 产生以下**非秘密投影**：

- 输入来源：已保存对象/版本、原始 prompt、显式采用的优化版本；
- 解析结果：connection/credential revision ID、远端模型、模式、合同/compiler/prompt 策略版本；
- 最终请求：转换后 prompt、有效参数及单位、有序 Artifact ID/hash/角色和交付类型；
- 转换说明：默认、映射、近似、未支持项及字段级错误；不得省略字段却声称已生效；
- 确认身份：编译 fingerprint、输入版本、允许晚绑定的传输字段名、可提交状态和阻塞原因。

预览不调用 LLM、上传素材到供应商、获取收费结果或创建执行事实；需要 LLM 优化时走显式
提案入口。返回的 JSON 不含鉴权头、Key、签名 URL、base64 或可复用下载凭证。
服务端保存/重建的不可变编译内容与其 UI 投影必须可核对，具体持久化位置见 DATA_MODEL。

`executions` 只受理该预览对应的保存版本与 hash，原子检查权限、模型/凭证修订、引用、
合同、授权和幂等命令。旧预览以类型化冲突拒绝，且零排队、零 create；不能先受理后再
解释“参数已经更新”。同命令重试返回原 receipt；用户明确“再生成一次”产生新的命令身份，
不能把等同的 prompt/hash 当作永久去重键。Worker 消费同一冻结语义请求，见 MP-07/RT。

错误合同复用已有稳定 code，新增内容通过 Pydantic/OpenAPI 生成。最少包含非秘密的
correlation ID、字段/引用定位、是否需新预览及明确恢复动作；区分查询原任务与新提交。
HTTP 状态与业务状态须一致解释，`unknown_submission` 不返回引导自动 create 的重试提示。

#### 创作者参数与预检的具体接口设计（目标，未实现）

| 既有入口 | 本切片扩展与约束 |
|---|---|
| `GET …/model-capabilities?stage=…&mode_id=…` | 解析当前 Binding；返回同合同的参数 schema、可编辑性/映射限制、来源与身份；显式 `model_id` 目录查询不等于当前选择或账号资格 |
| `PATCH …/shots/{shot_id}/design` | 在既有 `director_state` 下校验并保存 typed `generation_settings`，与原始 prompt 分开；保留其它设计字段，校验 `expected_version`，返回保存后的版本；结构见 DATA_MODEL |
| `POST …/shots/{shot_id}/execution-plan` | 从已保存 Shot、阶段设置和当前解析身份形成单一冻结编译结果；允许接受已声明的近似（请求体 `accept_approximations`）并更新计划指纹；返回完整安全投影和确认指纹，不接受任意调用方参数 JSON 绕过保存 |
| `POST …/shots/{shot_id}/compile-preview` | 保留只读诊断用途，复用同一构建/编译结果的安全投影；计划按允许未接受近似的方式构建，存在能力缺口时如实返回 `readiness=blocked` 与 `UNACCEPTED_CAPABILITY_GAP`；请求不得切换项目或带 `accept_approximations`（422）；删除独立拼五秒和拒绝所有 native_options 的重复构造；诊断成功仍不表示账号或传输验证通过 |
| `POST …/shots/{shot_id}/executions` | 精确指纹、输入版本、已接受近似及命令身份；受理前原子验证，失败不创建 NodeRun/排队/create；成功将同一语义请求冻结到原 NodeRun |
| `GET …/shots/{shot_id}/executions/receipt` | 按原命令查询；恢复只观察已受理事实；404 也不作为自动另开命令的依据 |

上述 URL 的省略部分沿用各入口当前项目路径；这是现有端点演进，不新增通用生成 API。
常用项和 native 参数必须同时经过模式 schema、产品开放范围及实际 Compiler 映射校验。
字段级错误定位到阶段/字段/引用，并区分未知字段、不支持、越界、类型错误、条件冲突、
版本/身份失效；前端可以校验，但不能代替后端。未保存覆盖、受保护字段及越权对象均拒绝。

确认指纹覆盖最终文本、有效参数及类型、生成时长、项目画幅、输入/合同/Compiler 版本、
连接与凭证修订、有序引用及内容 hash、接受的近似；计划时长等参与编译的保存事实同时纳入
版本核对。仅允许列举的认证与短期传输槽晚绑定。抽屉直接消费该投影，不从执行历史摘要
拼出另一份“本次发送”。接受近似会改变指纹，必须重新展示并再次确认；阻断项不能仅靠勾选消除。

命令身份与计划指纹分离：用户一次明确确认生成产生一个幂等 key，并在发送前保存原操作
身份；双击、响应丢失、恢复查询沿用原 key。用户明确再次生成即使计划相同也产生新 key，
不能继续仅用 fingerprint 作为永久命令身份。相同 key 不同请求拒绝，重放已受理同命令返回
原回执；未知提交不自动重发，回执丢失测试必须断言零新增 Provider create。

公共请求投影不返回原始 wire JSON 或鉴权材料；模型、参数和参考按安全白名单结构展示。
哈希只保留凭证修订身份，不包含 Key、签名地址或易变时间戳。具体响应名与错误 code 以
实现后的 Pydantic/OpenAPI 为唯一类型源，本节不宣称这些扩展已出现在当前 OpenAPI。

### 预演、审片与剪辑

动态分镜读取现有 Shot、Artifact、保存时长/字幕/音频的播放投影，不新建服务端生产入口。
缺媒体返回可定位的缺失信息；前端不得为补齐播放自动生成。相邻镜头与审片证据读取验证
同项目的对象、版本、采样与血缘，复用本文件的视频证据合同。

审片中的“通过并设为正式”可把两个现有显式动作组织在一个明确标名的交互中；不能改变
`approved` 与 Formal 的领域区别。批准成功而 Formal 冲突时保留批准事实、回显冲突及最新
候选，不提前展示正式成功，也不发第二条生产请求。

Editing 继续使用既有 EditSession timeline 和乐观版本。预览和导出共享顺序、trim、时长、
片段配音音量、现有配音与字幕的时间映射；不把只播源片段当作编辑效果预览。不支持预览的高级效果
明确标识，保留数据与现有导出。保存 409 返回冲突语义，前端保留草稿；Export 绑定已保存
版本，不能偷偷 Save。验收采用 AC-11–AC-15，新增类型统一从后端生成。

剧本树是既有 StoryProposal 的读投影；“采用当前场”仍提交准确的 operation ID 集合。
服务端验证父级存在或已显式纳入同一事务，并按依赖顺序执行；不能只靠前端选中父级保证完整性。
重复/部分已采用与 409 复用既有提案回执，不增加场景树写入端点，也不自动包含其它场或删除操作。

连续性看板通过既有批注/修复接口流转，定位精确 Shot、Artifact/NodeRun 和时间点；
人工清单不等于审批。连续性四区证据通过镜头详情或上下文读取投影一次性获取相邻首末帧与参考资产，
避免多重并发散装请求竞态。场景工作区的 `dialogue_tracks` 按镜头一次性返回正式视频、正式合成、
配音任务和音频内容哈希，或 `no_dialogue`、`not_pinned`、`unavailable`。
列表读取无需逐镜反查。用户播放已选对白时，`GET /projects/{p}/shots/{s}/dialogue-track` 只读复核
该镜头的同一身份；资格失效或读取失败即停止试听。候选视频可播放自身原声。
剪辑替换只读当前 Formal manifest，再修改既有 EditSession 草稿；来源复核失败、版本变化或
源裁切越界必须明确阻断，源时长不足不能静默重裁切或改正式素材。

## 无前端消费者的能力：先判用途，再决定清退

| 对象 | 用户是否需要该能力 | 当前处置与权威替代 |
|---|---|---|
| video-frames / 视频采样证据 | 需要，人工审片需比较时间上的变化 | 已由相邻镜头对照消费首/末帧；下节仍含待完成的深入审片目标 |
| 项目 dispatch / NodeRun enqueue HTTP | 需要生成/修复/恢复，不需要控制队列 | 退役这两个 HTTP helper；保留内部 scheduler 与 Worker 调用，使用既有 executions/receipt、repairs、maintenance recovery |
| worker/tick、provider-reference token、status/metrics | Worker、Provider、运维需要，不是创作页面 | 保留；不为了制造消费者而增加前端按钮 |
| 旧项目 Provider Binding 写入 | 当前媒体绑定归项目模型配置 | 写入端点已移除；`GET …/provider-bindings` 提供旧记录核对 |
| TEXT_LLM_* 与旧文本凭证写面 | 需要文本模型，不需要旧凭证入口 | 当前文本 HTTP adapter 消费部署配置或空间连接；沿用 ProviderConnection 与模型选择，不恢复旧环境变量/写面；来源隔离缺口见 MODEL_PROVIDER |
| 旧实验 ORM / DTO | 需要隔离实验，但不需要旧生产轨 | 当前 ExperimentBranch；旧表仅历史映射，不重新给 UI 提供旧入口 |

### 视频证据与候选审核：精确目标入口与待完成证据设计

**范围**：仅桌面。复用 Review 工作区与现有候选/修复事实，不新增第二条审核或生产
主链，不自动生成媒体，也不把读取帧作为付费 Provider 操作。

**入口与准确目标**：候选托盘提供“审查此候选”；修复步骤提供“审查本步候选”；
正式视频保留“审查正式版本”。均进入现有 /projects/$projectId/review，携带经过
校验的 shotId、artifactId、reviewKind、stage，可附 repairRequestId/repairStepId。
普通无目标路由可沿用正式版本作为默认；明确传入 artifactId 时，失效或不匹配就
报错，绝不回退成“当前正式视频”。stage=formal_video 是准入用途，不表示目标
已经 Formal。服务端仍校验工作空间、Project、Shot、Artifact 血缘和对应审查记录。

**已实现（current）**：候选托盘与修复步骤提供携带精确目标的审查入口。ReviewWorkspace
使用工作台返回的镜头候选 / 正式结果校验目标；修复入口额外核对请求、步骤和结果。
显式目标无效时显示错误，不回退正式版本。播放器、批注与人工决定绑定同一 Artifact；
切换目标会隔离本地草稿、幂等键及迟到提交反馈。RepairStepRead 只读投影本步
NodeRun.result_artifact_id，不另存可修改副本，也不以 adopted_artifact_id 猜测候选。

**设计未实现（not current）**：服务端全链血缘 / 错 Shot 拒绝审计、候选正式采用按钮的
资格、下述视频证据清单与交付，以及对应 8080 端到端验收尚未完成。下列「合同与证据
来源」「单一桌面组件」「避免重复解码与伪证据」「操作与状态」「验收切片」均为待实现
设计，不得当作已上线能力引用。

**单一桌面组件**：复用 VideoReviewTimeline，加一条按时间排序的视频证据条与可选
参考对照区。展示首/中/尾帧及已有的 scene-change 采样；每帧显示准确时间和角色，
点击定位同一个 Artifact 的播放器。标准参考图取该 review 输入绑定的 canonical
Artifact；正式关键帧若另行展示必须标明其不同身份，不默认把它等同 canonical。
批注继续用 video_time，绑定目标 artifact_id；旧的 Shot 级批注单独标明范围，
不能将旧产物的时间批注当成新候选的批注。

**合同与证据来源**：优先扩展现有 review-summary 的类型化 evidence 投影，来源仍是
该 review_node_run_id 的 review_artifact_id/JSON 和已冻结输入，不引入新审核表：

- source Artifact ID/hash，review NodeRun/Artifact ID，sampling_version；
- canonical reference Artifact ID/hash；
- frames：sample_id、role、timestamp_seconds、frame_content_hash、delivery path、
  available/unavailable 状态及明确原因。

审片可以将当前静帧或所选视频的有限取样画面附给已有项目导演对话。以当前镜头版本、
原 Artifact 哈希和每帧时间为依据，沿用既有视觉模型、项目用途及来源许可审查。导演返回的
建议只能引用实际提交的编号，未见或无有效结论的画面须标明。音频和字幕轨道不进入视觉
请求合同；此建议不能通过审片、正式选用或发起制作。

在作品放映台的已交付成片上，可以主动核对音轨与字幕时间。音轨的存在和时长仅来自该 MP4
交付时记录的探测，旧记录缺字段不推算。播放器只读取所选成片对应的独立 SRT；能核对 SRT
字节哈希时才检查区间，只有从同一导出的固定剪辑、时间线哈希及片段时间表恢复出对应目标时，
才比较字幕偏移。历史版本不读取现行草稿，未听声音，也不核验语义、字幕文字、烧录字幕或音画
同步。此核对只读，不改变审片决定。

当前 video-frames/{role} 返回 PNG，支持首中尾与抽样时记录的变化点，但无法独自承载上述合同。
后续扩展其交付合同时必须绑定对应的审查身份/采样版本，并支持清单中的采样，而非
接受任意对象路径。保留旧 PNG 读取不等于承诺它已经是完整的证据接口。

**避免重复解码与伪证据**：同一视频与采样版本只生成一组派生帧。优先由已有本地
review 节点在生成证据时将帧作为不可变派生 Artifact 物化，复用既有存储/血缘，
不新增 ProviderOperation 或伪造生产成功。旧记录仅有 hash 时，只有按相同版本
重建并验证 frame hash 一致才可作为对应证据交付；不能重现时显示不可用，不把
现在抽出的近似帧冒充历史证据。缓存键至少隔离工作空间、Artifact/hash、采样版本；
权限检查不能被缓存命中绕过。GET 不创建生产 NodeRun 或触发远端生成。

**操作与状态**：查看/定位/切换候选是零写入；保存批注、人工通过/拒绝、设为正式、
继续修复分别走各自现有命令。按钮资格只消费服务端 allowed_actions/blocked_reason
及当前版本，不复制准入规则；不能因缩略图加载成功自动放行，也不新增一条全局
“审核通过即自动 Formal”的规则。已有人工决定幂等与 expected_shot_version 保留。

加载、无审查记录、无参考、帧不可解码、证据过期、权限失败和提交冲突分别展示。
切换 Artifact 后取消旧请求、清空局部播放/选择状态；不显示上一候选的迟到响应。
只有 bytes 预览而无可核对证据时必须明确标注，不生成一致性分数或冒充已审核。

**验收切片**：

1. 先补准确候选导航与 RepairStepRead 的只读目标投影；旧正式入口仍可用。
2. 再补 review-summary 证据清单与权限/不可变交付测试；三帧请求不得重复采样。
3. 接桌面证据条、时间定位和绑定 Artifact 的批注，复用现有人工决定面板。
4. DOM/网络断言覆盖：候选 A 与正式 B 不串目标；迟到响应不串图；修复候选未
   Formal 仍可准确审查；跨工作空间/错 Shot/错 review ID 拒绝；损坏证据不冒充
   通过；浏览帧不产生 mutation/Provider 请求；人工决定不自动改 Formal；409 保稿。

以上设计实现时先更新后端 OpenAPI，再生成客户端；不能在前端自行发明证据响应或
直接调用不存在的接口。在标注「已实现（current）」之外的段落完成并改标之前，
本节整体不得作为发布完成证据。

## 生产只读模型：摘要、观察与历史

这些 GET 都要求登录、选中的 workspace 与项目所有权；不会受理或重试生成。

| 路径（项目前缀 `/api/v1/projects/{project_id}`） | 合同 |
|---|---|
| `/production-summary` | SQL 按镜头 / node key / 执行分支 / 实验选择有效尝试，返回计数、最多 20 条当前失败、`has_more_failures` 与九个 canonical 环节的 `stages`，不返回冻结提示词或全量产物血缘 |
| `/node-runs/status?run_id=…` | 1–100 个精确 ID，按请求顺序返回状态、结果 Artifact ID 与 `error_code`；任一缺失或跨项目即整体拒绝，不返回部分成功。调用方用 `PROVIDER_SUBMISSION_UNKNOWN` 区分需人工对账的未知提交，不按普通失败重试 |
| `/production-history/runs` | 历史尝试的轻量分页，只读定位、状态与错误摘要；包含旧尝试，不能当作当前状态计数 |
| `/production-history/artifacts` | Artifact 只读分页，不下载媒体内容；回收/不可用状态仍按正式存储事实呈现 |

剪辑音频选择复用 Artifact 分页的 `usable_audio=true` 只读筛选：仅返回同项目、类型为 audio、MIME 为 audio/*、存储 available、未软删除且有非空媒体对象的产物。筛选先于 keyset 分页，limit 仍为 1–100；不把 Asset 身份当作 Artifact，不创建生成或修复任务。省略此参数时，历史页原有的完整存储状态展示保持不变。

`stages` 按 `SHOT_NODES` 顺序固定返回九项，每项为 `node_key`、`status_counts`、
`latest_failure`。只统计 `execution_branch=formal` 且无 `experiment_id` 的有效尝试；
实验计入顶部资源总数，但不能补齐主线环节。未知 node key 不做子串匹配。
没有记录时返回空计数和 null 失败，不表示完成。每个环节最多一条当前有效失败，
不受全局 20 条失败窗口挤出，错误摘要最多 500 字符。执行完成不是人工 Review 或 Formal 的凭据。
摘要服务使用固定 4 次 SELECT（计数、产物数、近期失败、各环节失败），不随镜头数增加逐项查询；
路由权限查询另计。

历史接口 `limit` 默认 25、范围 1–100，游标按 `created_at DESC, id DESC` 稳定分页，
返回 `items` 与 `next_cursor`，无下一页时为 null；无效游标返回 422。
原 `/snapshot` 保留供完整诊断/证明工具使用，不再是制作总览或成片等待的轮询接口。
其依赖读取与 Worker 共用同一失败关闭判定，通过批量读取避免逐 run 查询。
查询数量回归在 `test_production_bounded_reads.py` 中覆盖不同数据规模；这不是响应时延 SLA。


### 镜头配音配置与成片准备身份

- 当前语音配置见[项目语音能力](#project-voice-options)。镜头通过 design PATCH 与 `expected_version`
  保存 `ShotVoiceSettings`。省略 `voice_id` 时使用已配置的项目默认音色，`rate_percent` 范围为 -30 到 30。
  生成前核对项目语音绑定和实际音色，所需配置缺失或音色不匹配时拒绝执行。
- FinalFilmPrepareRead.preparation_fingerprint 表示本次实际准备的尾部素材身份（包含相关 NodeRun）。客户端将该指纹和剪辑会话/时间线版本一起用于显式 render 的幂等键；缺少此回执时不盲目重试或渲染旧素材。

## 生产运行取消（受控写）

`POST /api/v1/projects/{project_id}/node-runs/{run_id}/cancel` 是运行取消的唯一入口：要求登录、选中的
workspace、项目所有权与 CSRF；只更新本次运行的可取消状态，不重新提交、不删除远端任务、不创建新的
ProviderOperation。

- `queued` 且没有已提交的 ProviderOperation：直接记为 `cancelled`，返回 `cancellation_requested_at`。
- `running` 或已有提交记录：记为 `cancel_requested`，由 Worker / 恢复扫描按冻结的远端身份确认取消；
  重复调用幂等返回当前状态，不重复请求远端。
- `completed` / `failed` 等终态：`409 CONFLICT`，不修改既有结果。
- 跨项目或不可见项目：`404`，项目所有权检查先于运行查询。

## Resumable repair commands

`step-plan` is read-only: it resolves saved Shot references (excluding experiments),
the current model/connection/credential revision and saved creative inputs into the
same WorkbenchExecutionPlan used for dispatch. Unresolved or unsupported references
fail closed. Approximate references may be previewed as warnings; they are not
executable until the user explicitly requests a second preview with
`accept_approximations=true`, then confirms its new fingerprint with the same flag
in the execution body. They are never silently dropped or auto-accepted. A changed
input requires another preview and explicit confirmation.

Repair step previews also return `compiler_contract_preview` from the same
Plan → Intent → Compiler path. Execution requires its exact
`expected_compiler_wire_fingerprint` alongside the plan fingerprint and ordinal;
missing, blocked or changed proof cannot create a NodeRun. The acknowledged hash
is frozen for the Worker's actual-wire check. Receipt recovery compares the
original proof before reading mutable model settings, so the same key cannot
authorize a different Compiler request.

One Shot has at most one active Repair. Progress comes from NodeRun status, the
exact adopted Artifact and its applicable stored human decision, never step count.
For keyframe-then-video repairs, media ordinals are 1 and 3; review remains the
existing Review/Formal UI action, not another provider command. `next_action` is
`execute_step`, `wait`, `human_decision`, `ready_to_close`, `close_or_replan`,
`reconcile_submission` or `closed`;
`next_step_ordinal` is non-null only when a media step can be previewed. A lost-response
retry with the same key, ordinal and fingerprint returns its original receipt before
re-resolving mutable settings; it cannot advance to the next step. No blind repair
retry exists for failed/unknown provider work. `node_run_error_code` exposes
`PROVIDER_SUBMISSION_UNKNOWN` even though the NodeRun status is `failed`; such a
repair cannot be abandoned to unlock another submission before reconciliation.


<a id="director-agent-api"></a>
## Director Agent API

[工具循环合同](DIRECTOR_RUNTIME.md#director-agent-target) 的基础后端接口已接入。
全部入口要求所选工作空间和项目归属，写入要求 CSRF；不提供媒体执行权限。

| `/api/v1` 下的接口 | 合同 |
|---|---|
| `POST /projects/{project_id}/director/threads` | project/scene/shot scope；同一项目同 scope 复用既有 Thread |
| `POST /projects/{project_id}/director/threads/{thread_id}/messages` | content、request_key、intent、观察版本和限额；可选 `utc_offset_minutes`（-840 至 840，用户时钟相对 UTC 的分钟偏移，冻结到本轮供模型读相对日期；不传时不改变请求标识）；scope 来自 Thread，actor 来自认证。**202** 返回 `AgentAcceptance`；同 key 同输入重放 **200** 原受理，同键异输入 409 |
| `GET /projects/{project_id}/director/threads/{thread_id}/requests?request_key=…` | 返回 `AgentRequestState={acceptance,turn}`：原受理事实与当前 Turn 摘要；完成轮次的 `memory_status` 明示讨论记录 updated/invalid/missing，旧或未完成记录为 null；不依赖模型/checkpoint 可用性，404 只表示当前权限下未找到 |
| `GET /projects/{project_id}/director/threads/{thread_id}` | limit/offset 分页 user/assistant 消息和关联 Turn；assistant 消息可带 `citations` 和 `question={options:string[2..4]}`（导演的结构化提问选项，每项至多 60 字，消息正文即问题）；不可读的已存选项按 null 返回；内部记忆元数据与来源证明不原样公开 |
| `GET /projects/{project_id}/director/turns` | 按项目和可选对象范围列出 `DirectorTurnSummary`。包含状态、等待原因、下一步、修订和提案引用，来源脱敏标记沿用详情规则。 |
| `GET /projects/{project_id}/director/turns/{turn_id}` | 按原轮次读取详情、待确认建议的完整差异和公开调用证据。单次调用的上下文统计在详情中按步展开。 |
| `POST /projects/{project_id}/director/agent/turns/{turn_id}/stop` | expected_revision + request_key；仅 Agent，Workflow 使用原 runtime stop；已退役通用 stop 路径保持 404 |
| `POST /projects/{project_id}/director/agent/turns/{turn_id}/interjections` | thread_id + request_key + content[1..4000]；向进行中的 Agent 轮次追加用户消息，**202** 返回 `{turn_id,message_id,sequence,consumed}`；同键返回原记录 |
| `POST /projects/{project_id}/director/agent/turns/{turn_id}/retry` | expected_revision + 新 request_key + 可选 `confirm_unknown_submission`；按原受理意图受理一个新请求，不重放已生效的调用；来源为 `unknown_submission` 或仍为 `submission_started` 时必须显式确认，否则 409 `DIRECTOR_AGENT_RETRY_CONFIRMATION_REQUIRED` |
| `GET /projects/{project_id}/director/turns/{turn_id}/tools` | limit/offset 分页工具身份、状态、hash、观察版本和安全错误；不返回参数或完整结果 |
| `GET /projects/{project_id}/director/proposals/{proposal_id}` | 读取 Agent 轮次实际创建的待采纳提案及其 items；无 Agent 关联的提案不通过此入口访问 |
| `POST /projects/{project_id}/director/proposals/{proposal_id}/apply` | 用户逐项 accepted/rejected，重验版本并返回实际决定。完整制作计划通过持久业务步骤推进。暂停后的替换计划可明确选择确认并继续。 |

Thread 决定对话归属，`ui_context` 指明当轮已选对象，`expected_versions` 绑定观察版本。
`skill_ids` 只能选择项目已选技能的子集。同键异输入返回冲突。
普通对话可用 `memory_scope` 指定当轮创作参考范围 `project/episode/scene/shot`，对象由服务端解析。
`question_message_id` 指向当前用户最新完成轮次的 assistant 消息，`content` 必须是该题原选项。
答题仅接受普通只读讨论，禁止附带草稿资料、目标操作、技能、记忆范围或自动续跑。对象、版本或问题
过期时返回 409 `DIRECTOR_QUESTION_STALE`，同键重连仍先查原受理。
记忆读取提供 `scope_type`、`scope_entity_id`、`source_thread_id`、`evidence_message_ids`、
`exception_to` 和 `stale_reason`。旧记录无可靠适用范围时须重新确认。受理回执中的轮次摘要以
`memory_issue` 区分容量、适用范围和例外关系无法确认的情况，原话只出现在用户有权读取的记录里。
受理在短事务内保存 user Message、queued Turn 与 `director.turn.accepted` Outbox 事件；
不打开 checkpoint、不调用模型、不留内存后台任务，因此 HTTP 断开不撤销已受理工作。
相同请求先读取受理事实，恢复不依赖模型或 checkpoint 可用性；读取过期 Agent Turn
仅收敛状态。新 Agent 请求要求显式 chat_tools_v1 合同，
不满足时在写入前以 `request_accepted=false` 拒绝。
工具结果、Skill 方法和请求快照不通过 TurnRead 原样公开。
工具活动提供服务端来源、latency_ms 和可选晚到结果摘要；取消/失败状态不会被晚到成功覆盖。
response_summary.context 提供实际消息与工具定义的字节数、hash 与历史组省略数量，
不包含原始上下文。model_calls 计实际模型提交，tool_calls 计唯一工具回执，
内部 tool_requests 单独消耗循环调用上限。
历史选择按完整已完成 Agent Turn 分组，组内采用 ordinal 排序；
response_summary.history_selection 区分查询窗口省略、未关联旧消息省略与不完整组排除，
包含选中来源范围 hash。它与 context 中按字节预算省略的组数分开记录，不能把截断窗口
宣称为完整历史。停止操作与未完成工具的终止回执、在途文本的 unknown_submission
在同一事务提交；后续读取可收敛历史终态的未完成记录，不依赖原 handler 仍存活。

执行由 `worker-director` 独占：cron 扫描 queued Agent Turn 并入队 `execute_agent_turn`，
领取是单条 CAS（queued → thinking、epoch+1、写入 worker lease）。第二个 worker 只读
`thinking` 或终态，不加入执行；没有同步与异步双重执行所有者。worker 重启后 queued
轮次可安全重新领取，thinking 轮次按 lease/epoch 收敛为 unknown_submission 且不重放
可能计费的模型调用。GET/stop 可并发；断线后读取持久受理与结果状态。
当前 Agent 通过 GET 读取进度与工具审计。后续事件接线复用现有 SSE，
携带 event_id/turn_id/sequence/type/version；重连后 GET 为权威，
不新增 WebSocket 状态源，token streaming 非首版阻塞项，前端不从事件推导执行权限。

<a id="project-source-api"></a>
## 项目资料原件与本地提取 API

所有入口要求当前登录身份、选定工作空间和项目归属；写入还要求 CSRF。资料属于项目，
不进入公共资产库。原文提取不代表研究结论，也不会写故事、剧本、正式资产或生产任务。

| 请求 | 语义 |
|---|---|
| POST /projects/{project_id}/files | 二进制原件 body；query 的 filename、request_key 必填。更新已有文件还需 file_id、expected_version；新上传返回独立文件关联 |
| GET /projects/{project_id}/files | 有效关联列表，limit 1–100、offset；每项含当前修订身份和提取状态 |
| GET /projects/{project_id}/files/{file_id} | 当前修订；解除关联后仍可读取 unavailable 元数据 |
| GET /projects/{project_id}/file-revisions/{revision_id} | 确切历史修订与原文位置，excerpts 按 limit/offset 分页；total/next_offset 明示剩余内容 |
| GET /projects/{project_id}/file-revisions/{revision_id}/original | 登录态附件下载，不生成云端 URL；校验原件 hash/大小，解除关联后拒绝下载 |
| POST /projects/{project_id}/file-revisions/{revision_id}/retry | JSON request_key 必填；只为当前有效失败修订发起新的本地提取尝试，相同 key 重放不新增尝试 |
| DELETE /projects/{project_id}/files/{file_id}?expected_version=… | 乐观并发解除关联，保留修订和历史，不删除存储原件 |

单件原件上限由 `GET /projects/{project_id}/source-capabilities` 按格式返回。当前文档和表格 64 MiB，
图片 32 MiB，音频和视频 512 MiB。上传体流式累计越界返回 413。元数据或参数错误返回 422，归属不可见
返回 404，版本冲突或不可重试状态返回 409。上传回执省略内部 object_key。同请求 key 与不同内容冲突。
revision_number 与 content_version 分开显示，避免历史修订冒充当前版本。
source_available=false 的历史片段只供追溯，不作为当前有效原始依据。

pending/parsed/failed 是**原文提取**状态。能力查询列出实际可用格式和工具。
音视频本地提取最长 60 分钟。失败记录 `error_code` 并保留原件。后台复用 dispatcher，按持久 pending 修订恢复。
PDF 和音视频在块之间轮转并复用同一 attempt 的已校验私有回执。attempt 随重新受理递增，迟到的旧尝试不能覆盖新尝试。
机构研究摘要、人物、事件等语义结果及用户修正尚未接入这些接口。

## 机构版三级模型配置 API

依据Owner N06/N08，持久字段唯一归[DATA_MODEL](DATA_MODEL.md#三级配置的项目唯一来源)，
选择/解析规则归[MODEL_PROVIDER](MODEL_PROVIDER.md#配置工作区连接)。
复用原model-profile及生产预览/提交路径，不新增可直接生成的“模型管理API”。
工作空间的 model-profiles 路径管理语言模型方案。项目默认及旧媒体核对通过如下项目路径读写。

### 项目默认读写

`GET /api/v1/projects/{project_id}/model-profile` 返回
`{id: UUID|null, project_id: UUID, workspace_id: UUID, version: integer>=0,
initialized: boolean, migration_state: "ready"|"needs_review", media: ProjectMediaDefaults,
bindings: Record<planning-slot, BindingRead>}`。存在项目但无配置时返回initialized=false/version=0/三个media项null，
媒体项为空，可见性检查失败返回404。`needs_review` 返回 `review_fingerprint` 和
`configuration_conflicts: [{purpose, reason, model_id?, model_binding_id?, parameters, has_saved_parameters}]`，
供用户对照旧槽或绑定。旧槽的参数值须通过当前可见目录的非敏感数值、布尔值或枚举校验才会显示。
初期媒体绑定和旧槽并存的项目也要完成核对。原槽与参数归档在原项目配置行，单次生成使用已确认的当次参数。
已核对配置和旧记录各自保留；`GET …/provider-bindings` 可读旧绑定。项目核对仅展示当前工作空间可见的绑定身份。

`ProjectMediaDefaults = {image: MediaDefault|null, video: MediaDefault|null, voice: VoiceDefault|null}`；
`MediaDefault = {model_binding_id:UUID, display_name:string, connection_display_name:string,
status:"configured"|"unavailable", blockers:string[]}`；
`VoiceDefault = MediaDefault & {options:{voice_id?:string}}`。既有额外选项随历史配置保留。
当前语速使用单次任务参数，WAV 格式由已接入的语音协议冻结。项目级语速和指令默认仍待接入对应合同与运行时。
状态表示配置资格，不表示真实生成成功；展示的名称/状态为读投影，数据库只保存引用与选项。

原 `PUT …/model-profile` 接收
`{expected_version:integer>=0, media?:{image?:{model_binding_id:UUID}|null,
video?:{model_binding_id:UUID}|null, voice?:{model_binding_id:UUID, options:VoiceOptions}|null},
bindings?:Record<planning-slot,BindingInput>, resolve_configuration?:{review_fingerprint:string}}`。
额外字段拒绝，媒体slot键不能再放入bindings。
字段缺省不改，null明确清空，voice.options缺省为空对象；空模型为合法未配置，不自动选择第一个模型。
创建要求expected_version=0，响应版本1。更新要求当前version，在一次事务中校验授权、归属和所提交的选择并递增一个版本。
Binding存在但已停用不能作为新选择保存；已保存选择后来失效时GET仍保留身份并显示unavailable，不用null掩盖。
同请求重复旧版本返回409，不增加版本；首次创建响应丢失只GET核对，不重复创建配置行。
待核对旧项目通过同一个PUT提交resolve_configuration：必须包含三个media项的明确选择或null，
并匹配GET给出的旧配置/冲突来源指纹与expected_version。服务端重新核对来源与权限，全部解决才切换到ready。
它不是忽略迁移冲突的开关；漏项、陈旧指纹或不可见/失效绑定保持needs_review并返回409/422。
核对后旧记录继续保留作证据。原工作空间路径下的 media-config、review、reconcile 与 simple-mode，
以及旧项目 Provider Binding PUT 已退役。工作空间方案可复制原语言模型槽。项目首次写入未提交语言配置时可保留工作空间语言设置。

无效形状、未知字段、旧媒体槽及非法音色返回422；项目或Binding不可见返回404；版本或核对冲突返回409。
401/403 沿现有会话及 CSRF 规则。结构化错误包括领域 code、相关 field_path 或 actual_version。
每次保存不调用Provider；配置保存成功与连接检查/生成成功不可混为一种toast。

### 生产就绪（I8b）

`GET /projects/{p}/production-readiness`：按作品类型返回只读就绪模型——`work_type/planned_episode_count`、
episode/scene/shot计数、正式首帧/视频/合成计数、图片/视频/语音默认是否配置，以及`items`（story_structure/
scenes/shots/media_defaults/formal_media）与`blockers`；纯读，不建Graph/NodeRun、不调Provider。
单集要求恰1集，多集要求≥2集（未填计划时按已有集数判定）。

### 恢复信号（I7）

`GET /projects/{p}/director/runtime/turns/{turn_id}/resume`：只读返回该turn待处理的resume wakeup
`{signal_id,reference_id,expected_runtime_revision,attempt_count,created_at}`；无待处理信号404
`DIRECTOR_RESUME_NOT_PENDING`。已有`POST …/resume`用同一身份重驱；读端点不触发任何执行。

### 创作方向（I7）

`GET/POST /projects/{p}/creative-direction` 读写项目级创作方向。POST 要求 `expected_profile_version`，
版本冲突返回 409 `CREATIVE_PROFILE_VERSION_CONFLICT`。`direction` 去除首尾空白后为 1–4000 字。
可随同提交 `comparison`，其中 `options` 包含 2–4 个不同方向，每项填写 `direction`、`reason` 和
`cultural_basis`，`selected_index` 从 0 开始。可选的 `source_message_id` 必须指向本项目项目级
导演线程中的助手回复。两者随同一次版本校验保存并回读。普通方向写入清除旧的比较关联。
故事生成使用已保存的 `direction` 作为上下文。可显式记录 `rejections:[{index,forbidden_phrases}]`；
未选方向不是否决，选中项不能同时被否决。只有用户填入的具体禁用词句进入导演与编剧上下文，不发送其他备选正文。
禁用词句随方向版本冻结，生成剧本若仍含其中的精确词句，拒绝形成新的故事/制作方案；文风等语义要求仍由用户审阅。

方向可选填最多 8 个 `expression_points`，每点说明拟采用的精确短句：`cited` 固定到已有可读资料的版本、段落和内容指纹，
`artistic` 和 `uncertain` 分别要求剧本原样出现【艺术创作】与【待核实】标记。用户标注依据不等于系统确认史实。
普通生成剧本在已有文本准入处校验选中点的已有研究、创作与外发声明，并继续使用原项目及目的地判定。
未选方向不会发送给编剧，也不会因保存触发模型。短句只有在正文及对应镜头画面或对白唯一、原样出现时才形成提案。
先采用同一提案的正文再采用带出处的镜头。应用成功时，原 `story_content_generated` 回执记录实际剧本文档版本、
镜头版本、内容散列和精确字符范围；幂等重放不另记。 `GET /projects/{p}/script` 在
`expression_evidence` 中只显示与当前正式正文、镜头版本吻合的回执，原文权限撤回时不再提供引文。
旧版本没有此段证据时不补造，新的修改不自动继承。

完整成片新建剧本使用同一份选中方向的表达点与相同的唯一匹配规则。候选内部的可选版段由服务端冻结在计划指纹中，
客户端和导演工具不提交映射。来自资料的短句必须已经进入导演实际读取的固定来源证据，并继续使用现有的
来源、外发与导出授权；缺原回执不生成有据计划。独立旁白锚定已批准的原文、集号与原段落标识和内容散列，
待核或艺术创作是单独的元数据，不向语音文本或字幕拼接标签，也不删除用户已批准的正文。
实际采用后原 `apply_story` 成功回执记录剧本和镜头版本或旁白段落，并沿原执行回执到交付版本。
交付卡以 `expression_evidence` 查阅，原文仍按当前许可与固定版本读；原回执不改，旧未留证不补造，
现存稿复用、局部改稿不能自动取得新的逐点证据。逐点剧本出处不是对成片历史准确性的自动判定。
现存正式故事的紧凑制作提案支持明确的仅字幕或逐片段配音选择。每个有声片段只能选该镜头的唯一已确认角色对白，
或按本集已保存旁白的段落键和内容散列绑定独立旁白；未配音的片段须明确选择静音。同镜重复、多人对白、拼接或自动降级不在此合同内。
采用原剧本哈希、镜头版本及现有来源血缘，并独立计入每条配音的生产调用上限。使用已配置的语音模型及明确音色；
缺少角色、原文、模型或许可时不能提交替代字幕方案。仍经同一计划冻结、提案确认、制作与导出链。

### 平台管理与单次选择

平台沿既有`/workspaces/{workspace_id}/provider-connections`、Binding/Catalog/能力检查读取及版本化写入，
增加voice的media_type/purpose枚举和协议合同验证。目录读取/连接检查仍与新生成隔离，真实付费探测不随UI重构开放。
规划中的 `GET /api/v1/projects/{project_id}/model-recommendations?purpose=image|video|voice&limit=1..20`
是零生成读模型，返回`{project_configuration_version, requirements_fingerprint, items:[{model_binding_id,
display_name, suitability_reasons:string[], capability_summary, blockers:string[], evidence_level}]}`。
候选只取已接入且当前用户可见的本Workspace绑定，排序依据版本化能力/项目需求，结果不自动保存。
排序合同capability-fit-v1为可解释的稳定序：先排除硬阻断，满足全部必需能力，再按已有可用性证据等级、
匹配的明确可选能力数量降序，最后按Binding UUID稳定排序；不根据模型名字推测质量/成本/速度。
响应增加ranking_version，不保存第二套“推荐默认模型”；界面列明推荐理由与证据不足项，用户仍须明确选择。
证据不足标未知，不捏造画质/费用/速度；接受推荐仍需项目PUT或本次预览确认。

单次图片、视频和语音沿用各自生产预览、语音选择和提交路径。图像和视频接受 `requested_binding_id?:UUID`，
省略时取项目对应默认。由旧 `requested_model_id` 提交的媒体请求返回422，冻结结果继续记录已解析的模型名和绑定身份。
模型选择、参数和参考改动后重新预览。
返回`configuration_source:"request_override"|"project_profile"`、`project_profile_version`、
完整冻结身份、supported_controls、incompatibilities、送出范围及preview_fingerprint。
unsupported控件不呈现为可填写，但已有草稿不兼容项明确返回field_path/reason/allowed_values，不自动丢弃。
提交沿已有用户授权与幂等命令，校验指纹、权限、限额和当前准入；未知提交仅查原回执，不用新Binding重发。
这些字段的最终生产DTO与路由由D7按现有调用链完整核对，不能据本节建第二条媒体提交路径。

<a id="project-voice-options"></a>

`GET /projects/{p}/voice-options` 返回当前工作空间与项目 Owner 可读的项目语音 Binding 能力投影
`{status:configured|unavailable|missing,binding_id,model_id,provider_type,reason_code,default_voice,
voices[{id,label,locale}],supported_controls,notice}`；音色/控件来自binding对应catalog entry的
`option_schema`。未配置绑定返回 `missing`，停用或错配返回 `unavailable` 并说明原因，
`configured` 表示该项目配置可解析。读取只查询本地绑定和目录。

配音受理时按项目选择或本次明确指定的模型冻结 `voice_model` 身份，由 `speech_runtime` 发送一次。
历史回执按其当时冻结的 Spec 读取。

### 待接入的配置事件与前端状态

复用现有project EventLog/Outbox：`project.model_configuration.changed`，payload为
`{project_id, profile_id, previous_version, version, changed_purposes:('image'|'video'|'voice'|'planning')[]}`。
事件与保存同事务，无密钥/URL/Prompt；event_id按现有事件身份去重。SSE仅用于使对应查询/未提交预览失效，
不把事件当新默认事实，不发新生成。发布者必须持项目scope；按既有权限向Owner投递，跨项目缓存键不得复用。
MC01–08对应GET/PUT/CAS/推荐零调用/预览失效/错误恢复的API、PG与浏览器测试，D7落到具体文件；目前未运行。

## 机构版 API 合同：项目、资料、研究与知识

建项以作品类型、目标、受众与创作约束为输入。普通建项和 ProjectRead 不接受或返回旧导演档位、短剧模板起点或其初始化标识。

本节补充目标合同，不声称已注册路由。现有实现仍以上文源码/OpenAPI为准；未来实施直接更新同一路由和全部调用方，
不长期保留两套DTO/事实源。来源为DATA_MODEL D2/D4、ARCHITECTURE D4、DIRECTOR_RUNTIME D3及Owner N02/N05/N08。

### 公共类型、权限与回执

- 下文路径均以`/api/v1`为前缀；UUID为规范小写字符串，时间为带Z的UTC RFC3339，hash为64位小写hex。
  写请求extra=forbid，不接受actor/owner/workspace/project归属覆盖或客户端指定内部状态。
- 项目接口要求已认证用户、所选Workspace与Project Owner一致，查询对象再核对project_id；写入同时要求CSRF。
  不可见对象统一404，不泄露另一项目是否存在相同hash/名称/请求键。owner知识接口按认证user构造scope，
  不接收任意owner_user_id；创建知识的workspace_id必须是当前所选且由该用户拥有的空间。
- `Command={request_key:string[1..160]}`；`VersionedCommand=Command+{expected_version:int>=1}`。
  request_hash规范化命令种类、路径对象、身份scope及完整业务payload（含expected_version），不含request_key/追踪ID。
  先鉴权，再查对应不可变回执：同key同hash返回原决定版本，异hash409；随后才CAS。不能先检查最新版本而拒绝合法重放。
  研究修订key在project内共享，知识修订key在owner内共享；二者由各自既有目标表的唯一约束保证，
  不是跨所有HTTP端点的全局键。无不可变回执的元数据CAS接口下文单列，不假称持久request_key支持。
- `Page<T>={items:T[],next_cursor:string|null}`；新增列表limit默认30/上限100，cursor有完整排序键、过滤条件hash与scope绑定，
  HMAC签名，最大2048字节；无效/过滤变化422，不悄悄回首页。排序默认created_at DESC,id DESC，
  fragment用ordinal ASC,id ASC，revision用number DESC,id DESC。分页不承诺冻结期间无新记录；对象版本用于后续写入。
- 新增JSON命令上限256KiB（含body与citations），单text字段<=64000字符，名称/标题<=240，数组<=200，
  citations<=200、quoted_text<=8000字符；超总量413/字段超限422。此为D7工程初值，二进制文件用D4处理档而非此上限。
  列表仅返回摘要（<=600字符）与身份/状态，正文、引用及历史分别分页读取，不在列表嵌入整个知识树。
- 统一沿现有Problem Details/AppError；新增稳定code及details.field_path/current_version/retryable_read。
  401会话、403 CSRF/显式操作无权限、404不可见、409版本/请求键/已失效输入、413超量、422形状/关联非法。
  当前能力不可用503与材料/模型许可等待是不同事实；不能用503表示已受理后允许重发。
  错误不带密钥、原件正文、object_key或未过滤上游响应。

### 项目目标与作品类型

扩展既有项目Create/Update/Read：`work_type:animation_promo|single_comic|serial_comic`、
`creative_goal:string<=16000`、`audience:string<=2000`、`planned_duration_seconds:decimal-string|null`、
`planned_episode_count:int|null`；精度/组合检查见DATA_MODEL。新机构项目必须选择work_type，旧NULL显示需确认。
更新沿Project.version CAS；作品类型、集数计划与现有分集/正式交付不兼容时409 `PROJECT_STRUCTURE_CONFLICT`，
返回可见对象摘要，不自动删Episode/Scene/正式结果。项目类型改变不能靠前端隐藏分集来实现。
单集并发创建第二集由Project锁与服务约束拒绝；宣传片不要求用户学习Episode，但内部交付作用域仍明确。

I1具体接线：`POST /projects`要求显式work_type；`PATCH /projects/{id}`接收expected_version及部分项目字段。
`POST /projects/{id}/intent-preview`使用相同输入，返回ProjectUpdateImpact：project_id/project_version、
episode_count、can_apply、blockers及可选affected_export_id。它只读，不保存项目/事件/提案，也不授予执行权限；
保存仍重新加项目锁、比较版本和验证结构，不能把旧预览当绕过并发检查的令牌。
ProjectChanged沿现有production.facts.v1通道，kind为project_changed；notice仅含project_id/project_version，不含目标或受众正文。
项目planned_duration_seconds是项目整体时长意图；连续剧也是全项目总目标，不代替每集/镜头/单次模型请求的计划与能力检查。

### 原件与解析

保留既有 files 路径及原件下载权限，解析结果通过版本化投影读取。网关、上传和存储均流式传输原件，
后台核对原件字节数及 SHA-256。旧 excerpts 迁移记录见 DATA_MODEL。

I1-02已实施基础部分：`ProjectFileRead`增加`current_extraction_id`；修订读取返回
`{source,extraction:ExtractionSummary|null,source_available}`；新增
`GET /projects/{p}/extractions/{x}`与`GET /projects/{p}/extractions/{x}/fragments`
（limit/offset/locator_kind，返回`{items,total,next_offset}`）；旧inline excerpts已移除。
PDF 和音视频提取完成后，`processor_evidence.blocks` 按来源范围列出 `index`、`unit`、`start`、`end`、
`input_hash` 与 `receipt_hash`。范围从零起算，右端为排除端点。`pdf_pages` 使用页索引，
`audio_ms` 和 `video_ms` 使用原件时间轴毫秒。未完成的块继续使用当前修订的 `pending` 状态。
I4-01已实施`GET /projects/{p}/source-capabilities`（实际组件探测、格式/上限/限制与
`profile_revision`，零解析零模型调用），`SourceFragmentRead`增加派生`limitations`（机器转写、
纯视觉输入、低OCR置信度、整页OCR），片段`extraction_method`/`processor_ref`记录真实处理器。
同一批次已实施retry/reparse受理：两者都要求`expected_file_version`/`expected_attempt`/
`processor_profile_revision`（reparse还必须带`expected_extraction_id`），返回202
`ExtractionAcceptance={file_revision_id,accepted_attempt,event_id,processor_profile_revision,action}`；
同key同载荷回原回执、异载荷409 `SOURCE_REQUEST_KEY_REUSED`、profile漂移409 `SOURCE_PROFILE_DRIFT`、
陈旧basis 409 `SOURCE_STALE_ACCEPTANCE`、状态不符409 `SOURCE_STATE_CONFLICT`。上传事件改为
schema2，冻结`action/accepted_attempt/file_version/processor_profile_revision/request_hash`；
Worker只在该冻结合同下执行，旧无profile记录以`source_profile_legacy`失败并等待显式retry。
资料处理状态和当前分析修订由对应的 Source / Research 读模型返回。

`GET /projects/{project_id}/source-capabilities`返回`{profile_revision,formats:[{format,extensions,
available,max_bytes,max_duration_ms?,max_pixels?,supported_processing,limitations}],
components:{...bool},auto_analysis:{enabled,requires_confirmation,blockers:code[]}}`。
数值来自当前配置/实际可用处理器，不从扩展名推断能力；接口零解析、零模型调用。

| 方法/路径 | 请求与响应目标 | 关键边界 |
|---|---|---|
| POST /projects/{p}/files | 保留binary body、filename/request_key及更新file_id/expected_version；新增query analysis_mode=auto\|extract_only（默认auto）；返回201 ProjectFileRead | auto仅安排获准的处理，需模型/外发/费用许可时停在等待；上传请求不授权任意新调用 |
| GET /projects/{p}/files | 保留limit/offset以减少无关改动；新增include_detached=false；返回现行列表项的扩展 | 只列当前project；不暴露跨项目去重命中 |
| GET /projects/{p}/files/{f} | ProjectFileRead增加current_extraction_id/current_analysis_id与processing摘要 | 已接收/解析/研究分别表示，不将status=parsed标成研究完成 |
| GET /projects/{p}/file-revisions/{r} | `{source:ProjectFileRead,extraction:ExtractionSummary|null,analysis:AnalysisSummary|null,source_available}` | 零写入；旧历史修订与当前file指针明确区分 |
| GET /projects/{p}/extractions/{x}/fragments | Page<SourceFragmentRead>；可选locator_kind及limit/cursor | 固定Extraction，排序ordinal；不能用新快照替换旧引用 |
| GET /projects/{p}/source-fragments/{f} | SourceFragmentRead | 同项目鉴权；来源失联不返回可用原件URL |
| POST /projects/{p}/file-revisions/{r}/retry | `{request_key,expected_file_version,expected_attempt,processor_profile_revision}`；202 ExtractionAcceptance | 只重做失败的本地解析；不自动重做已有/未知模型调用；新成功Extraction独立不可变 |
| POST /projects/{p}/file-revisions/{r}/reparse | `{request_key,expected_file_version,expected_attempt,expected_extraction_id,processor_profile_revision}` | 显式重新识别已parsed的当前原件；202 ExtractionAcceptance，保留旧成功快照，不重做语义模型调用 |
| DELETE /projects/{p}/files/{f}?expected_version=N | 现行CAS解除关联与ProjectFileRead | 不硬删；响应丢失GET核对，不伪装request_key回执；重复旧version可409 |

`ExtractionSummary={id,file_revision_id,attempt,parser_key,parser_version,extraction_schema_version,content_hash,
coverage,completed_at}`；coverage/processor_evidence使用ARCHITECTURE/DATA_MODEL的固定schema，
完整processor证据按`GET /projects/{p}/extractions/{x}`读取，不暴露本机路径或外部凭据。
`SourceFragmentRead={id,extraction_id,file_revision_id,ordinal,locator:SourceLocator,extraction_schema_version,
text_content,content_hash,extraction_method,processor_ref,source_available,limitations:string[]}`。
ProjectFileRead.processing为`{extraction:pending|parsed|failed,
analysis:not_requested|waiting_confirmation|waiting_for_extraction|queued|running|completed|partial|failed|unknown_submission,
master_run_id:UUID|null,flow_instance_id:UUID|null,reason_code:string|null}`，纯读投影，
提取取FileRevision，运行进度取原Flow/Turn/Invocation，completed/partial取与current_extraction匹配的Analysis覆盖。
旧清单或已解除关联不能投影为当前完成；不新增processing状态列供另一写者更新。
重新识别过程中旧成功Extraction仍可历史读取，但不能冒充当前新attempt已完成；
processing.analysis可返回waiting_for_extraction并附原analysis ID，成功新Extraction后标需重新分析，不自动覆盖修正。
reparse仅当前可用修订且status=parsed；失败改用retry，已有pending不并行启动第二次识别。
expected_file_version/expected_attempt为整数>=1，expected_extraction_id为UUID|null且必须等于当前指针，
processor_profile_revision为服务返回的64位小写hex配置hash；新增属性和不匹配版本拒绝。
新retry目标也要求expected_file_version/expected_attempt及processor_profile_revision，统一返回
`ExtractionAcceptance={file_revision_id,accepted_attempt,event_id,processor_profile_revision}`，替代旧重试返回当前对象的模糊回执。
有固定多块source_extract_v1流程时另返master_run_id/flow_instance_id，无流程为null；它们也固定在受理事件中，
回放不读取后来另一次处理的Root/Flow来冒充原受理。processing里的流程身份是当前处理操作，不表示必有模型研究。
上述retry表格记录的是原接口基础，实施时更新现有调用者到本段新请求/回执，不保留两套新写DTO。
processor_profile_revision是source-capabilities返回的处理器版本/配置hash，Worker必须使用同一合同；漂移明确阻断，
不能以原请求键悄悄换解析器。已解析数据的重新识别是显式业务动作，不发生在GET或数据库Migration中。

已读ProjectFileService：当前重试键记录在原EventLog的project_file.extraction_requested payload.retry_key，
不另有解析任务表。目标扩展该事件schema_version=2，payload为
`{revision_id,request_key,request_hash,action:upload|retry|reparse,accepted_attempt,file_version,processor_profile_revision}`，
多块操作还含同project的master_run_id/flow_instance_id，普通单步为null；服务核验引用，JSON不冒称天然FK。
事件/Outbox/attempt状态同事务；同key同hash先回原事件受理回执，异hash409。原v1事件只能只读解释，
没有accepted_attempt不能伪造回执；旧未完成本地处理按部署排空/中断证据处理后让用户明确重试，不自动回放无版本事件。
SourceLocator是D2/D4的五类判别联合；schema2为0-based半开区间，UI显示页码时只加一，不能二次转换。
历史未确认定位标limitations，不伪造精确定位。机器转写/OCR引文保留方法提示，图像输入不能伪造逐字引文。

### 研究分析受理与结果读取

解析完成不意味着模型获准调用。自动研究沿固定`research_import_v1`、已有Turn/MasterRun/BusinessFlow，
不新增AnalysisJob或第二任务状态。首次上传只有在已绑定本次修订、指定模型与最大调用范围的有效授权下继续；
否则显示needs_confirmation及可预览操作，不能用项目名称或一条聊天消息代替授权。

I4-02已实施研究结果与用户决定（迁移0110）：`GET/POST /projects/{p}/research-results`、
`GET /projects/{p}/research-results/{r}`、`GET …/{r}/revisions`、`GET /projects/{p}/research-revisions/{v}`、
`POST …/{r}/revisions|accept|restore`、`PATCH …/{r}`（归档）。六类body严格校验（schema_version=1、
多余字段拒绝），引文必须指向同项目真实片段且引文逐字来自该片段、locator_override须在片段范围内；
`request_key`回执、`expected_version`+`base_revision_id` CAS、`origin=accept|restore`新增修订而非改写历史；
错误码`RESEARCH_REQUEST_KEY_REUSED`/`RESEARCH_STALE_VERSION`/`RESEARCH_STALE_BASE`/
`RESEARCH_RESULT_ARCHIVED`/`RESEARCH_CANDIDATE_ALREADY_APPLIED`。
事件正文可在 `POST …/{r}/revisions` 的人工修正中带 `time_review={stage,evidence:[{revision_id,citation_id},{revision_id,citation_id}],choice,year}`。
两个引文必须来自本项目不同、可读的原件版本及当前事件研究修订，第一项必须是本次修订的原版本；旧版本变动需重新对照。
用户先判定两条说法为同一事件阶段（`first_build|rebuild|other`），不同或未明身份、初建与复建不合并。
`choice=first|second` 只接受所选引文实际写出的四位年份；`unknown` 不填写年份。其他纪年、模糊时间保留原引文，不换算。
服务验证后在现有修订写入人工判断并保留两条固定引文；再分析不能写人工判断。私有对照身份不进入知识公开正文或模型输入。

已保存的文件修订可通过 `analysis-preview` 核对来源与目的地，再显式创建 `analyses`；研究检索只返回当前项目可读的修订。

I4-02b已实施分析预览：`POST /projects/{p}/file-revisions/{r}/analysis-preview`
（`{source_extraction_id,expected_file_version,category_set,target_results,requested_text_model_id?}`）返回
`{preview_fingerprint,source_revision_id,source_extraction_id,input_versions,model_identity,
source_use_summary,max_model_calls,missing_categories,blockers,expires_at}`；零模型调用、零写入。
blockers为`source_extraction_missing|source_extraction_not_current|text_model_unavailable|
requested_model_unavailable|source_use_blocked|egress_blocked:<reason>`；指纹冻结提取/片段数/类别集/
目标结果/模型身份/source-use与egress决定/处理器profile；`max_model_calls=1`（一次结构化调用覆盖全部类别）。
`RESEARCH_PREVIEW_STALE`（文件版本过期，422）与`RESEARCH_TARGET_UNKNOWN|RESEARCH_TARGET_KIND_MISMATCH|
RESEARCH_TARGET_STALE|RESEARCH_CATEGORY_DUPLICATE|RESEARCH_CATEGORY_UNKNOWN`按422/409拒绝。

I4-02b已实施分析清单读投影与发布：`GET /projects/{p}/file-revisions/{r}/analyses`（Page<AnalysisSummary>）、
`GET /projects/{p}/analyses/{a}`（含最多100条结果`{result_id,revision_id,category,disposition:current|candidate}`）、
`GET /projects/{p}/analyses/{a}/results`（分页）。清单只在一次完成的分析发布后存在：服务校验六类
`category_outcomes`（findings/none/incomplete、计数一致、none无输出、incomplete必须有原因）与全部引文
（同提取、逐字、claim、locator范围）后才写`research_analyses`/`research_analysis_results`/
`research_analysis_invocations`并前移`current_analysis_id`；同request_key+hash回原清单、异载荷409
`RESEARCH_ANALYSIS_KEY_REUSED`；源提取已变化409 `RESEARCH_ANALYSIS_SOURCE_CHANGED`。
I4-02c已实施受理：`POST /projects/{p}/file-revisions/{r}/analyses`
`{request_key,preview:AnalysisPreviewInput,preview_fingerprint}`→202
`ResearchAcceptance={master_run_id:null,flow_instance_id:null,turn_id,accepted_revision,read_url}`。
服务端按完整preview重算输入身份：指纹不符409 `RESEARCH_PREVIEW_DRIFT`；存在blockers 409
`RESEARCH_BLOCKED`（details.blockers）；通过后把冻结输入写入一个`scope_type=research_analysis`的
Director Turn（`input_versions`含extraction/类别/目标/模型身份/指纹/片段ID，`status=queued`），
同一项目内的同一 request_key 和原决定摘要返回原 Turn，许可变化后也能重读原回执；更改输入或复用其他作用域的键返回 409。旧回执缺少可核对的决定摘要时拒绝复用。
受理本身零模型调用。Worker 重读片段前按冻结指纹复核；正式发送前把原件关联、当前提取、来源许可修订、`research_text` 项目策略、实际模型和目的地与同一指纹核对。提交标记和准入判断同事务持锁提交。撤权先提交时模型请求为零；已按原许可提交的调用可完成，保留原回执。每个研究决定最多发起一次模型调用，格式无效直接失败，未知提交保留未知状态。成功的分析清单与 Turn 完成状态同事务保存。

`POST /projects/{p}/file-revisions/{r}/analysis-preview`：
`{source_extraction_id:UUID,expected_file_version:int>=1,category_set:ResearchKind[],target_results:[{result_id,base_revision_id}],
requested_text_model_id?:string}`；category_set不可重复，首期默认六类齐全；返回
`{preview_fingerprint,source_revision_id,source_extraction_id,input_versions,model_identity,source_use_summary,
max_model_calls:int>=0,missing_categories:ResearchKind[],blockers:code[],expires_at}`。
零模型调用；目标结果必须同project、kind匹配，不能按姓名隐式合并。调用范围取D3限额，不由客户端任意增大。

`POST /projects/{p}/file-revisions/{r}/analyses`：
`Command+{preview:AnalysisPreviewInput,preview_fingerprint}`，其中AnalysisPreviewInput为上面的完整预览输入；返回202
`ResearchAcceptance={master_run_id,flow_instance_id,turn_id,accepted_revision,read_url}`。
服务端按完整preview重算现有身份/许可/限额指纹，不假定能从hash还原参数或已有一张预览表。
该POST是用户明确接受固定研究操作计划，沿D3受限typed命令创建/Apply原Proposal决定并绑定原Agent Turn/Thread；
不接受客户端伪造actor或任意授权ID，不把媒体production_command_authorizations误用为文本研究授权。
它表示原Director受理，不表示Analysis已完成。受理命令在原Turn/Run唯一请求键和计划身份内去重，
重复请求查同一受理，不直接用尚未存在的research_analyses成功行作唯一去重保障。
授权、版本或外发阻断409/422且零调用；相同key已受理后即使当前版本变化也先回原受理事实。
暂停/停止/继续/核对走原目标控制接口，分析列表没有独立retry会再造一个调用Runtime。

`GET /projects/{p}/file-revisions/{r}/analyses`返回Page<AnalysisSummary>；
`GET /projects/{p}/analyses/{a}`返回`{id,file_revision_id,source_extraction_id,coverage,category_outcomes,
manifest_hash,completed_at,results:[{result_id,revision_id,kind,disposition:current|candidate}]}`，结果列表超过100时用
`GET …/analyses/{a}/results`分页，不截断而假称完整。Analysis只存在于成功发布清单后，等待/失败从受理的Flow读取。
六类outcome为findings/none/incomplete，none包含实际检查范围；没有结果不等于分析失败，也不能补造人物满足数量。
新Analysis.current指针不覆盖ResearchResult.current；再分析始终生成差异/新发现候选。

### 研究条目、用户修正与恢复

`ResearchKind=summary|person|place|event|timeline|cultural_clue`；`ResearchBody`严格复用DATA_MODEL的schema_version=1判别形状。
`CitationInput={source_fragment_id:UUID,file_revision_id:UUID,claim_key:string<=120,locator_override:SourceLocator|null,
quoted_text:string}`；服务核对同Extraction项目归属、claim存在、范围包含关系与逐字来源，不信任提交的来源描述。
`Verification=unverified|corroborated|user_asserted`；用户可自述，AI不能赋user_asserted；corroborated需真实多来源证据。

`ResearchResultRead={id,project_id,kind,version,archived_at,current_revision_id,current:RevisionSummary|null}`；
`RevisionSummary={id,number,origin,verification,content_hash,summary,created_at}`；
`ResearchRevisionRead=RevisionSummary+{result_id,body:ResearchBody,base_revision_id,restores_revision_id,accepts_revision_id,
applied_result_version,citations:CitationRead[]}`。CitationRead 从固定的 Fragment 和文件历史修订投影
`filename,file_version,extraction_schema_version,locator,source_available,extraction_method,limitations`。
locator_override 仅可缩小原片段的范围，保留页／段／表格身份。旧自定义标记不可信时展示原定位并提示复核。
私有原件由当前工作区和项目权限下载指定文件修订；解除关联后保留历史位置、引文和识别限制，关闭原件读取。
正文详情中的引用受前述总量上限限制。

| 方法/路径 | 输入 | 输出/语义 |
|---|---|---|
| GET /projects/{p}/research-results | kind?、q<=200、archived=false、view=current\|suggestions（默认current）、limit/cursor | Page<ResearchResultRead>；current排除无current对象，suggestions明确返回待采用新发现 |
| POST /projects/{p}/research-results | Command+{kind,body,verification,citations} | 201 ResearchMutationReceipt；用户手工新建，不伪造模型分析清单/Invocation |
| GET /projects/{p}/research-results/{r} | 无 | ResearchResultRead；读取失败不触发修复写入 |
| GET /projects/{p}/research-results/{r}/revisions | limit/cursor | Page<RevisionSummary>，包括未采用候选并标明origin/applied状态 |
| GET /projects/{p}/research-revisions/{v} | 无 | ResearchRevisionRead，只读不可变内容 |
| POST /projects/{p}/research-results/{r}/revisions | VersionedCommand+{base_revision_id:UUID|null,body,verification,citations} | 201 ResearchMutationReceipt；直接用户修正，不走Proposal |
| POST /projects/{p}/research-results/{r}/accept | VersionedCommand+{candidate_revision_id:UUID,base_revision_id:UUID|null} | 候选固定的base必须仍是current；新增origin=accept修订并推进current，不能改候选行 |
| POST /projects/{p}/research-results/{r}/restore | VersionedCommand+{restore_revision_id:UUID,base_revision_id:UUID|null} | 复制内容/引用为新origin=restore，不倒拨版本 |
| PATCH /projects/{p}/research-results/{r} | {expected_version:int>=1,archived:boolean} | ResearchResultRead；仅元数据CAS，无request_key，不删除修订/引用 |

旧候选不能借刷新或重新打开对照变成当前候选；应根据当前版本重新分析。采纳当前候选仍保留已有的人工年代判断及其引文，新正文保持待核实；改变年代请重新人工对照。恢复仅用已应用过的历史修订。

`ResearchMutationReceipt={result_id,revision_id,result_version,revision_number,origin,content_hash}`。
首次创建Result先内部version=1，再新增第1条修订并推进version=2，与D2指针触发器一致；响应版本不能假写成1。
用户保存要求base等于实际current，兼有expected_version；旧基线409保留客户端草稿。accept/restore同样必须对当前基线明确决定。
重放原request_key返回当时receipt，即使head已前进也不回当前版本冒充原决定。归档禁止新生成消费，历史读取仍受项目权限。
研究变化只发上下文失效/影响提示，不自动改Story、人物或正式镜头；这些写入仍由各领域用户门拥有。

研究讨论默认仍只附所选研究正文。较窄的原文对照先 POST
`/projects/{p}/director/research-excerpt-preview`，无写入、无模型调用。它只返回用户点选的
2–4 个完整原文块的全文、位置、内容哈希、实际接收方和预览指纹；至少来自两个当前项目原件版本，
全部跨度必须落在当前研究已经引用的原件片段，不自动包含相邻块。

随后显式向同一个普通项目Director会话发消息，可在原 `research_ref` 增加
`excerpts={passages:[{doc_id,revision_id,chunk_id,content_hash}],preview_fingerprint}`。
它只用于单次研究讨论。原项目研究、外部处理、文本用途和已登记目的地按发送前的实际状态同锁复核；
原件或解析版本、权限、策略、目的地变化要求重新预览。此模式不发送旧研究正文或此前对话，
不向模型开放工具、不启动制作、不把本次外发许可带到后续轮次。模型回复仍为待核实建议。

人物、地点的同名对照沿用普通研究修订保存。可选的私有
`identity_review={decision:different|unknown,evidence:[{revision_id,citation_id},{revision_id,citation_id}]}`
只允许人工在当前版本对照里写入；两份引文须属于本项目两个同类当前条目及两份不同的可读原件。
它是对这两份依据的判断，不是身份合并，也不提升既有正文的核验级别。固定引文随该判断留档，
不能用正文修正或模型候选静默替换；失效的旧引用保留版本、位置和状态，不回显已不可用的对照原文。
本判定及其专用引文不自动进入
导演原文选段，也不发布为共享知识或作为自动创作前提。

事件阶段的人工对照沿用同一研究修订入口。记录
`event_stage_review={decision:different|unknown,evidence:[{revision_id,citation_id},{revision_id,citation_id}]}`
时提交当前事件正文及 `time_review` 原值，`citations:[]`，其余修改先另存。服务从两个当前事件条目
校验固定引文和两份不同可读原件，另存两条 `event_stage` 引文，保留原正文、年代、日期引文及核验状态。
对照不指定新的日期，不合并事件；重新分析的候选、普通正文修正不替换已保存的对照。事件原件解除关联后，
历史读取保留原版本、定位和判定，已不可用的引文不回显原句。该私有判断和专用引文不送入导演模型正文，
也不能用作导演原文选段或替代当前研究用途及外发准入。

### 独立知识库与项目固定引用

`KnowledgeBody`使用D2安全形状：只允许KnowledgeEntry关联，不能序列化私有ResearchResult/Fragment ID。
`PublicSourceNote={label:string<=240,public_url?:https-url,locator_note?:string<=1000}`；只显示，不能触发服务器抓取。
`allowed_uses`仅取research/creation/library_reference/external_processing/export，空集合不表示无限允许；
发布带研究来源的知识时，声明的每项用途须在每份关联资料当前许可内。服务按研究修订、引文和分析清单查找文件；采纳或恢复取被复制的修订，基于原研究的修正保留其来源。缺声明、已撤权、原件已解除关联或用途不足时返回 422 `KNOWLEDGE_SOURCE_USE_RESTRICTED`。
保存草稿可保留尚未获准发布的来源。知识追加与撤回保留已有的私有溯源；旧版本漏复制映射时，服务从该条目截至所查版本的已记录映射复核。独立录入继续支持无来源。
`KnowledgeRevisionInput={title:string[1..240],body:KnowledgeBody,allowed_uses:string[],public_source_notes:PublicSourceNote[],
source_links?:[{project_id:UUID,research_revision_id:UUID}]}`，source_links最多20，写入前逐项目授权；
它仅用于私有溯源关系，不出现在公共读响应/事件。源项目锁按UUID排序取得，再核对来源与Entry，避免逆锁序。
owner操作内跨源项目处理采用受限领域装配：逐项通过真实Project→Workspace→Owner归属验证，
由服务端为明确source_link设置对应项目RLS上下文后读取/写私有映射，最终切回owner scope。
不能以共享知识可见推导源项目可见，不能取消RLS或用请求提供的owner直接设置GUC；所有源权限失败整项发布回滚。

`KnowledgeEntryRead={id,kind,version,publication_status:draft|published|withdrawn,current_revision_id,title,summary,
allowed_uses,updated_at,shared_content_state}`；updated_at由当前修订时间投影（不假设Entry已有该列）。
`KnowledgeRevisionRead={id,entry_id,number,title,body,allowed_uses,public_source_notes,content_hash,operation,
publication_status,result_entry_version,created_at,shared_content_state}`。两个读模型均使用同一共享校验。
`complete` 表示版本可完整展示；`filtered` 表示已省略私有或已撤回的关联、无效来源等字段；
`unavailable` 表示标题或正文未能通过校验，不安全的部分不展示。历史记录保留，content_hash 标识原固定版本。
公开来源 URL 只作显示，接受公开 HTTPS 文献地址及书目参数（如 page、isbn、year），拒绝签名参数和私有资源路径。
搜索条数和分页只计入可见正文或标题的匹配。新建或重新关联项目引用时，固定版本和当前版本都必须完整、已发布且允许该用途；
项目引用在新建、读取可用性与重连时按实际选定的用途复核固定版本与当前版本的来源。已有受限引用可解除。撤回时复制可共享内容，私有溯源映射仍按原项目隔离。

I4-03a已实施知识条目与发布（迁移0113）：`POST /knowledge/entries`（201 KnowledgeMutationReceipt）、
`GET /knowledge/entries`（kind/status/q/limit/offset，按认证owner跨Workspace）、`GET /knowledge/entries/{e}`、
`GET /knowledge/entries/{e}/revisions`、`POST /knowledge/entries/{e}/revisions`、
`POST /knowledge/entries/{e}/withdraw`。草稿→发布必须显式publish（published上save_draft 409
`KNOWLEDGE_PUBLISHED_REQUIRES_PUBLISH`）；同request_key+hash回原回执、异载荷409
`KNOWLEDGE_REQUEST_KEY_REUSED`；expected_version CAS 409 `KNOWLEDGE_STALE_VERSION`；撤回复制当前内容为
不可变withdraw修订并写withdrawn_at，不物理删除；source_links只接受同owner源项目的research revision
（异owner 422 `KNOWLEDGE_SOURCE_FORBIDDEN`），仅经原项目读取、不进入知识读响应。
检索使用`app.knowledge_search_text_v1`/`app.research_search_text_v1`投影与pg_trgm索引（触发器维护）。每次研究/知识决定同事务写一条`event_log`+`outbox_events`（`research.result.created|revised|accepted|restored|archived`、`research.analysis.published`、`knowledge.entry.drafted|published|withdrawn`、`knowledge.reference.attached|detached`），payload只含稳定身份/版本/哈希，不含片段正文、对象键或凭据；项目研究事件经既有outbox→SSE桥接，知识事件为owner范围、不广播到项目流。
I4-03b已实施项目固定引用：`GET /projects/{p}/knowledge-references`（active/limit/offset，返回`{id,project_id,knowledge_entry_id,knowledge_revision_id,allowed_use,version,detached_at,availability:published|restricted|withdrawn|unavailable}`）、`POST`（201新建/200同自然键重放；已detach的同键返回detached引用不自动重连；未发布/用途不允许409 `KNOWLEDGE_NOT_PUBLISHED|KNOWLEDGE_USE_NOT_ALLOWED`）、`PATCH …/{ref}`（`{expected_version,attached}` CAS detach/reattach，重连重验当前发布状态与用途，陈旧版本409 `KNOWLEDGE_REFERENCE_STALE_VERSION`）。引用固定revision，后续发布不移动已有引用；availability是读取投影而非第二状态。

| 方法/路径 | 输入/过滤 | 输出/约束 |
|---|---|---|
| GET /knowledge/entries | q<=200、kind?、status=published（默认）\|draft\|withdrawn、limit/cursor | Page<KnowledgeEntryRead>，认证owner全部Workspace；不接受owner参数 |
| POST /knowledge/entries | Command+KnowledgeRevisionInput+{kind,operation:save_draft\|publish} | 201 KnowledgeMutationReceipt；新Entry内部1→2，不建空published行 |
| GET /knowledge/entries/{e} | 无 | KnowledgeEntryRead，owner相同才可见 |
| GET /knowledge/entries/{e}/revisions | limit/cursor | Page<KnowledgeRevisionRead>，固定历史快照，不返回项目私有映射 |
| POST /knowledge/entries/{e}/revisions | VersionedCommand+KnowledgeRevisionInput+{operation:save_draft\|publish} | 新不可变修订；已published时save_draft拒绝409，不悄悄撤下正式版本 |
| POST /knowledge/entries/{e}/withdraw | VersionedCommand | 复制当前正文成withdraw修订，阻止新引用；不删除现有引用和历史 |
| GET /projects/{p}/knowledge-references | active=true、limit/cursor | 固定引用及最新可用性（published/withdrawn/restricted/unavailable），无私有来源 |
| POST /projects/{p}/knowledge-references | {knowledge_entry_id,knowledge_revision_id,allowed_use} | 201/重放200 ReferenceRead，按自然唯一键project+revision+use去重；校验当前允许新引用 |
| PATCH /projects/{p}/knowledge-references/{ref} | {expected_version:int>=1,attached:boolean} | ReferenceRead；CAS解除/重新关联，重新关联重验Entry状态与权限；不修改固定revision |

`KnowledgeMutationReceipt={entry_id,revision_id,result_entry_version,publication_status,content_hash}`；
`ReferenceRead={id,project_id,knowledge_entry_id,knowledge_revision_id,allowed_use,version,detached_at,availability}`。
重复POST遇已detach的同一自然键返回当前detached引用，不偷偷重新关联；用户必须显式PATCH attached=true。
引用固定已发布revision可为旧版本，但当前Entry已withdrawn或该用途被撤销则不能新引用/新生产；
新publish不自动推进项目引用。修改已发布知识的草稿只在编辑器保留，publish才生成新的正式快照。
独立录入无source_links合法，不能伪造“来自研究”证据。发布来源研究的正文由用户明确选择且通过安全形状校验，
同owner不能作为跳过私有源项目权限的理由。所有知识操作与owner事件同事务，不建立假project获得事件。

### 事件、SSE与通知恢复（本领域）

沿既有EventLog/Outbox及D4显式scope_kind，不新增Outbox或WebSocket事实源。事件仅携带引用与变更种类，正文通过授权GET读取。

| event_type | scope | payload必需字段 |
|---|---|---|
| project.source.changed | project | project_id,file_id,file_version,file_revision_id,change:uploaded\|revised\|detached |
| project.source.extracted | project | project_id,file_id,file_revision_id,extraction_id,extraction_schema_version |
| project.research.analysis_published | project | project_id,file_revision_id,analysis_id,manifest_hash,has_incomplete:boolean |
| project.research.result_changed | project | project_id,result_id,result_version,revision_id:UUID\|null,change:created\|edited\|accepted\|restored\|archived\|unarchived |
| owner.knowledge.changed | owner | entry_id,entry_version,revision_id,change:save_draft\|publish\|withdraw |
| project.knowledge_reference.changed | project | project_id,reference_id,version,change:attached\|detached |

`GET /events/stream`保留当前Workspace生产事件；目标增加显式query `scope=workspace|owner`默认workspace。
owner由认证身份确定，不接受owner ID；scope切换必须新连接和各自Last-Event-ID，不使用None作为全局通配。
只读同owner其他Workspace知识通知不意味着订阅其私有project事件。事件包沿当前SSE envelope外形，
wire仍是`id/event/data`：id使用持久EventLog.event_id，event为上表event_type，data含schema_version=1、scope和payload；
同一事件重复投递保持id，不沿当前SseHub.publish每次新uuid4的行为丢失去重身份。控制帧resync有独立非业务ID，
不能被当成业务版本。无需全系统业务排序，客户端只对同对象按version去旧。
当前内存SseHub重连窗口不构成永久日志。窗口内按scope过滤重放；Last-Event-ID未知/窗口外/不属该scope，
统一发`stream.resync_required`（不暴露其它scope细节）后继续当前订阅。客户端显式GET当前页及活动任务，
不得为了补通知重新POST任何用户动作。项目解除关联、知识撤回即时约束HTTP和发送准入，不等待SSE到达。
首次发布、重复投递、重连、停止事件桥、重启服务、乱序到达都不得产生第二份研究/自动采用/重复外发。

### D7本切片行为检查矩阵（待工程实施）

| ID | 必须证明的行为 | 证据层/未来阶段 |
|---|---|---|
| API-R01 | 同key/hash重放原修订；同key异内容409；head前进后仍读原回执 | Unit + PG + API，I4 |
| API-R02 | 0/1-based历史定位不混用，超范围引用/伪造引文/跨项目关系拒绝 | Parser + PG/API，I1/I4 |
| API-R03 | 上传、解析、研究独立状态；无授权/未知调用重试零发送 | API + Worker请求计数，I1/I3/I4 |
| API-R04 | 六类none/incomplete/新发现与current区别；再分析不覆盖用户修正 | Unit/PG/浏览器，I4 |
| API-R05 | accept/restore新增revision、CAS竞争只有一方成功、事件同事务 | 真实PG并发/API，I4 |
| API-K01 | owner跨Workspace检索；异owner拒绝；公共DTO/事件无私有源字段 | PG/RLS/API/SSE，I4/I10 |
| API-K02 | publish/withdraw幂等回执；旧引用固定；撤回与新引用/发送竞态串行 | PG/API/出网计数，I3/I4 |
| API-K03 | 同自然键重放不重新关联；解除后显式reattach重验权限 | PG/API/浏览器，I4 |
| API-E01 | scope过滤/未知cursor统一恢复、乱序/重复通知只触发读取 | SSE/Redis+浏览器，I4/I10 |
| API-P01 | 三作品类型/并发分集/旧NULL类型显式确认，禁止隐式删除 | PG/API/浏览器，I1/I7 |

所有新增公开路由必须同时生成OpenAPI并更新前端generated引用；具体测试文件、容器命令与故障fixture在D7测试批次落实。
本节当前只完成设计，不是已部署API或测试PASS。

## Director、持续目标与业务流程

状态边、锁序、epoch、checkpoint和执行限额唯一归DIRECTOR_RUNTIME D3；数据字段归DATA_MODEL。
本节规定对外请求/读投影，不再定义第二套状态机。**已实施**：202受理、`director.turn.accepted`
Outbox、worker领取（epoch/lease fencing）、200原受理重放、GET受理+Turn摘要、两stop路由与
create_goal同事务建Run。**尚待完整实施**：`ui_context` 的其余引用类型、`media_parts`与视觉合同、Flow/步骤读投影、
cancel对远端任务的核对；这些不得据本节设计宣称完成。

### 消息、上下文与持续目标建立

保留`POST /projects/{p}/director/threads`的project/scene/shot三种scope和同scope复用语义。
分集、研究、知识和候选选择通过下面ui_context表达，不只改Thread CHECK便宣称支持新scope。

`POST /projects/{p}/director/threads/{t}/messages` 使用 `AgentRequest`。`content` 长度为 1 至 16000，`request_key` 长度为 1 至 160。
`expected_versions` 最多 100 项，`skill_ids` 最多 20 项且须为当前可用子集，`limits` 可收紧服务上限。
`intent` 默认为 `conversation`，支持 `create_goal`、`continue_goal`、`supplement`、`revise_goal` 和 `director`。
`continue_goal` 与 `revise_goal` 需绑定同项目、同线程的 `master_run_id`。`revise_goal` 还需当前 `expected_run_revision`，替换已生效计划前须暂停目标。
`continue_goal` 可带 `purpose=discussion` 继续讨论暂停目标。`supplement` 需原 `predecessor_turn_id`。普通对话不创建 Run。
`director` 用于项目主对话的普通文本发送，可选带同项目、同线程的 `master_run_id` 与 `expected_run_revision` 作为讨论对象。
没有选定对象时仅冻结明确唯一的现有制作方案。普通问题、讨论和进度查询不建立或暂停 Run；
只有在校验通过的结构化提案与其回执写入时，才原子地建立新目标或提交同目标的待确认修订。
运行中改稿复用既有暂停回执；若提案失败，暂停也回滚。方案确认、来源与外发权限保持原有硬门。
（intent 与 create_goal 已实施。项目工作台已支持 ui_context 的 shot、scene、asset、artifact 引用、同项目分集校验以及历史消息的 context 回读；工作台已接入项目私有 Artifact 的图片及 MP4 抽帧；文件修订的视觉片段与项目固定引用的公共画面已接入。）
`ui_context={episode_id?:UUID,selected_refs:ContextRef[]}`，最多20；ContextRef判别类型为
`file_revision|source_fragment|research_revision|knowledge_reference|asset|asset_version|public_asset_link|scene|shot|artifact|proposal`，每项仅`kind,id`，
请求不接受URL/正文替代引用、actor、owner、scope升级、授权对象或业务状态。
服务验证所有对象归属、版本与来源资格，投影到原Turn输入快照；即使用户自己提供ID也不扩权。
消息保存其输入context快照，关联assistant结果继承所属Turn上下文；UI切分集只筛选，不重写旧消息范围。

AgentRequest另增`media_parts:SourceMediaInput[]`默认[]、最多4，仅user输入允许；现有文本body仍在content。
SourceMediaInput判别联合：`{kind:"file",file_revision_id,source_fragment_id,expected_content_hash,transform?}`、
`{kind:"artifact",artifact_id,expected_content_hash,transform?}`或
`{kind:"public_asset",public_asset_link_id,publication_item_id,expected_content_hash,transform?}`。
transform仅`{crop?:[x0,y0,x1,y1],frame_time_ms?:int>=0,max_edge?:int[1..1024]}`，归一化crop及frame范围必须落在实际来源内。
所有id/hash由服务复核，私有来源同项目、公共来源走窄资格；不接受URL/object_key/data URI/本地路径/MIME自报。
仅chat_tools_vision_v1且当前模型确实支持图像输入时接纳非空parts；不支持返回422且零模型发送，不能丢图后继续回答。
先事务外有界处理，发送前再核对源版本/变换hash/许可；处理后累计<=4MiB且不超过模型更小限制，文本预算仍独立。
工作台当前以 `GET /projects/{p}/artifacts/{a}/vision-preview?expected_content_hash=…` 预览本次处理的 PNG。
视频传 `frame_time_ms`；可选 `max_edge` 与四次 `crop` 查询项采用同一变换合同。接口核对项目归属、原件哈希及解码结果，
不创建 Turn 或模型请求。项目对话历史按 Turn 返回 `media_parts` 中的源标识和变换，调用回执保存实际发送 PNG 的哈希及字节数。
固定公共素材从项目链接的内容 HEAD 读取强 ETag（原件 SHA-256），随后通过
`GET /projects/{p}/public-asset-links/{link}/items/{item}/vision-preview` 获取变换后的 PNG。
预览要求当前素材库许可。正式发送还需每项直接及上游来源的外部处理许可。受理冻结链接、发布与来源许可修订指纹；
Worker 在解码前和登记模型调用前复核。解除链接、来源修订变化或项目外发策略变化都会阻断旧请求。
资料片段预览为 `GET /projects/{p}/file-revisions/{r}/fragments/{f}/vision-preview`，查询参数与项目画面预览相同。
`expected_content_hash` 校验原件字节。服务端限定当前关联、当前修订与解析 attempt、不可变片段 ID，使用解析记录中的 PDF 页、图像帧或视频取样时间。
OCR 只渲染指定行的像素区域；用户裁切在此区域内继续进行。资料页「来源与使用许可」通过现有 GET/PUT source-use 明确保存用途与依据。
原始视频只能按已支持的本地采样步骤选固定帧，不将任意视频流塞入图像profile。原件不修改；精确证据入Invocation快照，
公开Message只回安全媒体引用和处理摘要，不在日志/SSE重复base64。

`expected_versions` 允许 `project`、`episode`、`scene`、`shot` 和 `asset`，
每项`<kind>:<UUID>`→整数>=1；immutable revision以selected_refs精确ID绑定，不强制伪造可变version。
知识发布head/源限制/模型配置等服务端实际读取依赖仍加入冻结上下文，不能只检查客户端列出的版本。

新请求返回202 `AgentAcceptance={thread_id,turn_id,user_message_id,master_run_id:UUID|null,
status:"queued",accepted_revision:int,read_url:string,request_key}`。
**已实施**（I2b-01）：受理返回202；同键同输入返回200原`AgentAcceptance`；同键异输入409
`AGENT_REQUEST_KEY_REUSED`；`GET /threads/{t}/requests`返回`AgentRequestState={acceptance,turn}`。
在短事务保存Message、queued Turn及Outbox；create_goal同时建立唯一来源Run，
固定研究操作同样使用合法origin Turn/Thread但不伪造LLM调用。普通聊天无Run、无Flow。
模型/工具执行交给既有worker-director与统一控制；HTTP断开不撤销已受理工作，不允许内存background task。
同key同规范化请求重放200原AgentAcceptance（原受理事实不随完成改写）；同key异输入409。
请求hash冻结在原Turn输入快照（`request_summary.request`/`input_hash`）。不提供多版本规范化适配；原请求键只核对其冻结的原始请求，不能解释为新版本请求或重放外部操作。
受理失败且未写入返回错误并标request_accepted=false；状态不确定先查既有requests读取入口，不换key重新发。
原`GET /threads/{t}/requests?request_key=…`保留并返回该受理与当前Turn摘要，404只表示当前权限下未找到，
客户端不能据一次超时/404自动重做可能已计费请求。checkpoint/队列暂不可用时仍可读已持久回执。

`GET /threads/{t}`沿limit/offset分页，MessageRead扩展`context:{episode_id?,selected_refs}`和
`result_refs:[{kind:story_proposal|asset_version|artifact|research_revision|execution_receipt,id,display_name}]`。
id分别对应DirectorProposal、AssetVersion、Artifact、ResearchRevision；execution_receipt的id使用原NodeRun.id，
不虚构一张ExecutionReceipt实体表。display_name为服务端安全投影，不从模型任意HTML直接渲染。
result_refs只投影实际工具/业务回执，不能将模型文本中的路径当成生成文件；同ID同时用于聊天卡和中央展示。
引用不可见/不可用返回该项availability，不带媒体字节/签名URL；受控下载仍经原Artifact路由。
Thread读取不执行摘要生成。模型请求失败保留user消息与失败Turn，不伪造assistant成果。

### MasterRun与计划读取/控制

I2a-01已实施：`director_master_runs`/`_plans`/`_control_receipts`三表与Turn绑定；目标只能由
真实线程内Agent Turn建立（`MasterRunService.create_for_origin_turn`，普通问答不建Run），
计划为不可变快照并按`(run,plan_hash)`去重、按decision_basis核验，确认走typed
`director.master_run_plan_apply`（CAS revision/epoch，写current指针并使epoch+revision前移）；
控制提供pause/resume/cancel与归档CAS，回执按`(run,expected_revision,operation)`幂等、
异载荷409。**已实施（服务层）**：计划Apply同事务处置旧流程并创建新流程实例；
`progress`与`unresolved_external_count`由原Flow/Step/Attempt事实计算。目标、计划、流程、步骤、尝试已有项目内只读 HTTP 入口。
显式 pause/resume/cancel 和终态归档已接 HTTP。cancel 的远端处置核对仍待完成。
create_goal 在 202 受理事务内建立来源 Run，普通问答保持原有行为。

没有独立可任意提交origin_turn_id的Run创建端点；建立只沿上面的create_goal或固定用户操作受理。
服务不能把普通问答自动升级为持续目标。计划生成先形成typed Proposal；完整制作计划确认只授权其中明确列出的业务范围，未列出的动作不获授权。

`RunRead` 的精确字段与可空性以生成 OpenAPI 为准。进度来自原 Flow/Step/Attempt/NodeRun 事实，缓存不得独立授权。
`available_actions` 按实际状态及当前计划资格返回 pause/resume/cancel/replan/retry 等可用操作；退役影视计划不提供修改或恢复入口。
目标UI使用中文状态和等待原因，不展示Harness/LangGraph术语，诊断身份按需展开。

| 方法/路径（/projects/{p}/director下） | 输入 | 输出/限制 |
|---|---|---|
| GET /master-runs | status?、include_archived=false、limit/offset | RunPage |
| GET /master-runs/{r} | 无 | RunRead，只读。`last_verification` 返回核对来源、结果及逐项检查 |
| GET /master-runs/{r}/plans | limit/offset | PlanRead列表，读取实际计划身份 |
| GET /master-runs/{r}/plans/{plan} | 无 | PlanRead，含当前完整制作预览及输入失效原因 |
| POST /master-runs/{r}/plans/complete-film | `expected_run_revision`、`film`、`base?`；或 `expected_run_revision`、精确 `base`、`model_choice={episode_number,generation_key,requested_binding_id}` | 返回待确认 `PlanRead`；单生成项改选仅适用于未开始的图片或视频，仍须确认新方案。已提交、未知、已完成或相关后续已执行的生成项不得切换，不修改项目默认模型或调用上限 |
| POST /master-runs/{r}/retry-step | expected_revision、instance_id、step_key | RunRead，只重试符合当前状态的指定步骤 |
| POST /master-runs/{r}/pause | {expected_revision:int>=1,reason?:string<=1000} | ControlReceipt，停止新推进并封锁旧epoch，已发远端任务仍需核对 |
| POST /master-runs/{r}/resume | 同上 | 重新核对当前计划/授权，未知任务不重新Create |
| POST /master-runs/{r}/cancel | 同上 | 持久取消意图，cancelled不表示远端已取消或成功产物被删除 |
| PATCH /master-runs/{r} | {expected_revision:int>=1,archived:boolean} | 仅终态归档元数据CAS，无request_key回执，不删除任务/产物 |

`ControlReceipt={master_run_id,operation,expected_revision,result_revision,status,desired_state,control_epoch,
unresolved_external_count,reason}`。
键为DATA_MODEL已有`(run,expected_revision,operation)`，不是新request_key列；同键同hash先返回原result_data，
即使当前已终态也允许读取本人的既有回执。异hash409；新控制命令在非法状态409且无写入。
成功无变化命令仍按D3保留回执与revision增量。终态没有新的恢复或重启操作。

`PlanRead` 返回真实计划身份、原提案项状态、完整制作预览和可选局部修改投影，精确结构由生成 OpenAPI 定义。
局部改稿显式更换同一场景素材的正式版本时，`film_revision.scene_version_impacts` 可列出经确认计划、实际生成及片段选用回执证实使用旧版图的片段与待核对集。
只按精确素材和版本身份核对；同名、提示词或缺失回执不证明依赖，也不触发其他集重做。原角色版本字段不变。
flows是服务注册定义的业务步骤投影；definition_key/version与输入hash只读，UI按业务任务名称呈现。
limits仅模型/工具/步骤/时间/并发/生产次数，不新增金额预算。
新计划通过既有 `POST …/director/proposals/{proposal}/apply` 决定。`PartialApplyInput` 提供 `decisions` 和默认 `false` 的布尔值 `continue_after_apply`。
计划对应一个 typed `director.master_run_plan_apply` 项，其冻结参数绑定 Run revision、epoch、Plan hash 及旧流程处置。
`continue_after_apply=true` 只允许单独接受暂停目标的当前完整成片替换项。单独确认保持暂停，同时确认并继续则在同一次决定中恢复推进。
原决定重放读取相同回执。已接受项的继续选项变化返回 `PLAN_APPLY_CHOICE_CONFLICT`，既有结果和运行身份保持。
decision_basis严格取DATA_MODEL的真实观察版本并入hash；创建候选不先改变该Run业务revision。
控制变化后需要新候选时重验全部依据，不通过更换expected_revision在原Plan上“修好”过期确认。
技术交付目标拟定替换计划时，可保留已确认范围，或沿用当前计划的交付方式按项目最新安排重算范围。
服务冻结新的作品与分集依据，列出既有未完成流程的处置，确认时重新校验依据和计划身份。
显式采用更新目标文字和有效计划。`PartialApplyResult` 返回 `accepted`、`rejected` 和 `failed`。
失败项不写目标事实，成功项的实际回执可单独重读。客户端应逐项读取结果。
查看/展开/选择候选、Director聊天中的“看起来不错”不触发此正式Apply。

**完整制作方案**。项目对话明确建立或修改目标后，计划工具接受完整 complete_film 或精确基线的 typed revision，严格二选一。局部修改由服务端保全其余内容并重新校验完整方案，不能通过 JSONPatch、隐式增删或重命名绕过范围。只读工具可按冻结版本和范围分页取故事片段、镜头、剪辑片段及生成项，旧游标和失效来源拒绝。方案按集列出故事、素材、每项生成与前驱、剪辑内容、选用规则及输出。新增供应商调用受实际确认的方案上限约束，跟进讨论使用显式单轮权限。

已另行定版的画面可通过项目对话的 `shot_get.film_reuse` 读取。当前正式视频或关键帧可将其 `source` 精确用于同一集的视觉片段，无需创建素材卡或重新生成。方案冻结该集、镜头版本、选中产物及哈希、人工审看决定和来源用途版本。确认、保存及本机渲染重新核对，来源撤权、换版或跨集拒绝，不自动选替代画面、不隐式带入音轨，也不改既有剪辑覆盖保护。

对于已存在分集剪辑但用户希望另建独立版本的情况，项目对话中的 `episode_get.film_edits` 返回本集剪辑名称与
`basis={edit_session_id,timeline_version,timeline_hash}`。仅在明确选择保留原剪辑并制作新剪辑时，完整方案或
`saved_film` 的相应集携带 `fork_edit_from` 精确绑定原版，预览、确认、Save、Export 前重新核对范围和原版；
不默认选择、不覆盖原 EditSession/Export、不将原剪辑未知历史回执作为新计划权限。新会话只采用本次明确列出的媒体、
字幕、声音及时长，并不声称原样导入旧剪辑、原声或转场。没有明确选择已有剪辑版本时，本集的覆盖保护不变。

已采用对象的修改在完整方案中使用 `story_updates`，或在局部修订中使用带 `episode_number` 和 `update` 的 `update_formal_story`。
每项 `before` 绑定分集、必要的父场景或镜头、版本与 `text_hash`，`after` 给出同类对象的拟保存文本。预览显示实际前值，采纳阶段只更新原有对象。
实际 Apply 和 Save 完成后，后续步骤使用回执中的真实版本与内容 hash。只读预览、冲突和拒绝保持正式状态原样。

用户确认实际计划提案项后，受控 BusinessFlow 按真实领域回执推进剧本采用、每项生成和选用、每集保存与导出。跨步骤使用已提交的前驱回执，包括替换计划明确保留的原计划事实。执行时重新核对输入、许可、计划和控制代次。没有预先存在的镜头时，方案绑定草稿位置，实际采用后才解析真实 ID。

同镜图生视频明确引用该计划已采用的关键帧。预览展示角色、接收模型和最多一张图片，实际编译指纹在素材存在后形成；引用变化会阻止后续提交。用户修改通过当前对话提出差异方案，由同一确认入口采用。旧的仅核验制作模式、旧方案替换 POST、普通制作或导出请求挂接旧计划的字段已经退役。

### Flow、步骤与尝试的读投影

`GET /master-runs/{r}/business-flows`返回Page<BusinessFlowRead>；
`GET /business-flows/{f}`返回单个，`GET …/{f}/steps`和`GET …/steps/{s}/attempts`分别分页。
这些路径均仍在`/projects/{p}/director`下；I6a已实施只读投影（列表/单实例/步骤/attempt，逐层核验，非终态计数来自原行）。
`BusinessFlowRead={id,master_run_id,plan_id,plan_revision,definition_key,definition_version,revision,status,
scope:{type:project|scene|shot,entity_id},wait_reason,terminal_reason,created_at,finished_at}`。
`BusinessStepRead={id,instance_id,step_key,revision,status,required,dependencies:string[],wait_reason,
completion:{rule_id,satisfied,evidence_refs},result_refs:PublicResultRef[]}`。
`StepAttemptRead={id,step_id,attempt_no,revision,status,action_kind,node_run_id:UUID|null,
receipt:ExecutionReceipt|null,result_refs:PublicResultRef[],unresolved_external:boolean,error_code:string|null}`。
ExecutionReceipt使用现有node_run_id/graph_id/graph_version_id/status/plan_fingerprint五字段；一个attempt不返回NodeRun集合。
不公开input_snapshot、工具参数、原始响应或内部command_key。PublicResultRef是上文受权限限制的业务引用，不是任意URL。
Attempt状态不是可写API；不提供PATCH status、force-success、清unknown或手动释放槽的入口。
新attempt、retain/supersede/cancel均由已确认计划/合法恢复策略推进；用户只能提交明确决定并核对原事实。

### Turn控制切换与稳定恢复

现有runtime/turns读取/resume/decide/stop与agent/turns/{id}/stop事实分别保留。
新v2 Agent与固定图都由RuntimeControl控制，主前端调用现有`/director/runtime/turns/{id}/stop`，
旧 Agent 的 stop 和过期收口按冻结身份区分租约。新的 Agent 轮次由业务控制行绑定 Python 循环。
旧轮次排空和回归前不删除旧Turn租约或偷偷把旧checkpoint改成新格式；不恢复已退役的泛化stop路径。
读DTO提供`control_protocol:legacy_agent|runtime`及可操作动作，客户端依服务事实选择入口，不按Turn.status猜路由。
Workflow resume 核对持久等待、原信号和修订。模型、冻结范围与已终止的轮次按原身份处理。
超时、断网、未知提交先GET原requests/Turn/Operation；HTTP重连不新增模型或工具调用。
停止只阻断未准入新副作用，迟到结果按原身份补证据；用户可从保留的成功产物继续人工创作，
Director停用不夺走Production/Review/Editing的独立入口。

### 事件与负向验证

同事务project事件新增`director.master_run.changed`（run_id/revision/status/desired_state/control_epoch）、
`director.master_run.plan_proposed`（run_id/plan_id/plan_revision/decision_ref）、
`director.master_run.plan_applied`（run_id/plan_id/plan_revision/applied_run_revision/control_epoch）、
`director.business_flow.changed`（run_id/instance_id/revision/status）、
`director.business_step.changed`（instance_id/step_id/revision/status）、
`director.message.created`（thread_id/message_id/turn_id/episode_id|null）、
`director.turn.changed`（turn_id/revision/status）。不带聊天正文/上下文原件/工具输入；事件只使对应GET失效。
尝试状态通过Step和Turn查询，不复制NodeRun状态成另一可写事件事实；生产完成仍用原production事件和实际回执核验。

API-D01：消息重放先于队列/checkpoint检查、断开后202原受理可恢复、普通问答无Run；
API-D02：create_goal双提交只有一Run，来源Thread/actor/项目不可伪造；
API-D03：各控制命令CAS/原回执/非法边/verify未满足、epoch失效和unknown槽保护；
API-D04：计划Apply过期拒绝、retain清单完整、停机/暂停不覆盖已成功事实；
API-D05：分集上下文和result_refs权限、聊天卡与中央同ID、恶意模型伪引用不被序列化为成果；
API-D06：legacy/new控制路由按冻结state版本、所有旧入口消费者完成迁移再清退。
以上需Unit、受限PG并发、Worker故障和浏览器验证；当前仅设计，不是现有异步能力已实现。

## 机构版API合同：公共资产、用途限制与外发（I5-01a已实施公共库与固定链接，其余待实施）

采用由 assets API、AssetVersionService 和 AssetFromArtifactService 经同一事务写入。
引用令牌沿既有同项目生产链。网络目的地守卫和项目内容授权分别核验。
目标须完整更新领域读取/资格端口和所有引用消费者，不能仅加公共库页面或放宽 project_id 过滤。

### 采用与项目变体的唯一写入口

继续复用以下原资产路径，不另建`public-assets/create-from-url`或“公共生成”运行链。

| 路径 | 目标请求 | 回执/行为 |
|---|---|---|
| GET /projects/{p}/assets/adoption-eligibility | `artifact_id` 与 `asset_version_id` 二选一 | 返回生成成员的媒体类型、引用角色、可用性及资格指纹。场景候选已有正式版本时可返回 `scene_version_impact`；这只读当前项目的已证/待核对使用，不改变采用资格、资格指纹或影片 |
| POST /projects/{p}/assets/from-artifact | 原 Asset body 加 `public_display?`、`eligibility_fingerprint?` 与成对可选的 `target_asset_id`、`expected_asset_version`，Idempotency-Key 必填 1 至 160 字符 | 201／重放 200 AssetAdoptionReceipt。新建素材或在既有素材上新建版本，采用及符合条件的公共登记同事务 |
| POST /projects/{p}/assets/{a}/versions/{v}/promote | `{request_key,expected_asset_version:int>=1,public_display?,eligibility_fingerprint?}` | AssetAdoptionReceipt。先读原采用回执，再核对候选状态与 CAS |
| POST /projects/{p}/assets/{a}/versions | 原候选body+`{request_key,expected_asset_version,base_public_asset_link_id?:UUID}` | CandidateReceipt；生成本地版本，不自动采用/公共发布 |
| POST /projects/{p}/assets | 原创建body+`{request_key,base_public_asset_link_id?:UUID}` | AssetCreateReceipt；新建项目变体时引用固定公共链接，保持本项目Asset所有权 |

`PublicDisplay={name:string[1..160],description:string<=2000,style_labels:string[]<=20}`，各label<=80，
拒绝额外字段。媒体类型、成员和可用性由服务派生。AI 生成版本采用时须提交安全展示内容和此次资格预览指纹。
成员或可用性变化后返回 409 `ASSET_ADOPTION_ELIGIBILITY_CHANGED`。同键同决定重放原回执。
公共展示只取用户确认的安全字段。私有上传/手工元数据版本不要求 PublicDisplay，
也不能通过提供它把私有原件伪装成公共生成资产。仍按生成来源与真实Reference核验是否可发布。

`AssetAdoptionReceipt={asset_id,asset_version_id,accepted_asset_revision,publication_id:UUID|null}`；
`CandidateReceipt={asset_id,asset_version_id,version_number,created_asset_revision}`；
`AssetCreateReceipt={asset_id,initial_asset_version_id:UUID|null,created_asset_revision}`。
回执为当时固定身份，当前名称、current指针、资格必须GET，不以当前对象冒充旧回执。
采用事实唯一保存在AssetVersion（D7对D5候选的修订）；Publication仅通过源版本读取，
私有/手工版本采用的publication_id为null，生成版本受限时仍有库记录但不开放bytes。
同key同hash重放原回执；同key异载荷409。已采用版本使用新key再次promote返回409 `ASSET_VERSION_ALREADY_ADOPTED`
及可读原回执身份，不重新切换current，不把未登记的新key冒称已获得独立幂等回执。
首次from-artifact创建key继续归Asset，采用key由服务确定派生；客户端不需发第二个采用请求。

candidate创建的request_key/hash归AssetVersion；新Asset/变体的创建键归Asset。相同名称/种类冲突仍409，不悄悄合并。
expected_asset_version指Asset行version，不是AssetVersion.version_number。候选创建与采用均按合同推进Asset版本，
响应丢失可按原键读回，不能以新键重复产生候选。历史无key的旧版本只读，不补造过去用户授权。

base_public_asset_link_id仅可取当前项目未解除且用途允许的链接，源publication固定，创建版本填D2的两个base字段。
仅改设定/光线等元数据不复制源Artifact，不建跨项目本地Reference，不自动进入公共库。
实际新生成媒体仍沿原生产链取得本地Artifact，用户采用后再形成新公共版本，继承实际来源限制。
原version reject沿原入口拒绝候选，不删除产物；新增expected_asset_version CAS并以GET恢复冲突。
Shot Formal、人工Review、Editing Save和Export仍是独立决定，任何上述资产采用都不替它们授权。

### 公共浏览与固定项目引用

`PublicAssetRead={id,kind,safe_name,safe_description,safe_metadata:{style_labels:string[]},publication_hash,
revision,status:available|restricted|withdrawn,availability:{usable:boolean,reason_codes:string[]},
items:[PublicItemSummary],created_at}`。
`PublicItemSummary={id,media_kind,role,mime_type,width?:int,height?:int,duration_ms?:int,preview_available:boolean}`。
只读字段来自真实媒体观察；未知为null，不伪造尺寸/时长。跨项目DTO不带source_project_id/source_asset_id、
source_reference_id、原Artifact object_key、私有研究ID、Prompt或原件文件名。
公共列表可以标受限，但没有受限媒体URL/预览；status只是资格投影，当前限制仍实时检查。

| 方法/路径 | 请求 | 输出/权限 |
|---|---|---|
| GET /public-assets | q<=200、kind?、status?、limit/cursor | Page<PublicAssetRead摘要>；认证owner全部Workspace，仅安全卡片，不拉全部媒体 |
| GET /public-assets/{pub} | 无 | PublicAssetRead；应用层 Owner 授权，成员超过100单独分页，items_next_cursor显式返回 |
| GET /public-assets/{pub}/items | limit/cursor | Page<PublicItemSummary> |
| GET/HEAD /public-assets/{pub}/items/{item}/content | 合法单Range可选 | owner预览窄读取；实时资格不满足统一404；不返回原存储/Provider URL |
| GET /projects/{p}/public-asset-links | active=true、limit/cursor | Page<ProjectPublicLinkRead> |
| POST /projects/{p}/public-asset-links | `{request_key,publication_id,local_label:string<=160}` | 201/原key重放200 LinkCreationReceipt；固定publication版本，不生成副本 |
| PATCH /projects/{p}/public-asset-links/{link} | `{expected_version:int>=1,local_label?:string<=160,attached?:boolean}` | ProjectPublicLinkRead；CAS，重新关联须重验当前资格 |
| PATCH /public-assets/{pub} | `{expected_revision:int>=1,withdrawn:boolean}` | PublicAssetRead；只撤回/恢复资格，恢复重验来源，不修改发布内容 |

`ProjectPublicLinkRead={id,project_id,publication_id,local_label,version,detached_at,publication:PublicAssetRead摘要,
availability}`；`LinkCreationReceipt={link_id,publication_id,created_version:1}`。
Link原request_key/hash不可变；PATCH改label后重放旧创建只返回创建回执，不能回写旧label或重新attached。
同project/publication已存在而使用其他key创建返回409及现有link_id；已detach须显式PATCH，不用POST暗中恢复。
Link解除关联返回依赖变体数量/安全摘要，保留旧行与固定版本，不连带删除他项目内容。
来源项目归档本身不撤销公共资格，来源许可明确撤销才阻断新使用；原件不可用与派生使用限制分别显示。
已有固定引用不会跟随新发布版本，更新需用户明确另建新链接并修改所需引用。

I5-01c已实施from-artifact采用回执：`POST /projects/{p}/assets/from-artifact`新增可选`public_display`
（name[1..160]/description<=2000/style_labels<=20），201新建、同`Idempotency-Key`重放200，返回
`AssetAdoptionReceipt={asset_id,asset_version_id,accepted_asset_revision,publication_id|null}`；
提供`public_display`时同一事务内创建公共发布（仅formal版本、至少一个真实媒体引用），
私有/手工版本publication_id为null；同key异载荷仍409 `ASSET_CREATION_REQUEST_REUSED`。
候选创建、版本采用和提升分别以各自的业务回执判断。

I5-01a已实施（迁移0114）：`GET /public-assets`（q/kind/status/limit/offset，owner跨Workspace）、
`GET /public-assets/{pub}`、`GET /public-assets/{pub}/items`、`PATCH /public-assets/{pub}`
（expected_revision CAS 撤回/恢复，恢复重验源版本formal）、`GET/POST /projects/{p}/public-asset-links`、
`PATCH /projects/{p}/public-asset-links/{link}`（expected_version CAS label/detach/reattach，重连重验资格）。
`PublicAssetService.publish(asset_version, PublicDisplay)` 只为具有可追溯生成成员的正式版本创建登记。
服务根据已确认的安全名称、说明、标签与生成媒体引用生成 `publication_hash`。
跨项目读模型仅返回安全展示、状态和成员等库内字段。可用性在每次读取时按源版本状态重新核对。
同项目同登记的自然键唯一。异键冲突返回 409 `PUBLIC_LINK_EXISTS`，同键重放返回原链接。
I5-01b已实施owner_preview内容流：`GET/HEAD /public-assets/{pub}/items/{item}/content`按owner+publication+item
窄读，publication不可用/源版本非formal/artifact非available统一404；返回`Accept-Ranges: bytes`、
`X-Content-Type-Options: nosniff`、`Cache-Control: private, no-store`；单Range合法返回206+`Content-Range`，
多Range/非法416，HEAD只读元数据不加载文件。I5-02d已实施project_use内容流：`GET/HEAD /projects/{p}/public-asset-links/{link}/items/{item}/content`
经消费项目的链接窄读（链接属本项目、未detach、publication可用、item属publication、源版本formal、
artifact available），失效统一404；Range/206/416与owner_preview同一实现与响应头。
I5-02e已实施Provider下载token公共身份（迁移0118）：`artifact_reference_tokens`新增
publication_id/publication_item_id/public_asset_link_id/owner_user_id（四列同空或同非空+三个组合FK）；
`issue_artifact_reference`可携带完整公共身份并校验链接/发布/成员/artifact一致；`app.artifact_reference_for_token`
改为返回公共身份并在取字节前实时校验publication available、link未detach、源版本formal，失效统一404。
I5-02f已实施Production编译接线：`ShotReferenceIntent`新增`source/publication_id/publication_item_id/
public_asset_link_id`；`_hydrate_and_validate_references`对`resolution_mode=public_link`的绑定实时校验
链接/发布/源版本/成员并冻结源项目真实Artifact与公共身份（不按当前项目私有查询）；runtime在
`public_url`传输下把公共身份传给`issue_artifact_reference`，token记录六列公共身份；失效引用在计划编译
阶段即409/`REFERENCE_NOT_RESOLVED`，不进入Provider请求。

公共内容读取使用同一窄授权端口的两种受限输入：owner_preview（当前owner+固定publication/item），
project_use（当前消费project/link/item/purpose）。owner_preview只允许可发现且可用于library_reference的安全媒体，
不能返回私有源表记录；project_use 还验证消费 Workspace 及项目用途。两者使用固定发布/成员的窄授权，不授予读取源项目私有表的权限。
EV204 的两个浏览器内容入口共用 `app.public_item_content`。每次 GET/HEAD 读取同一数据库快照内的发布、固定成员、素材软删除标记及来源许可。
直接或上游来源缺少当前 `library_reference` 许可时拒绝，消费项目还需匹配当前工作区及未解除的固定链接。资格拒绝发生在对象存储访问之前。

普通SQL对源Artifact/ProjectFile/Invocation的权限保持不变；函数固定search_path、REVOKE PUBLIC和字段白名单。
内容流返回Content-Type/Length、Accept-Ranges、X-Content-Type-Options:nosniff、Cache-Control:private,no-store；
合法范围206，无效/多Range 416，HEAD只读元数据不加载全文件。读取本身不创建AI调用或公共token。

### 参考绑定、预览与Provider下载

I5-02c已实施候选回执（迁移0117）：`POST /projects/{p}/assets/{a}/versions`请求改为
`{request_key,expected_asset_version:int>=1,name?,description?,metadata?,base_public_asset_link_id?}`，
201新建/同key重放200返回`CandidateReceipt={asset_id,asset_version_id,version_number,created_asset_revision}`；
`expected_asset_version`陈旧409 `ASSET_STALE_VERSION`；`base_public_asset_link_id`须属于当前项目、未detach、
publication可用，写入AssetVersion的base两列（仅元数据变体，不复制源Artifact）。从公共库显式创建项目变体采用 `POST /projects/{p}/assets` 加 `request_key` 及 `base_public_asset_link_id`；
同项目内相同决定重放指向同一素材。新变体的第一版为候选，用户采用后才成为当前正式版本。
版本历史返回固定的 base_publication_id/base_public_asset_link_id。后续本地修改继承该基线，采用或新建时复核当前公共资格；同key异载荷409
`ASSET_CREATION_REQUEST_REUSED`。

I5-02b 的采用回执随 R16 沿用。`POST /projects/{p}/assets/{a}/versions/{v}/promote`
接受 `{request_key,expected_asset_version:int>=1,public_display?,eligibility_fingerprint?}`。
首次成功返回 201，同键重放返回 200，均使用 `AssetAdoptionReceipt`。`expected_asset_version` 指 Asset 行版本，
陈旧时返回 409 `ASSET_STALE_VERSION`。用新键再次采用同一版本返回 409 `ASSET_VERSION_ALREADY_ADOPTED`，
details 含原 `asset_version_id` 与 `accepted_asset_revision`。生成素材须先读取资格预览，并在确认采用时提交该指纹和安全展示字段。
只把经核验的生成成员与首次采用登记在同一事务。采用事实记在 AssetVersion 的 `adoption_request_key`、
`adoption_request_hash` 与 `adopted_asset_revision`。候选创建回执与项目变体基线沿前述 I5-02c 入口。

I5-02a已实施（迁移0115）：`POST /projects/{p}/shots/{s}/references`支持`source:"public"`分支：
`{source:"public",public_asset_link_id,publication_item_id,purpose,stage,label,sort_order}`，服务解析并校验
链接属于当前项目、未detach、publication可用、item属于该publication；与私有字段同时出现422
`REFERENCE_SOURCE_AMBIGUOUS`，缺公共字段422 `REFERENCE_PUBLIC_SOURCE_REQUIRED`；绑定写
`resolution_mode=public_link`，`GET …/references`返回公共两列；`POST …/references/resolve`对公共绑定
实时重验链接/publication/源版本formal/artifact，返回`source:"public_link"`与真实mime/hash；失效不返回该引用。
项目固定链接与 Provider 下载令牌按各自允许用途核验；采用、创建版本与新建素材的状态以对应写入回执为准。

现有Shot引用请求扩展为判别联合：
`{source:"private",asset_id?,asset_version_id?,artifact_id?,purpose,order}`沿原同项目精确检查；
`{source:"public",public_asset_link_id,publication_item_id,purpose,order}`只接受消费链接和批准成员。
公共分支不接受客户端source_project_id/owner_id或任意Artifact ID，服务解析并冻结源/消费双身份。
现有resolve/WorkbenchExecution/Compiler输出都使用同一PublicLink资格端口，不能只改写接口入参。
保存绑定、预览、提交、发送及下载分别重验相应版本；方案包含link/publication/item及当前用途限制指纹。

Provider URL仍用既有`GET/HEAD /provider-references/{token}`，不建立第二套公共URL签发写面。
签发仅由原批准的生产准备路径，新增公共六列身份/准入证据由服务写入，不信客户端数据。
token是短期单项能力，不是登录权限；下载每次校验hash、有效期、固定item及当前Link/Publication/来源限制。
失效统一404、不泄露拒绝原因或源项目；不因知道Artifact ID放行。token/签名URL不进消息/日志/SSE。
采用或普通预览不签发外发token；内部签发后才允许有批准的Provider拉取。
当前HEAD先读完整bytes的实现需替换为同资格检查后的元数据响应，GET按需流式读取，
不能因优化HEAD而跳过资格核验。已经被远端拉取的内容无法追回，撤销只能阻断后续读取/新发送。

### 来源用途声明与影响读取

SourceUse是来源权利声明事实，Project egress是发送目的地策略，二者不能互相代替。
`SourceUseRead={subject_id:UUID|null,version:int>=0,current_revision_id:UUID|null,
state:unreviewed|declared|revoked,allowed_uses:UsePurpose[],statement:string,evidence_note:string}`，
UsePurpose=research/creation/library_reference/external_processing/export；正文仅在原项目权限内可读。
`SourceUseWrite={request_key,expected_version:int>=0,state:declared|revoked,allowed_uses:UsePurpose[],
statement:string<=4000,evidence_note:string<=4000}`，declared必须非空声明且用途非空，revoked用途必须空。

I4前置切片已实施：GET/PUT `/projects/{p}/file-revisions/{r}/source-use`与
`/projects/{p}/artifacts/{a}/source-use`（UsePurpose已按本文件research/creation/library_reference/
external_processing/export校正；artifact必须属于当前项目）；GET无subject返回version0/unreviewed且零写入；
PUT先按request_key回执、再CAS expected_version，declared要求非空声明与用途、revoked用途必须为空。
`GET /source-use-subjects/{s}/impact` 返回本项目逐项影响。同一 Owner 的跨项目影响以受限聚合计数返回，其他项目的私有正文不进入此页。

PUT expected0在Project锁下建立subject内部version1并应用声明为version2；后续按当前版本CAS，
key/hash回执先于版本检查，重放返回`{subject_id,revision_id,result_version,state,content_hash}`。
旧原件/Artifact没有历史声明不得补造过去许可；当前新声明的时间就是当前决定时间。

`GET /projects/{p}/source-use-subjects/{s}/impact?limit=&cursor=`只返回该Owner有权在当前project读取的影响对象，
`{items:[{kind,id,usage,status}],next_cursor,other_project_uses_count?:int}`；其它项目只给经owner授权计算的数量，
不泄露私有名字/内容。跨项目消费方只读`{allowed,reason_codes,eligibility_fingerprint}`，不读源statement/evidence_note。
用途变更的revision/指针/Outbox同事务；输出Artifact已在途完成只写原冻结血缘，不丢结果或新建Create。
限制闭包不全/有环/超过固定资源上限返回需核验，不能省略限制“尽量执行”。

### 外发策略与目的地管理

I3-01已实施：`GET/PUT /projects/{p}/egress-policy`（无head返回revision0/current且GET零写入；local_only/current不得带载荷；allowlisted要求同Workspace可信目的地且其声明覆盖全部用途；
按expected_revision CAS，重放同basis+同hash返回原修订、同basis异hash冲突；同事务写
`project_egress_policy_changed`）。`GET/POST /workspaces/{w}/provider-destinations`
（binding_ref只接受本Workspace已登记的模型绑定UUID；服务器从真实连接派生origin/route_manifest/
configuration_hash，客户端必须先证明读过configuration_hash；`local`仅在origin为私有/回环时接受，
否则DESTINATION_LOCAL_UNPROVEN；额外结果来源只接受显式scheme://主机[:端口]；同binding+expected
同hash回原声明、异hash409）。I3-02已实施：`access/egress_admission.py`给出单一准入决定
（current/local_only/allowlisted、required_purposes、目的地处理位置、SourceUse交集），
导演文本出口在写Invocation前调用并把`egress_admission`冻结进`request_snapshot`；拒绝时
HTTP 422 code=EGRESS_*且零远端调用。来源用途三表与声明/撤回服务（`assets/source_use.py`）
由本节列出的项目策略、来源用途与目标修订共同约束；实际发送前按冻结请求及当时的许可复核。

以下purpose与UsePurpose不同：`EgressPurpose=director_text|research_text|vision_input|image_generation|
video_generation|voice_generation|reference_delivery|result_download|remote_recovery|external_storage`。
服务端按真实出口确定purpose，客户端不能标成另一类规避规则；非此集合不开放新出口。
无新日志遥测发送目的，当前无合法回执的自主外部存储路径仍阻断，不能因枚举存在宣称可用。

`GET /projects/{p}/egress-policy`返回`{revision:int>=0,revision_id:UUID|null,mode:current|local_only|allowlisted,
allowed_destination_revision_ids:UUID[],allowed_purposes:EgressPurpose[],policy_hash:string|null}`。
无head等价revision0/current，GET零写入；不从“机构版”推断已把旧项目全部改local_only。
`PUT …/egress-policy`请求为`{expected_revision:int>=0,mode,allowed_destination_revision_ids,allowed_purposes}`，
两个数组去重且<=100，local_only/current必须为空；allowlisted只接受同Workspace的可信目的地修订，缺少purpose即不授权。
同Project锁下按(origin_expected_revision,policy_hash)回原修订；初始expected0直接建立请求的revision1，
不先初始化current使自己失败。准入先初始化导致expected0冲突时409并回读，不覆盖当前策略。
PUT只是策略许可，不授权新模型操作；扩大真实资料外发仍受Owner硬门，原型/自动代理不能代替Owner接受。

`GET /workspaces/{w}/provider-destinations?binding_ref=&limit=&cursor=`返回只读修订目录；
`POST …/provider-destinations`为管理操作：`{binding_ref,expected_revision:int>=0,
expected_configuration_hash,processing_location:local|external|unknown,additional_result_origins:origin[]}`。
binding_ref只接受已登记具体Binding或受管Gateway修订引用，服务器从真实配置生成route_manifest，
受管文本使用工作区模型引用 `litellm/{connection_id}/{alias}`；服务端向 Proxy 核对实际上游及部署、配置和密钥修订，旧声明不适用于新身份。
不接受任意URL作为已验证目的地。额外结果/CDN origins要显式登记并过网络守卫；无通配符/query/凭据。
返回`DestinationRead={id,binding_ref,revision,configuration_hash,processing_location,route_manifest,
purposes:EgressPurpose[],declaration_hash,location_evidence,created_at}`。
local只能在可信部署/网络限制证据与配置hash吻合时保存；用户选择local本身不构成证明，不满足则拒绝或明确unknown。
目录与登记不调用生产模型；相同binding/expected_revision/hash返回原声明，异hash409，新增不可变修订。
连接/Proxy配置改变不能原地修改既有声明，旧预览失效；不得开启未声明fallback/路由池绕过冻结模型。
精确列与回执唯一约束回填DATA_MODEL，不用HTTP列表最大revision的无锁先读判断并发。

只读预览沿本次执行/研究预览返回`egress:{mode,policy_revision,actual_processing_location,
destination_revision_id,purpose,required_purposes:EgressPurpose[],payload_summary,source_eligibility,blockers}`，摘要只说明资料类型/数量/用途，
普通用户面不暴露密钥、原生JSON或源私有字段。最终发送前按D5线性化点再次核对，预览成功不是永久准入票。
既有current、新机构路径、严格策略三种判定保持D5区分；任何客户端参数不能降为旧路径。
purpose是主业务目的，required_purposes由服务端按真实出口/载荷推导且包含purpose：
研究Vision请求至少research_text+vision_input，对话Vision至少director_text+vision_input；
引用URL签发/下载独立要求reference_delivery。策略和目的地声明必须同时覆盖全部required_purposes，不能只匹配其中一个。
此集合进入预览指纹及准入证据，客户端不可裁剪；它不是同一字段的第二可写来源。

引用 URL 签发沿已确认生产预览核对原绑定、连接修订、可信目的地和实际处理位置。每次 GET 与 HEAD
都在读取对象前核对原生产请求、素材哈希、当前连接与目的地及项目策略，继续核对来源用途与固定公共成员。
原身份缺失、目的地换版或当前许可不足时统一返回 404。已有令牌的身份来自首次签发证据。
原任务poll/cancel/download复用创建身份，新增未知结果origin停在recovery_blocked；补齐目的地许可只恢复原任务，
不新Create。若撤销禁止后续联系该服务，保留原事实等待明确处理，不自行换供应商。

### 事件与验证

采用同事务写`project.asset.adopted`（asset_id,asset_version_id,accepted_asset_revision,publication_id|null）及
`owner.public_asset.changed`（publication_id,revision,status）；后者不带源项目/Artifact私有标识。
项目引用变更为`project.public_asset_link.changed`（link_id,version,attached）；
用途变更为`project.source_use.changed`（subject_id,revision_id,version,state）；
策略为`project.egress_policy.changed`（revision_id,revision,mode）；
目的地管理本批不新增workspace事件（D4新事件scope只有project/owner/legacy），避免借owner通知把平台配置广播到其它空间。
管理保存响应使当前Workspace配置查询失效；后台每次实际准入核验配置/目的地修订，不依赖通知判断资格。
payload无声明正文/原件/URL令牌；不得为了新增通知把旧NULL项目事件作为全局通配。
受限/撤回投影可异步更新，但准入/HTTP资格直接查当前事实，不等待事件送达才生效。

API-A01：from-artifact/promote/手工版本采用回执、CAS、重放不回拨current、公共发布同事务；
API-A02：不同owner拒绝、同owner跨Workspace固定链接、私有源SELECT仍拒绝、DTO不含私有元数据；
API-A03：同key/自然键冲突、detach/恢复、metadata-only变体无伪Artifact/Reference；
API-A04：owner预览与消费引用两窄端口、Range/HEAD、撤销竞态和过期token统一拒绝；
API-S01：SourceUse版本/重放/闭包与跨项目影响字段隔离；
API-S02：无head GET零写、expected0竞争/重放、allowlist与purpose交集；
API-S03：伪local/Proxy转云/配置漂移/未知结果origin/策略撤销拒绝零发送，恢复不重发；
API-S04：原current兼容与新机构准入不可伪装，Edge退役入口零发送，明确语音绑定同链执行。
以上需真实PG/RLS、mock transport请求计数、流式HTTP和浏览器测试；当前设计不代表任何出口已实现或已安全验收。

## 机构版 API 合同：分集剪辑、成片与交付

本节合同的 HTTP 面在 `api/v1/review_editing.py`，不新建另一成片Runtime。EditSession 带可选的分集归属
（`PATCH …/edit-sessions/{session_id}/episode`）；FinalFilm prepare会调用queue_branch_nodes准备语音/字幕/合成，
render沿用原NodeRun与幂等指纹。

### 剪辑作用域与保存

`EditScope={kind:"project"}|{kind:"episode",episode_id:UUID}`，scope与当前project/作品类型联合校验。
连续剧日常按episode创建；用户明确选择project可制作多集汇编，但该汇编不能替代各集交付谓词。
宣传片允许project，单集允许其唯一episode；旧会话NULL不能自动解释为已确认的汇编范围。

| 现有路径 | 目标扩展 | 约束 |
|---|---|---|
| GET /projects/{p}/edit-sessions | episode_id?、scope_kind?、limit/cursor；Page<EditSessionSummaryRead> | 摘要含scope与scope_state:unconfirmed\|confirmed，旧会话不猜集数 |
| POST /projects/{p}/edit-sessions | `{name,scope,request_key}` | 返回201/重放200 `{session_id,created_version:1,read_url}`；明确创建，不从GET懒建 |
| GET /projects/{p}/edit-sessions/{s} | 原EditSessionRead增加scope/scope_state | timeline与只读production_lineage保持原事实归属 |
| PATCH …/edit-sessions/{s}/timeline | 原timeline/expected_session_version，加可选scope | 全部Clip与指定集校验、版本CAS；不静默删除跨集Clip，不允许production_lineage写入 |
| POST …/edit-sessions/{s}/preview-plan | 同一草稿输入及expected_session_version/scope | 零Save/生成，只读编译；未支持效果明确阻断或标不支持，不能假装完整播放 |

EditSession创建键/hash存既有会话扩展列；重放仅返回固定创建回执，当前timeline另GET，
不能重放一次创建就重建并覆盖后来剪辑。所有scope变更与timeline同一CAS保存并更新确认时间，
新导出只允许已确认scope；旧Export/NodeRun仍保留原冻结范围，不随当前会话scope改变。
保存失败/409保留本地草稿；任何离线恢复仅回读，不自动重发Save/正式采用/Export。
剪辑Clip引用固定正式素材，检查Scene→Episode与source Artifact归属；素材替换只改选中Clip草稿，
不能把Shot当前Formal或旧Artifact改挂另一个项目/分集。解码时长和字幕校验沿既有Timeline合同。

### 尾部准备与生成授权

新增只读`POST /projects/{p}/final-film/prepare-preview`，输入
`{edit_session_id,expected_timeline_version:int>=1}`，返回
`{edit_session_id,episode_id:UUID|null,timeline_version,timeline_hash,preparation_fingerprint,
reuse:[{shot_id,node_run_id,artifact_id}],operations:[PreparationOperation],blockers:code[],
max_provider_operations:int,max_external_model_operations:int}`。前者计实际可能创建的Operation，后者为其中外部模型请求上限，
不能将本地Operation误报成付费次数；二者不是金额预算。
`PreparationOperation={operation_key,shot_id,kind:voice|subtitle|composite,plan_fingerprint,
model_identity:ExecutionModelResolution|null,requires_provider:boolean,reason_code}`；语音分段各自一个operation_key/NodeRun，
本地subtitle/composite不能伪装有外部模型身份。preview只读取/编译，不创建NodeRun或调用语音服务。
有已提交/未知语音任务时reuse/阻断展示其原身份，不因模型或对白变了就自动重新排队。

原`POST …/final-film/prepare`目标输入为
`{edit_session_id,expected_timeline_version,preparation_fingerprint,
command_authorization_ids:UUID[]}`，拒绝额外字段。每个新操作使用已有Production授权与精确command_key，
对应一个冻结preview operation，不能以一次Export点击或原Edge免费路径替代真实语音授权。
这要求扩展原Production授权/受理服务对voice/subtitle/composite的typed支持，当前并不表示这些授权入口已经实现。
缺失语音模型提示项目设置；静音/空对白仅在明确输入允许时走本地静音，不作为缺模型兜底。
所有新操作的数量/模型/输入/用途须与预览一致，逐操作原受理保证不重复；请求中不能新增未预览的操作。
原已经受理的授权/命令先返回旧NodeRun回执，剩余未受理项再验证当前版本与资格。

响应202 `{edit_session_id,timeline_version,preparation_fingerprint,
items:[{operation_key,outcome:accepted|reused|blocked,receipt:ExecutionReceipt|null,error_code:string|null}]}`。
这是多个原单命令回执的只读聚合，不新建集合Receipt表、第二生产状态或一个attempt挂多个NodeRun。
部分受理如实返回，重试使用原authorization IDs/command_keys，仅查旧回执，未知状态不重发；
新操作需新批准。无法完成预检或权限检查时整请求拒绝且不接纳任何新项，不把部分失败当全部成功。
手工准备/生产不依赖Director在线；固定BusinessFlow可经受限工具调用同一受理服务，不能另写任务链。

### 保存版本导出与恢复

原`POST /projects/{p}/final-film/render`仍是显式导出入口，目标要求Idempotency-Key[1..160]必填，body为
`{edit_session_id,expected_timeline_version,timeline_hash,preparation_fingerprint,name:string[1..200]}`。
先项目鉴权并按原键/请求规范hash查已受理回执，再读取当前timeline执行新请求；同键同请求回原NodeRun，
同键异payload409。不能先验证新会话版本而把已受理旧导出当失败，再引导用户换key重做。
新请求校验保存版本/hash/范围、正式来源及审片资格、来源用途/导出规格。尾部准备由只读
`POST …/final-film/prepare-preview` 列出（各项 `reason_code=PREPARATION_REQUIRED`），有待执行项或
阻断时工作台停在预览，待用户逐项批准并完成准备后才提交导出；导出请求没有单独的准备类错误码，也不隐式新生成。
`FinalFilmJobRead`沿现有字段增加episode_id/timeline_hash；结果从原NodeRun快照及Export读取，不能从当前会话推断。
失败只标当前导出任务，不改Shot/资产/其他集；原版本导出完成不因会话后来编辑而丢失或重标为新版。

保留`GET …/edit-sessions/{s}/final-films`与`GET …/final-film/runs/{run}`，增加分页及精确scope。
会话的`GET …/export`仍是时间线数据交接，不是MP4成片；UI名称分别为导出剪辑数据/导出成片。
新增`GET /projects/{p}/deliveries?episode_id=&limit=&cursor=`为现有Export/ExportItem/Artifact的只读列表，
返回`DeliveryRead={export_id,episode_id,edit_session_id,timeline_version,timeline_hash,render_node_run_id,
status,items:[{artifact_id,kind,mime_type,byte_size,content_hash,availability}],validation_summary}`。
status沿Export实际状态，当前成功为completed；不得用ProviderOperation.succeeded或一条下载URL代替Export完成。
validation_summary仅投影实际ffprobe/字幕/质量证据，未验证标unknown，列表中不放临时签名URL。
下载仍走已授权Artifact下载路由，核对当前用途；跨集/跨项目错配404/409，不能通过ExportItem跳过源归属。
连续剧交付摘要明确每集及缺失项，整剧完成只按D3 predicate核对全部必需集，不从一条成功导出推导。
现有 `GET /projects/{p}/deliveries/episodes` 在连续剧上同时返回只读 `summary`。
页面按每集最近保存的剪辑、版本和时间线哈希核对完整导出片段、已完成渲染及可用 MP4/SRT。
计划集数未知、缺集、当前版本缺成片或字幕不可用时显示待补齐。缺集以起止集号返回，旧版本的交付回执可从历史另行查看。
此技术摘要供工作台使用；MasterRun 的计划输出槽、独立验收及人工结论另行核对。


事件：`project.edit_session.changed`（session_id,version,episode_id|null,scope_confirmed）和
`project.delivery.completed`（export_id,render_node_run_id,edit_session_id,timeline_version,episode_id|null）；
后者与Export/Items/Artifact持久绑定同事务，通用NodeRun completed不直接等同交付完成。
API-F01：单集/连续剧跨集Clip拒绝与旧scope确认；API-F02：草稿不导出/Save CAS/来源替换不改生产事实；
API-F03：准备预览零调用、缺语音无兜底、每授权最多一个原命令回执、未知语音不重发；
API-F04：导出重放先于当前版本检查、原timeline绑定、MP4/SRT字节/时长/字幕与逐集完整性。
测试需受限PG、请求计数、FFmpeg解码和浏览器；已有dirty FinalFilm测试不能直接当机构分集能力验收。

## 项目生产历史和退役表面

`GET /projects/{p}/production-history/candidate-branches` 是既有生产历史的一种只读分页，支持按镜头筛选。它返回候选分支原 ID、来源与候选、原模型和参数、幂等键、决定、提升记录、下游 Run 及已存在的 Operation。读取按项目和工作空间授权，未完成及未知操作保持原身份。机构版没有独立实验室的创建、启动或决定命令。新制作由普通镜头/素材的冻结预览和有界授权受理，采用仍由真实审片与 Formal 门处理。

原先的外部保留说明未记录必须维持的接入方或期限。按本次机构版裁决，独立 2D／粗 3D 导演板读写退出机构 HTTP 和 OpenAPI；原有状态、项目归属、外键及版本仍在持久化与备份中。此决定与创作镜头的 framing、场景设计和历史产物读取分别处理。

## O2 生产工作流与业务步骤

| 只读 HTTP 合同 | 投影 |
|---|---|
| `GET /projects/{p}/production-workflow/overview` | `ProductionWorkflowOverviewResponse.overview` 按集、场景、镜头汇总现有制作事实 |
| `GET /projects/{p}/shots/{s}/production-workflow` | `ShotProductionWorkflowStateResponse.production_workflow_state` 按当前项目归属读取该镜头 |

两个端点沿用项目授权。生产模板的公开键为 `production_template_key`；新版角色参与计划写入 `production_participations`。已冻结的早期版本按原始字段只读解释，摘要、运行身份和历史文件不重写。模型资料缺失时，涉及多人参考的能力投影明确返回 `assessment_unavailable` 和原因。生产投影和创意能力客户端分属各自接口。BusinessFlow 按已确认计划追踪业务步骤，固定 Runtime Turn 仍按自身协议恢复。

## 运行准入只读状态

`GET /api/v1/status` 返回 `status`、`api` 和 `runtime_admission_mode`。进程从部署配置读取
`normal`、`maintenance` 或 `recovery_only`。客户端按此展示当前模式。
浏览器将非normal显示为“维护中/仅恢复已有任务”，不把API进程mode当所有Worker已ready。
对应维护模式的业务写入返回503 `INSTANCE_MAINTENANCE`或409 `INSTANCE_RECOVERY_ONLY`，
details.request_accepted=false仅在确实未受理时返回；已受理请求的GET/原回执读取仍可用。
会话登录/CSRF等安全基础读写按维护规程单独允许，不因此允许制作/发布/策略改变。
真正备份窗口需所有相关写者达到静止；客户端不得在模式恢复后自动重发之前失败的写入。
此状态不代替租约/epoch/项目策略或用户授权，不能从health/status=ok推导生产可用。

## 独立资产媒体生产

素材页支持图片、视频和语音计划预览。三类预览均返回 `egress`、计划指纹和最大请求数，
用于用户确认前核对目的地、输入类别和当前许可。语音按确认的分段上限受理。

I8a-03已实施（只读预览）：`POST /projects/{p}/assets/{a}/execution-plan`接收判别联合`{stage:"asset_image",request}`或
`{stage:"asset_voice",request}`（I8a-03k新增语音分支：audio资产、项目语音binding、音色合同与文本）或
`{stage:"asset_video",request}`（I8a-03m新增视频分支：video资产、项目视频binding、requirements编译Prompt、
参考角色与参数合同、capability按是否带帧参考选择），返回
`{target{kind:asset,asset_id,asset_version},stage:asset_image,plan_fingerprint,binding_id,model_id,
provider_type,capability,prompt,parameters,output_count,references,max_provider_operations,notices}`；
零Graph/NodeRun/Provider写入，`expected_asset_version`不符409、无图片binding 422、参数不在模型
`output_fields`内422、参考角色不在合同内422；当前仅`image_generate`与`asset_reference`来源，
`image_edit`/V2清单显式未接线。资产命令提交（I8a-03e）：`POST /projects/{p}/assets/{a}/executions`接收`AssetExecutionBody`（计划字段+
64位`plan_fingerprint`）与`Idempotency-Key`，返回原`ExecutionReceipt`；服务在项目锁内校验asset版本与
计划指纹，创建/复用asset scope Graph并只入队一个`NodeRun(status=queued)`，快照含`asset_id`、`target`、
`plan_fingerprint`、`resolution`与参考；同key重放返回原回执，不同载荷409 `ASSET_COMMAND_REUSED`。
当前成片准备从只读 `POST /projects/{p}/final-film/prepare-preview` 取得已保存版本的指纹、复用任务、待执行项和外部请求上限。工作台逐项展示镜头、配音文本及模型。
用户勾选后调用 `POST /projects/{p}/final-film/prepare-authorizations`，提交预览指纹和 operation_keys，返回现有生产授权表中的批准 ID。
`prepare` 校验指纹、授权人、项目、会话、版本、有效期与完整操作集合，并在同一事务中绑定任务与授权回执。重复受理读取原回执。

资产语音/视频命令（I8a-03l/m）：`POST /assets/{a}/executions`接受判别联合
`{stage:"asset_image"|"asset_voice"|"asset_video",request}`；语音分支按句界分段（每段≤500字）并在预览返回`segments/requires_concat/max_provider_operations`；
单命令仅受理单段，长文本422 `ASSET_VOICE_SEGMENTED_BATCH_REQUIRED`；分段批受理
（I8a-03t）为每段一个voice NodeRun加一个本地`voice_concat`节点（required GraphEdge依赖，零Provider调用）。
视频分支要求`duration_seconds`在模型合同内（否则422 `ASSET_VIDEO_DURATION_REQUIRED`/`ASSET_PARAMETER_UNKNOWN`）；语音分支冻结`voice_execution`（项目语音binding身份+音色）并只入队一个`voice`节点NodeRun，
同key重放返回原回执；Worker经`execute_voice_node_run`完成并写audio Artifact。资产batch（I8a-03j）：`POST /projects/{p}/batch-production/preview`接收`{stage:"asset_image",
items:[{item_id,stage:"asset_image"|"asset_voice",asset_id,request}]}`（1..20；I8a-03q起支持混合image/voice项），纯读返回`batch_fingerprint`、逐item ready/blocked与
`max_provider_operations`；`POST /projects/{p}/batch-production`接受shot|asset判别body，asset分支要求
`batch_fingerprint/request_key/max_provider_operations`，逐item经单命令入口受理并返回原Receipt/拒绝原因，
部分成功如实呈现。asset run已用fake runtime/compiler验证经原Worker完成并产出Artifact候选。

独立资产计划绑定目标资产及版本，预览和实际受理采用同一媒体合同。生成候选与明确采用分开记录，不能为资产另造虚拟镜头。

目标扩展原Production命令与Graph registry，加入asset执行目标，图片/视频/配音素材仍用NodeRun→ProviderOperation→Artifact，
原Worker/Outbox/ExecutionReceipt和外发准入；不加GenerationTask、AssetRun或第二Runtime。
Director的Thread/Turn/BusinessFlow scope继续project/scene/shot三类；资产工作用project范围+明确asset target引用，
不混淆Director作用域与ProductionGraph的执行目标。

新资产先由用户明确的既有POST assets创建候选目标（current_version_id=NULL，不是正式形象），或typed Proposal/Apply创建；
界面动作可为“创建候选并预览”，不能把会写草稿的操作命名为纯预览。仅模型建议不自动建立正式资产。
后续预览纯读；生成结果先作为该资产目标的Artifact候选，明确采用时才创建/切换正式AssetVersion。

`AssetImagePlanBody={expected_asset_version:int>=1,operation:image_generate|image_edit,mode_id:string[1..120],
requirements:AssetCreativeRequirements,prompt_override?:string[1..20000],base_asset_version_id:UUID|null,
requested_binding_id:UUID|null,references:AssetImageReference[],source_context_refs:ContextRef[],
parameters:ContractParameterValues,output_count:int[1..8]}`，output_count还须满足模型更小限制。
AssetCreativeRequirements={schema_version:1,summary:string[1..16000],appearance?:string<=8000,
environment?:string<=8000,visual_style?:string<=8000,proposed_changes:[{field:appearance|environment|visual_style,
description:string<=2000}]}，changes最多20。它表达既有CreativeIntent概念的资产输入，不假称源码已有同名完整DTO。
默认由服务根据要求/正式约束编译Prompt，高级prompt_override可选且在预览明示，不成为普通用户必填项。
parameters是依当前CapabilitySpec严格验证的参数对象，不允许未声明字段/Transport/凭据控制，禁止任意原生JSON。
base版本与target同Asset；跨资产复用通过references明确表达。
AssetImageReference为四种互斥形状：`{source:asset_reference,asset_version_reference_id,role}`、
`{source:artifact,artifact_id,role}`、`{source:file,file_revision_id,source_fragment_id?,role}`、
`{source:public,public_asset_link_id,publication_item_id,role}`，所有ID为UUID、role长度1..80且必须被Manifest允许。
private两种来源必须本项目；file可用原图或经受支持的确定性提取步骤形成参考，不把PDF等原件直接当图片发送。
数组顺序固定；角色/数量/字节依模型与系统边界，
不套Vision附件1024px上限，不接受任意URL/本地路径。实际来源闭包由服务解析当前设定、引用和可信来源上下文，
不能只信模型声称“没有来源”。已确认人物/风格成为冻结约束，本次试验差异要在预览展示，不写回正式设定。

| 路径（/projects/{p}下） | 合同 |
|---|---|
| POST /assets/{a}/execution-plan | AssetExecutionPlanInput→AssetExecutionPlanRead；各媒体分支如下，纯读/零NodeRun/零模型调用 |
| POST /assets/{a}/executions | 单操作AssetExecutionPlanInput+plan_fingerprint/accepted_approximations，Idempotency-Key必填；多操作要求原batch路径；返回原ExecutionReceipt |
| GET /assets/{a}/executions | 分页原NodeRun与Artifact候选摘要，不创建Candidate表 |
| GET /assets/{a}/executions/{run} | 原运行状态/结果/失败与模型身份摘要，核对Graph asset scope和project，未知提交仅观察 |

AssetExecutionPlanRead复用原执行计划的模型/编译/引用/准入/不兼容字段，target固定`{kind:"asset",asset_id,asset_version}`，
stage为asset_image/asset_video/asset_voice；operations为注册单操作计划及其依赖，附最大总Operation/外部模型次数。
尚无Graph时预览只绑定注册配方definition_hash与输入，不为了取得UUID写库；受理物化后复核相同定义，
实际Graph/Version/NodeRun ID在原Receipt及快照中固定，不能替换成另一个scope或定义。
不返回或要求虚构shot_id。现有Shot接口构造shot target，新的资产接口构造asset target，
均进入重构后的同一ProductionCommands入口；不能让asset API绕过原授权服务直接调用Provider。
单次override仍不改项目默认。不同模型对image_edit/参考图能力分别检查；不支持就推荐差异再确认，不偷偷降级为无参考文生图。
mode_id必须与所选操作、模型合同和引用角色一致，由普通创作选择/服务推荐转成合法模式，不能按是否有图片猜错模式。
一个命令一个NodeRun/Operation；模型合同支持多输出时一个操作可有多个Artifact，否则多个候选拆为多个显式单命令批准，
预览列最大操作数。未知提交不重新生成，已有成功候选保留，用户重做仍需新的明确范围与身份。
返回候选数不足只展示真实数量并保留结果，不复制图片凑数或自动增加调用补齐；目标是否完成仍按用户确认的数量/范围核验。
多条资产命令复用现有batch-production服务：新增POST `/projects/{p}/batch-production/preview`，
body `{stage:"asset_image",items:[{item_id:string[1..80],asset_id:UUID,request:AssetImagePlanBody}]}`（1..20、item_id唯一），
纯读返回batch_fingerprint、逐item target/计划/ready或blocked原因及max_provider_operations。
现有POST `/projects/{p}/batch-production`为stage=asset_image时接收同一items、batch_fingerprint、request_key及明确上限，
与原stage/scene缺口补齐参数互斥；每item派生稳定command_key并经原单命令入口受理，返回逐项原Receipt/拒绝原因。
现有GET batch preview仍是Shot缺口读取，不能通过query塞长Prompt；新增POST不是第二批次Runtime或持久批次表。
部分成功如实呈现，重复同key不补发未知item；新增候选数大于单次输出能力时明确拆为多条授权，不在适配器里偷偷循环。

Production授权扩展shot/asset判别目标；原profile_version继续指ProjectCreativeProfile版本，
项目模型Profile版本另在冻结body/plan记录，不能把同名字段偷偷改义。Worker/Director只走原持久grant，
普通用户明确提交路径和自主受理边界保持；新asset目标不赋予任意project/Actor权限。

采用已有目标的图片复用`POST /assets/from-artifact`增加成对可选target_asset_id/expected_asset_version：
无target仍创建新Asset；有target创建该Asset的新Version/Reference并采用，返回同一AssetAdoptionReceipt。
既有目标的kind/name必须匹配或显式另行编辑，不能借采用覆盖另一个人物。描述/metadata只进入新版本，
公共展示仍按PublicDisplay白名单。两种分支在Project锁内查询已有创建/采用请求键并校验完整请求hash，
跨分支复用同key但不同内容409；新Asset派生采用key和既有Asset采用key不造成第二写面。
原Artifact/NodeRun所有权和生成target不改挂；用户可明确将同项目Artifact复用于另一Asset，但血缘仍保留原生成身份。
reference_role沿现有资产kind角色表校验；人物/场景界面使用对应可读用途，不将非法primary当所有kind默认。

生产事件继续project scope，payload的target使用`{kind:shot|asset,id}`，v2事件消费者/终态触发器/失效QueryKey同时更新；
旧事件按原schema只读，不把缺shot_id解释成无权限或另建无项目通配事件。
T10/T15增加：无Scene/Shot的项目可生成角色/场景候选；0个伪镜头、一次明确Create；跨项目asset/grant拒绝；
失败/未知保留草稿且不重复；Artifact与聊天/中央同ID；采用后才有正式Version/公共发布，普通生成不改原正式设定。

同组asset路径最终请求为判别联合`AssetExecutionPlanInput={stage:asset_image,request:AssetImagePlanBody}|
{stage:asset_video,request:AssetVideoPlanBody}|{stage:asset_voice,request:AssetVoicePlanBody}`，不并行保留旧裸body别名。
上述图像body是image分支，允许目标kind=character/scene/prop/image；video分支只允许Asset.kind=video，
voice分支只允许Asset.kind=audio（领域音频与Provider media_type=voice是不同分类）。
`AssetVideoPlanBody={expected_asset_version,requirements:AssetCreativeRequirements,mode_id,requested_binding_id?,
references:AssetImageReference[],source_context_refs:ContextRef[],parameters:ContractParameterValues}`，
模式/分辨率/时长/首尾帧/参考视频只取真实合同；明确输入来源并重新兼容检查，不要求假Shot。
first-frame输入来自已采用的图像版本/公共版本，或用户明确确认的私有原图；这种素材输入确认不伪造成Shot.formal_keyframe。
Shot视频的既有Formal首帧规则保持，两个目标的输入资格分别验证，不在通用Worker中删除原Shot保护。

`AssetVoicePlanBody={expected_asset_version,text:string[1..64000],requested_binding_id?,voice_options:VoiceOptions,
voice_options_for_binding_id?:UUID,
source_context_refs:ContextRef[]}`，空文本拒绝、未配置提示；仅已规划speech能力，不顺带增加音乐生成/声音克隆。
项目默认模型与本次明确音色/语速分别冻结；显式音色参数必须绑定其选择时的voice_options_for_binding_id，
只用于兼容校验，不是另一个模型选择来源。空options可继承同Profile行的项目语音选项。
跨集复用已保存声音参数须有其兼容身份；无事实不自称已有角色声线绑定，素材共享不共享声音模型配置。
换模型导致参数身份不同或不支持时显示差异并重选，
不修改角色正式设定、不按相似名称偷偷映射。长文本严格复用D5分段→voice_concat计划，
预览列各单操作/本地拼接及上限，单操作executions仅受理一个原命令，多步骤改用原batch/Graph依赖，
不在一次Adapter调用里隐藏多次Provider Create。最终音频Artifact作为候选供试听与采用。
batch stage同样扩为asset_image/asset_video/asset_voice判别，单批不混阶段；voice分段/拼接的结构由服务端注册配方产生，
不接受客户端DAG。所有分支仍使用同一grant/receipt/外发/恢复，类型与操作数不匹配即拒绝。

## 已采用素材进入剪辑

HTTP 时间线的 `ClipSource.kind` 取值为 `shot_formal`、`asset_version` 或 `public_material`。
本项目素材通过 `GET /projects/{p}/editing/asset-sources` 读取已采用版本中可用的具体成员。
`slot=visual` 筛选图片和视频，`slot=audio` 筛选音频。`limit` 默认 30，上限 100。
响应为 `{items,next_cursor}`，成员包含素材与版本 ID、版本号、具体 `asset_version_reference_id`、名称、用途标签、媒体类型、
已知时长、Artifact ID 和受项目校验的 `preview_url`。当前用途过滤可产生空页，仍可用 `next_cursor` 读取后续成员。
公共来源保存 `publication_id`、`publication_item_id` 和 `public_asset_link_id`。

剪辑从消费项目自己的固定链接选用公共图片、视频和音频。选择沿用源 Artifact 和冻结身份，无需重新生成。
镜头使用 `{kind:"shot_formal",shot_id,artifact_id}`。新选本项目素材使用
`{kind:"asset_version",asset_id,asset_version_id,asset_version_reference_id}`，具体成员须属于所选项目和当前正式版本。
公共引用使用 `{kind:"public_material",public_asset_link_id,publication_id,publication_item_id}`。
已保存的公共素材按原固定成员、Artifact ID 和内容哈希核对。旧观测缺少媒体类型时，从同一可用成员的已验证媒体事实判别。身份或权限证据不足会阻断本次使用。只读预览和导出保留原时间线版本及哈希。
视觉片段接受图片或视频，`audio_source` 接受音频。静态图片要求用户给出正显示时长，起点为 0 且没有裁切终点。
视频裁切、排序、音量和字幕沿已有时间线合同。只读预览返回 `visual_media_kind` 和可用的私有 `visual_preview_url`、`audio_preview_url`。
没有可用Shot时允许显式创建空剪辑草稿再加入已采用素材，空时间线仍不能导出。
source为Shot时保持原Formal/Review与分集校验；asset分支要求用户已明确采用的固定版本，
public分支要求当前消费项目固定Link及源已采用版本可用。元数据变体的base_public仍走同一窄解析器，不伪造本地Reference。
资料原件不能随便塞为成片来源，必须完成明确的素材选择/采用与用途校验；不能把source.kind改成asset绕过Shot候选未正式的限制。

分集会话中Shot Clip必须属该集，资产Clip归该会话的消费集而不是伪造来源集；项目级汇编保持明确范围。
冻结timeline保存来源判别、固定版本/Link/Item/hash和其使用资格，所有源/消费身份可核验。
服务在既有production_lineage的server-owned selection_snapshot中记录session_version、各clip source/hash、
当时实际观察的Shot Formal或Asset采用身份与版本；保留原会话initial来源记录，不让客户端提交/覆盖这段证明。
未改source的后续Save只沿用核验相同指纹的原选择证明，换source则重新验证当前资格；缺历史证明不伪造“曾正式”。
已保存旧素材沿服务端原 Artifact 和哈希回读。历史 `asset_version` 来源缺成员 ID 时仅沿原观察核对仍存在的同一媒体。
预览与 Save 核对当前 `creation` 用途，导出受理和 Worker 取材前核对 `export` 用途及冻结的素材、版本和哈希。
有现行来源声明时沿实际私有来源闭包核对。无声明的原生媒体须有可信原生产者、产物哈希和完整冻结输入，才能证明没有待核验限制。
缺失冻结输入、来源边或当前用途许可时，素材需先核验，方可进入新的保存或导出。
已交付成片继续按原回执读取。新成片保留实际使用的私有来源声明修订。
Shot对白/声音输入在当前保存的选用快照中明确冻结；准备旧剪辑时不偷偷读取新对白替换音轨，
更新源、字幕与声音分别按用户选择保存。字幕改动本身不授权重新配音。
Editing只写会话草稿/Save；原AssetVersion/Artifact/NodeRun/Shot Formal均不改挂。
prepare-preview不为资产Clip自动生成配音；只消费用户已选独立音轨/静音，或显式保留固定项目视频的内嵌原声。
原声仅支持所选视频的唯一内嵌音轨，与独立配音、静音互斥，不创建额外音频产物；无音轨或多音轨时导出提示人工选择。
缺失旁白先单独预览/授权制作；不将源视频音频发送给模型。
render通过同一引用资格端口取得本地临时媒体并按保存版本合成，最终输出是消费项目的新Artifact/Export，
其artifact_source_uses保留实际公共/知识/原件限制；临时读取不是创建一份假的源Artifact。
源资格撤销后新预览/渲染/导出受限，已有交付事实保留；未知原任务不因素材变动再Create。
schema1历史Shot时间线按原版本只读/恢复，新显式Save才转换为schema2；旧NodeRun快照/hash不改写。
T05/T12/T15验证同owner跨Workspace的已采用图/视频/音频直接剪辑、源私有表仍不可读、
无新Provider请求、无假Shot/Artifact、跨集不混源、保存与Export独立以及撤销/重放边界。
直接素材复用是已有剪辑阶段的输入扩展，不能取代三类作品从资料/故事/Scene/Shot到正式生产和交付的主旅程验收。
