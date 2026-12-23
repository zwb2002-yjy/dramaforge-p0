const MODEL_SOURCE_LABELS: Record<string, string> = {
  project_profile: "项目模型方案",
  workspace_profile: "工作空间默认方案",
  system_default: "系统默认模型",
  legacy_project_binding: "历史项目绑定",
  request_override: "本次请求显式指定",
};

export const modelPreflightCopy = {
  failed: "预检未通过",
  configure: "去设置模型",
  diagnostics: "诊断详情",
};

export const MODEL_CONTRACT_BLOCKER_LABELS: Record<string, string> = {
  MODEL_OFFICIAL_EVIDENCE_GAP: "官方证据尚未覆盖当前合同的全部执行字段",
  MODEL_LIFECYCLE_INACTIVE: "当前模型版本不可用于生成",
  DYNAMIC_MODEL_CAPABILITY_UNVERIFIED: "远端模型的精确能力尚未确认",
  MODEL_CONTRACT_NOT_TESTED: "候选能力尚未接入执行",
  CATALOG_MANIFEST_HASH_MISMATCH: "合同内容不一致，需要维护核对",
  MODEL_CONTRACT_SCHEMA_UNSUPPORTED: "该合同版本尚未支持执行",
};

const MODEL_BLOCKER_LABELS: Record<string, string> = {
  ...MODEL_CONTRACT_BLOCKER_LABELS,
  MODEL_BINDING_MISSING: "尚未选择可执行的供应商模型绑定",
  MODEL_MEDIA_REVIEW_REQUIRED: "请先在项目设置核对旧媒体配置",
  MODEL_BINDING_UNAVAILABLE: "已选模型绑定当前不可用",
  MODEL_ACCOUNT_NOT_VERIFIED: "模型所属连接尚未完成认证",
  MODEL_VISIBILITY_NOT_VERIFIED: "当前连接没有核实这个账号可使用该模型。",
  MODEL_CREATE_NOT_ALLOWED: "模型版本、合同或账号资格不满足本次生成。",
  MODEL_CREATE_REVISION_CHANGED: "模型连接或凭据已变化，请重新预览。",
  MODEL_CAPABILITY_MISMATCH: "已选模型不支持此生成环节",
  MODEL_CONNECTION_REVISION_MISSING: "模型连接缺少可冻结的凭证版本",
  PROVIDER_CONNECTION_UNAVAILABLE: "模型所属供应商连接当前不可用",
  PROVIDER_CONNECTION_REVISION_MISSING: "供应商连接缺少不可变执行修订",
  PROVIDER_CREDENTIAL_REVISION_MISSING: "供应商连接引用的凭据修订不可用",
  REQUESTED_MODEL_ID_MISMATCH: "本次指定模型与绑定不一致",
  MODEL_OPTIONS_CONTRACT_CHANGED: "模型合同已变化，请核对镜头参数后保存并重新预检",
  MODEL_OPTION_NOT_IMPLEMENTED: "当前编译器尚未开放所设置的参数",
  MODEL_OPTION_NOT_COMPILED: "所设置的参数未进入实际请求，已阻止提交",
  MODEL_OPTION_INVALID: "镜头或模型方案中的参数不符合当前合同",
  MODEL_OPTION_UNDECLARED: "当前模型未声明所设置的参数",
  MODEL_OPTION_CONFLICT: "同一参数存在相互冲突的设置",
  MODEL_DURATION_REQUIRED: "请设置当前模型支持的视频生成时长",
  MODEL_DURATION_UNSUPPORTED: "当前模型不支持所设置的视频生成时长",
};

export function executionModelSourceLabel(source: string): string {
  return MODEL_SOURCE_LABELS[source] ?? "已解析来源";
}

export function executionModelBlockerLabel(reason: string | null | undefined): string {
  if (!reason) return "没有返回可执行绑定";
  return MODEL_BLOCKER_LABELS[reason] ?? "模型配置尚未满足执行条件";
}
