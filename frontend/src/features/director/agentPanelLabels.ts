import { ApiError } from "../../lib/api";
import { executionModelBlockerLabel } from "../../lib/modelResolutionLabels";
import { isDirectorTargetChanged } from "./api";

const toolNames: Record<string, string> = {
  project_get: "读取项目",
  project_intent_get: "理解创作要求",
  project_reference_list: "查看项目参考",
  goal_state_get: "读取制作目标",
  goal_execution_get: "核对制作进度",
  goal_film_plan_get: "读取成片方案",
  project_film_plan_section_get: "读取方案片段",
  director_ledger_get: "核对已作决定",
  director_history_read: "回读之前的对话",
  history_search: "检索之前的对话",
  knowledge_search: "检索项目资料",
  knowledge_read_chunk: "阅读资料原文",
  episode_get: "读取分集",
  scenes_list: "查看场景",
  scene_get: "读取场景",
  shots_list: "查看镜头",
  shot_get: "读取镜头",
  shot_execution_diagnostics: "诊断镜头制作",
  assets_list: "查看项目素材",
  asset_get: "读取素材",
  film_materials_list: "核对可用素材",
  creative_skill_list: "发现可用工作方法",
  creative_skill_prepare: "准备创作方法",
  creative_skill_run: "组合工作方法",
  model_capabilities: "核对模型能力",
  model_compile_preview: "预览生成设置",
  shot_prompt_propose: "提出镜头修改",
  project_delivery_plan_propose: "制定制作方案",
  project_story_cast_propose: "拟定人物和故事",
  shot_dialogue_speaker_propose: "拟定对白说话人",
};

export function directorToolLabel(name: string): string {
  return toolNames[name] ?? "核对项目资料";
}

const labels: Record<string, string> = {
  queued: "等待导演处理",
  thinking: "导演分析中",
  completed: "本轮已完成",
  failed: "本轮未完成",
  cancelled: "已停止",
  awaiting_user: "等你确认",
  awaiting_execution: "等待制作结果",
  pending: "待处理",
  running: "进行中",
  succeeded: "已完成",
};

export function agentStatusLabel(value?: string | null): string {
  if (isDirectorTargetChanged(value)) return "这次修改的内容已更新";
  return value ? (labels[value] ?? "正在核对进度") : "尚未开始";
}
const largeRequest = "这条要求较长。请聚焦一个场景或镜头，其余内容可以在下一条消息中继续。";
const reconnect = "导演暂时连不上所选模型。请稍后再试，或到模型设置查看连接。";
const errors: Record<string, string> = {
  context_limit: largeRequest,
  context_stale: "无法核对本轮所用内容的版本或许可。请先核对资料及本次用途，再重新发起。",
  agent_engine_retired: "该轮使用的旧版导演引擎已退役",
  read_continuation_unavailable: "无法核对上轮查阅结果",
  request_evidence_unavailable: "无法完整核对原请求。本轮未自动重发，请先检查原轮次。",
  DIRECTOR_CONTEXT_TOO_LARGE: largeRequest,
  DIRECTOR_CREATIVE_CONTEXT_TOO_LARGE: largeRequest,
  DIRECTOR_TOKEN_CONTEXT_LIMIT: largeRequest,
  DIRECTOR_MODEL_CONTEXT_UNKNOWN: reconnect,
  DIRECTOR_TOKEN_COUNTER_UNVERIFIED: reconnect,
  DIRECTOR_TOKEN_COUNT_UNAVAILABLE: reconnect,
  DIRECTOR_TOKEN_CONTENT_UNSUPPORTED:
    "所选模型读不了这份附件。请改用支持图片的模型，或只发送文字。",
  VISION_MODEL_UNSUPPORTED: "所选模型不支持图片审看，未检查画面。可继续人工审片。",
  VISION_ATTACHMENT_UNAVAILABLE: "所选画面未能读取，未检查。请重新选帧或继续人工审片。",
  FRAME_REVIEW_TARGET_STALE: "镜头已更新，未审看旧画面。请重新选择。",
  FRAME_REVIEW_TARGET_UNAVAILABLE: "画面不属于当前镜头，未审看。请重新选择。",
  DIRECTOR_TOKEN_OPTION_UNSUPPORTED: "所选模型无法使用这组设置。请调整生成选项后再试。",
  DIRECTOR_CONTEXT_CONTRACT_STALE: "所选模型的设置已更新。请重新打开对话，核对后继续。",
  EGRESS_EXTERNAL_CLOUD_DISABLED:
    "这个项目还没有允许把内容发送到外部模型。请在项目的资料设置中授权后再试。",
  EGRESS_DESTINATION_NOT_ALLOWED: "所选模型的目的地尚未获准使用。请在项目设置中核对允许的目的地。",
  EGRESS_PURPOSE_NOT_ALLOWED: "这次用途不在目的地允许的范围内。请核对项目的资料用途设置。",
  EGRESS_DESTINATION_PURPOSE_MISSING: "目的地没有声明这次用途。请更新连接的目的地声明后再试。",
  EGRESS_LOCATION_UNVERIFIED: "无法核实地点的处理位置，内容尚未发送。请先确认目的地的处理位置。",
  RESEARCH_CONTEXT_SOURCE_RESTRICTED: "这份资料尚未获准用于导演解读。请查看资料的使用权限。",
  RESEARCH_EXCERPT_PREVIEW_STALE: "原文版本、用途或模型接收方有变化，原文未发送。请重新预览。",
  RESEARCH_EXCERPT_UNAVAILABLE: "所选片段已不可用，请回到研究页重新选择。",
  RESEARCH_EXCERPT_DESTINATION_UNVERIFIED: "无法核对原文的接收方与用途，原文未发送。",
  RESEARCH_EXCERPT_RESELECT_REQUIRED: "原文不能沿用上次的发送确认，请重新预览后发送。",
  research_excerpt_reselect_required: "原文不能沿用上次的发送确认，请重新预览后发送。",
  model_call_limit: "这一轮先到这里，可以把想继续讨论的内容发给导演。",
  tool_call_limit: "导演已整理本轮查到的内容，可以继续核对下一项。",
  model_output_empty: "模型结束了本轮，但没有返回可读答复。可以发一条新的具体要求。",
  model_output_truncated: "回复没有写完。可以请导演从上一段继续，或分步说明。",
  DIRECTOR_AGENT_TOOLS_UNAVAILABLE:
    "这个模型无法读取项目内容。请在模型设置中选择支持工具对话的连接。",
  DIRECTOR_DATABASE_NOT_CONFIGURED: "导演暂时无法保存对话。请稍后再试。",
  DIRECTOR_AGENT_THREAD_BUSY: "上一条消息还在处理中。可以补充要求，也可以等它完成。",
  DIRECTOR_INTERJECTION_CLOSED: "本轮已结束或正在收尾。可以保留文字，等待下一轮发送。",
  DIRECTOR_INTERJECTION_KEY_REUSED: "这条插话的回执与当前文字不一致，请核对会话。",
  DIRECTOR_INTERJECTION_LIMIT: "本轮插话已达到上限。可以在下一轮补充要求。",
  DIRECTOR_INTERJECTION_SCOPE: "当前工作空间已变更，请重新打开这段对话。",
  DIRECTOR_AGENT_CSRF_UNAVAILABLE: "消息尚未发出。请刷新页面后重试。",
  PROPOSAL_STALE: "要修改的内容已更新，请按最新版本重新生成建议。",
  proposal_target_changed: "要修改的内容已更新，请按最新版本重新生成建议。",
  PROPOSAL_VERSION_REQUIRED: "这条建议缺少原稿依据，请让导演重新读取后再提议。",
  MASTER_RUN_VERSION_CONFLICT: "制作目标已更新，请按最新目标调整方案。",
  MASTER_RUN_EPOCH_CONFLICT: "制作进度已变化，请重新查看可用操作。",
  MASTER_RUN_STATE_CONFLICT: "制作进度已变化，请重新查看可用操作。",
  MASTER_RUN_PLAN_STALE: "制作依据已更新，请按最新内容调整方案。",
  COMPLETE_FILM_INPUT_CHANGED: "作品或素材已更新，请重新查看方案。",
  COMPLETE_FILM_GENERATION_SLOT_OCCUPIED: "这个镜头正在制作，请查看制作进度。",
  FILM_MODEL_CHOICE_EXISTING_EXECUTION: "有相关制作步骤已经开始或结果待核实，请先查看原任务。",
  MODEL_VISIBILITY_NOT_VERIFIED: executionModelBlockerLabel("MODEL_VISIBILITY_NOT_VERIFIED"),
  MODEL_CREATE_NOT_ALLOWED: executionModelBlockerLabel("MODEL_CREATE_NOT_ALLOWED"),
  MODEL_CREATE_REVISION_CHANGED: executionModelBlockerLabel("MODEL_CREATE_REVISION_CHANGED"),
  DELIVERY_OUTPUT_SLOT_UNAVAILABLE: "这一集已有交付任务，请查看制作进度。",
  PLAN_CONFIRMATION_UNAVAILABLE: "方案已更新，请查看最新版本。",
  PLAN_APPLY_CHOICE_CONFLICT: "这个方案已经处理，请查看最新状态。",
  MEMORY_NOTE_NOT_FOUND: "这条记忆已更新，请刷新后重试。",
  MEMORY_PROMOTION_UNAVAILABLE:
    "只有你直接说出的偏好、约束或否决可以提升到全片；建议、来源资料和局部例外保持原范围。",
  MEMORY_BUDGET_EXCEEDED: "全片记忆已满，请先撤回或忘记一条全片规则后再提升。",
};

export function agentErrorCode(error: unknown): string | undefined {
  if (!(error instanceof ApiError)) return undefined;
  return typeof error.details.code === "string" ? error.details.code : error.code;
}

export function agentErrorMessage(error: unknown): string {
  if (typeof error === "string") return error;
  if (error instanceof ApiError) {
    return errors[agentErrorCode(error) ?? ""] ?? "操作未完成，请重新查看进度。";
  }
  return "连接暂时中断，请重新查看进度。";
}

export function agentTurnFailureMessage(reason?: string | null): string {
  return errors[reason ?? ""] ?? "导演未能完成这条要求。请查看模型连接后再试。";
}

export function agentAdvisoryLabel(
  advisory?: { status: "failed" | "cancelled"; reason?: string | null } | null,
): string | null {
  if (advisory?.status === "cancelled") return "复盘 · 本轮已取消";
  if (advisory?.status === "failed") return `复盘 · ${agentTurnFailureMessage(advisory.reason)}`;
  return null;
}

export function agentInterjectionLabel(status?: string | null): string | null {
  if (status === "pending") return "运行中插话 · 等待导演读取";
  if (status === "consumed") return "运行中插话 · 已纳入本轮";
  if (status === "unused") return "运行中插话 · 本轮结束前未读取";
  return null;
}

export function agentMemoryStatusLabel(
  status?: string | null,
  issue?: string | null,
): string | null {
  if (status === "updated") return "讨论记录已更新。";
  if (status === "invalid") {
    if (issue === "memory_budget_exceeded")
      return "记忆容量不足，本轮新增或修改的创作参考未保存。请先忘记不再需要的记忆，或明确说出要替换哪一条。";
    if (issue === "scope_unconfirmed")
      return "尚未确认适用范围，本轮创作参考未保存。请选中对应对象，指定记忆范围后再发送。";
    if (issue === "exception_unconfirmed")
      return "尚未确认例外，本轮创作参考未保存。请说明要在哪个范围对哪条原规则破例。";
    return "本轮讨论记录未能更新。先前的讨论仍可查看。";
  }
  if (status === "missing") return "本轮未更新讨论记录，可从对话历史回读。";
  return null;
}

export function agentProposalResultLabel(status: string, items: string[]): string {
  if (isDirectorTargetChanged(status) || items.some(isDirectorTargetChanged)) return "建议已过期";
  if (items.length && items.every((item) => item === "accepted")) return "建议已采纳";
  if (items.length && items.every((item) => item === "rejected")) return "建议已拒绝";
  if (items.includes("failed")) return "建议未能全部处理";
  return status === "applied" || status === "decided" ? "建议已处理" : "正在核对建议";
}
