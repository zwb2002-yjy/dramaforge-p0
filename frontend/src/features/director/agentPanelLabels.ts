import { ApiError } from "../../lib/api";

const labels: Record<string, string> = {
  queued: "等待导演处理",
  thinking: "导演分析中",
  completed: "本轮已完成",
  failed: "本轮未完成",
  cancelled: "已停止",
  stale: "内容已变化，请重新核对",
  pending: "待处理",
  running: "处理中",
  succeeded: "已完成",
};

export function agentStatusLabel(value?: string | null): string {
  return value ? (labels[value] ?? "状态待核对") : "尚未开始";
}
const contextLimitMessage =
  "本轮内容超过导演上下文上限。请聚焦一个场景或镜头，减少附加资料后再发送。";
const errors: Record<string, string> = {
  context_limit: contextLimitMessage,
  DIRECTOR_CONTEXT_TOO_LARGE: contextLimitMessage,
  DIRECTOR_CREATIVE_CONTEXT_TOO_LARGE: contextLimitMessage,
  RESEARCH_CONTEXT_SOURCE_RESTRICTED: "研究来源未允许本次导演解读",
  DIRECTOR_TOKEN_CONTEXT_LIMIT:
    "本轮输入与预留回复超过模型窗口。请聚焦一个场景或镜头，减少资料或拆分要求后再发送。",
  DIRECTOR_MODEL_CONTEXT_UNKNOWN:
    "严格窗口检查缺少模型的窗口或输出上限。请在模型设置补齐并核验该连接的上下文配置。",
  DIRECTOR_TOKEN_COUNTER_UNVERIFIED:
    "此连接的严格窗口计数尚未核验。请在模型设置核对计数服务与部署信息后再发送。",
  DIRECTOR_TOKEN_CONTENT_UNSUPPORTED:
    "此连接的严格窗口检查目前只支持文本。请移除图片等媒体输入后再发送。",
  DIRECTOR_TOKEN_OPTION_UNSUPPORTED:
    "此连接有生成选项不属于严格窗口核验范围。请移除该选项或在模型设置中改用已核验的连接。",
  DIRECTOR_CONTEXT_CONTRACT_STALE:
    "模型的窗口配置或部署已变化。请重新核验模型设置，再提交本次要求。",
  DIRECTOR_TOKEN_COUNT_UNAVAILABLE:
    "模型窗口检查未完成，本轮尚未提交生成。请核对计数服务后再发送。",
  model_call_limit: "本轮已达到模型调用次数上限。请把要求拆成较小步骤，先发送其中一项。",
  tool_call_limit: "本轮已达到工具调用次数上限。请指定要查看的场景、镜头或制作问题后再发送。",
  model_output_truncated:
    "导演回复超过本轮输出上限，未完整返回。请要求缩短回复或分步生成方案后再发送。",
  DIRECTOR_AGENT_TOOLS_UNAVAILABLE: "当前文本模型未启用工具协作，请到模型设置选择工具协作连接。",
  DIRECTOR_CHECKPOINT_NOT_CONFIGURED: "导演服务尚未就绪，请检查服务配置后再发送。",
  DIRECTOR_AGENT_THREAD_BUSY: "此会话已有正在处理的请求，请先核对状态或停止该轮。",
  DIRECTOR_AGENT_CSRF_UNAVAILABLE: "无法确认请求身份，尚未发送。请检查连接后再次发送。",
  PROPOSAL_STALE: "镜头版本已变化，请重新核对建议。",
  PROPOSAL_VERSION_REQUIRED: "这条建议没有记录核对版本，已拒绝；请让导演重新读取后再提议。",
  MASTER_RUN_VERSION_CONFLICT: "目标已变化。请按最新状态重新制定方案。",
  MASTER_RUN_EPOCH_CONFLICT: "目标的控制状态已变化。请重新核对方案。",
  MASTER_RUN_STATE_CONFLICT: "当前目标状态已变化。请核对最新进度和可用操作。",
  MASTER_RUN_PLAN_STALE: "方案依据已变化。请先按最新状态重新制定方案。",
  COMPLETE_FILM_INPUT_CHANGED: "作品或素材已变化。请核对后重新制定方案。",
  COMPLETE_FILM_GENERATION_SLOT_OCCUPIED: "相关镜头已有制作请求，请先到制作进度核对。",
  DELIVERY_OUTPUT_SLOT_UNAVAILABLE: "当前分集还有交付任务，请先核对制作进度。",
  PLAN_CONFIRMATION_UNAVAILABLE: "原方案确认已失效，请核对最新方案。",
  PLAN_APPLY_CHOICE_CONFLICT: "此方案已处理，请查看最新状态。",
  DIRECTOR_AGENT_UNKNOWN_ACK_UNAVAILABLE: "这一轮没有可核对为结果未知的提交，请重新读取当前状态。",
};

export function agentErrorCode(error: unknown): string | undefined {
  if (!(error instanceof ApiError)) return undefined;
  return typeof error.details.code === "string" ? error.details.code : error.code;
}

export function agentErrorMessage(error: unknown): string {
  if (typeof error === "string") return error;
  if (error instanceof ApiError) {
    return errors[agentErrorCode(error) ?? ""] ?? "操作未完成，请重新读取状态。";
  }
  return "连接或操作未完成，请核对状态；诊断中可查看错误详情。";
}

export function agentTurnFailureMessage(reason?: string | null): string {
  return errors[reason ?? ""] ?? `导演未能完成本轮：${reason || "请检查文本模型连接"}。`;
}

export function agentMemoryStatusLabel(status?: string | null): string | null {
  if (status === "updated") return "讨论记录已更新。";
  if (status === "invalid") return "本轮讨论记录未能更新；先前有效记录保留。";
  if (status === "missing") return "本轮未更新讨论记录，可从对话历史回读。";
  return null;
}

export function agentProposalResultLabel(status: string, items: string[]): string {
  if (status === "stale" || items.includes("stale")) return "建议已过期";
  if (items.length && items.every((item) => item === "accepted")) return "建议已采纳";
  if (items.length && items.every((item) => item === "rejected")) return "建议已拒绝";
  if (items.includes("failed")) return "建议未能全部处理";
  return status === "applied" || status === "decided" ? "建议已处理" : "建议状态待核对";
}
