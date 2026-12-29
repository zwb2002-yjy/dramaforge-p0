import {
  Alert,
  Button as AntButton,
  Checkbox,
  Descriptions,
  Divider,
  Spin,
  Typography,
} from "antd";
import type { ReactNode } from "react";
import { Disclosure, Drawer } from "../../components/ui";
import { EgressSummary } from "../../components/EgressSummary";
import { executionModelSourceLabel } from "../../lib/modelResolutionLabels";
import {
  generationOptionLabel,
  generationOptionSourceLabel,
} from "../../lib/generationOptionLabels";
import type { ShotExecutionPlanRead, ShotExecutionStage } from "./api";

const { Text, Paragraph } = Typography;

export interface ShotPreflightDrawerProps {
  open: boolean;
  onClose: () => void;
  onRestoreFocus?: () => void;
  stage: ShotExecutionStage;
  rawPrompt: string;
  plan: ShotExecutionPlanRead | null;
  isLoading: boolean;
  error?: Error | null;
  errorSummary?: string | null;
  recoveryAction?: ReactNode;
  dirty?: boolean;
  onSaveAndRecompute?: () => void | Promise<void>;
  onConfirmGenerate: () => void | Promise<void>;
  confirmLabel?: string;
  confirmationBlocked?: boolean;
  isGenerating?: boolean;
  onAcceptApproximationsChange?: (accepted: boolean) => void;
  approximationsAccepted?: boolean;
}

export function ShotPreflightDrawer({
  open,
  onClose,
  onRestoreFocus,
  stage,
  rawPrompt,
  plan,
  isLoading,
  error,
  errorSummary,
  recoveryAction,
  dirty = false,
  onSaveAndRecompute,
  onConfirmGenerate,
  confirmLabel = "确认生成",
  confirmationBlocked = false,
  isGenerating = false,
  onAcceptApproximationsChange,
  approximationsAccepted = false,
}: ShotPreflightDrawerProps): ReactNode {
  const p = plan?.plan;
  // The normalized Compiler proof is independently checked by the execution command and Worker.
  const compilerPreview = plan?.compiler_contract_preview;
  const referenceDeliveryUnavailable = compilerPreview?.errors?.includes(
    "REFERENCE_DELIVERY_NOT_CONFIGURED",
  );
  const references = p?.planned_references ?? [];
  const exactRefs = references.filter((r) => r.delivery === "exact");
  const approxRefs = references.filter((r) => r.delivery === "approximate");
  const unsupportedRefs = references.filter((r) => r.delivery === "unsupported");
  const capabilityGaps = p?.capability_gaps ?? [];
  const hasFatalGaps = capabilityGaps.some((g) => g.severity === "fatal");
  const hasWarningGaps = capabilityGaps.some((g) => g.severity === "warning");
  const hasEgressBlockers = Boolean(p?.egress?.blockers.length);

  const hasUnacceptedApproximations =
    (hasWarningGaps || approxRefs.length > 0) && !approximationsAccepted;

  // A plan preview is not itself the Provider wire payload. Do not permit
  // confirmation when its execution-stage identity or effective duration is
  // incomplete, even if a malformed/old response reached this drawer.
  const durationConfirmed =
    stage !== "video" ||
    (typeof p?.duration_seconds === "number" &&
      Number.isSafeInteger(p.duration_seconds) &&
      p.duration_seconds > 0 &&
      p.effective_options?.duration_seconds === p.duration_seconds);
  const planStageConfirmed = p?.stage === stage;
  const compilerConfirmed =
    compilerPreview?.readiness === "contract_validated" &&
    typeof compilerPreview.wire_fingerprint === "string" &&
    /^[0-9a-f]{64}$/.test(compilerPreview.wire_fingerprint);
  const canConfirm =
    !dirty &&
    !confirmationBlocked &&
    !isLoading &&
    !error &&
    Boolean(plan) &&
    planStageConfirmed &&
    durationConfirmed &&
    compilerConfirmed &&
    !hasFatalGaps &&
    !hasEgressBlockers &&
    !hasUnacceptedApproximations;

  const actions = (
    <div style={{ display: "flex", gap: "8px", justifyContent: "flex-end" }}>
      <AntButton onClick={onClose} disabled={isGenerating}>
        取消
      </AntButton>
      {dirty && onSaveAndRecompute ? (
        <AntButton
          type="primary"
          onClick={() => void onSaveAndRecompute()}
          loading={isLoading}
          data-testid="preflight-save-recompute-btn"
        >
          保存并刷新预检
        </AntButton>
      ) : (
        <AntButton
          type="primary"
          onClick={() => void onConfirmGenerate()}
          loading={isGenerating}
          disabled={!canConfirm}
          data-testid="confirm-generate-button"
        >
          {isGenerating ? "提交中..." : confirmLabel}
        </AntButton>
      )}
    </div>
  );

  return (
    <Drawer
      open={open}
      onClose={onClose}
      onRestoreFocus={onRestoreFocus}
      className="df-shot-preflight-drawer"
      title="本次发送核对"
      kicker="同源预检"
      size="wide"
      testId="shot-preflight-drawer"
      actions={actions}
    >
      {dirty && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: "16px" }}
          title="存在未保存的设计草稿"
          description="镜头设计或参数已发生变更。执行前必须先保存草稿并基于最新设计重算预检。"
        />
      )}

      {error && (
        <Alert
          type="error"
          showIcon
          style={{ marginBottom: "16px" }}
          title="预检计算失败"
          description={
            <>
              {errorSummary ?? "无法编译当前方案，请检查输入并重新预检。"}
              {recoveryAction}
            </>
          }
        />
      )}

      {isLoading && (
        <div style={{ textAlign: "center", padding: "32px 0" }}>
          <Spin description="正在从服务端构建冻结计划..." />
        </div>
      )}

      {!isLoading && plan && (
        <div>
          <p className="df-shot-hint" data-testid="preflight-plan-boundary">
            本次发送使用服务端按当前模型合同编译的脱敏请求结构和确认指纹；
            真实媒体字节、临时传输值及账号可用性将在执行阶段进一步校验。
          </p>
          {!compilerConfirmed && (
            <Alert type="error" showIcon title="尚未生成可验证的编译请求指纹，不能提交付费生成。" />
          )}
          {!planStageConfirmed && (
            <Alert type="error" showIcon title="执行阶段不一致，请重新预检。" />
          )}
          {!durationConfirmed && (
            <Alert type="error" showIcon title="生成时长与有效参数未能一致确认，请重新预检。" />
          )}
          {/* Section A: 提示词与引用核对 */}
          {p?.egress && <EgressSummary egress={p.egress} />}
          <p>本次确认最多提交 1 次模型生成。费用按所选模型的账号规则结算。</p>
          <div data-testid="preflight-prompt-section">
            <Typography.Title level={5}>1. 原文与发送提示词核对</Typography.Title>
            <Descriptions bordered size="small" column={1}>
              <Descriptions.Item label="创作原始输入">
                <Text code>{rawPrompt || "（空）"}</Text>
              </Descriptions.Item>
              <Descriptions.Item label="最终发送提示词">
                <Paragraph style={{ margin: 0 }}>{p?.prompt}</Paragraph>
              </Descriptions.Item>
              {p?.supports_prompt_override && (
                <Descriptions.Item label="提示词覆盖（覆盖槽已声明）">
                  {p?.prompt_override ? (
                    <Text code data-testid="preflight-prompt-override-value">
                      {p.prompt_override}
                    </Text>
                  ) : (
                    <Text type="secondary" data-testid="preflight-prompt-override-unset">
                      （未设置覆盖，按原始提示词发送）
                    </Text>
                  )}
                </Descriptions.Item>
              )}
              <Descriptions.Item label="参考素材">
                {references.length === 0 ? (
                  <Text type="secondary">无外部参考</Text>
                ) : (
                  <div>
                    <ol data-testid="preflight-reference-order">
                      {references.map((reference, index) => (
                        <li key={index}>
                          {index + 1}. {reference.purpose} → {reference.role || "默认槽"} ·{" "}
                          {reference.delivery}
                        </li>
                      ))}
                    </ol>
                    {exactRefs.length > 0 && (
                      <div>
                        <Text type="success">✓ 完全匹配 ({exactRefs.length})：</Text>
                        {exactRefs.map((r, i) => (
                          <span key={i} style={{ marginLeft: 6 }}>
                            [{r.purpose} → {r.role || "默认槽"}]
                          </span>
                        ))}
                      </div>
                    )}
                    {approxRefs.length > 0 && (
                      <div>
                        <Text type="warning">⚠ 近似适配 ({approxRefs.length})：</Text>
                        {approxRefs.map((r, i) => (
                          <span key={i} style={{ marginLeft: 6 }}>
                            [{r.purpose}: {r.reason || "格式或尺寸适配"}]
                          </span>
                        ))}
                      </div>
                    )}
                    {unsupportedRefs.length > 0 && (
                      <div>
                        <Text type="danger">✕ 不支持 ({unsupportedRefs.length})：</Text>
                        {unsupportedRefs.map((r, i) => (
                          <span key={i} style={{ marginLeft: 6 }}>
                            [{r.purpose}: {r.reason}]
                          </span>
                        ))}
                      </div>
                    )}
                  </div>
                )}
              </Descriptions.Item>
            </Descriptions>
          </div>

          <Divider style={{ margin: "16px 0" }} />

          {/* Section B: 目标模型与有效参数 */}
          <div data-testid="preflight-parameters-section">
            <Typography.Title level={5}>2. 目标模型与执行参数</Typography.Title>
            <Descriptions bordered size="small" column={2}>
              <Descriptions.Item label="阶段">
                {stage === "video" ? "视频生成 (video)" : "关键帧图像 (image_keyframe)"}
              </Descriptions.Item>
              <Descriptions.Item label="输入模式">
                <Text code>{p?.mode_id}</Text>
              </Descriptions.Item>
              <Descriptions.Item label="解析模型">
                <Text strong>{p?.resolved_model?.resolved_model_id ?? "未解析"}</Text>
              </Descriptions.Item>
              <Descriptions.Item label="模型来源">
                {p?.resolved_model ? executionModelSourceLabel(p.resolved_model.source) : "未解析"}
              </Descriptions.Item>
              <Descriptions.Item label="精确模型绑定">
                {p?.resolved_model?.provider_model_binding_id ?? "未解析"}
              </Descriptions.Item>
              <Descriptions.Item label="连接修订">
                {p?.resolved_model?.provider_connection_revision_id ?? "未解析"}
              </Descriptions.Item>
              <Descriptions.Item label="模型合同修订">
                {p?.resolved_model?.model_revision ?? "未解析"}
              </Descriptions.Item>
              <Descriptions.Item label="生成时长">
                {stage === "video"
                  ? p?.duration_seconds !== undefined && p?.duration_seconds !== null
                    ? `${p.duration_seconds} 秒`
                    : "未确定（不能提交生成）"
                  : "单帧静态"}
              </Descriptions.Item>
              <Descriptions.Item label="参数来源" span={2}>
                {Object.entries(p?.option_sources ?? {}).map(([name, source]) => (
                  <div key={name}>
                    {generationOptionLabel(name)}：{generationOptionSourceLabel(source)}
                  </div>
                ))}
              </Descriptions.Item>
              <Descriptions.Item label="有效参数" span={2}>
                {p?.effective_options && Object.keys(p.effective_options).length > 0 ? (
                  <pre style={{ margin: 0, fontSize: "12px" }}>
                    {JSON.stringify(p.effective_options, null, 2)}
                  </pre>
                ) : (
                  <Text type="secondary">（继承自项目与模型合同默认值）</Text>
                )}
              </Descriptions.Item>
            </Descriptions>
          </div>

          {compilerPreview && (
            <div data-testid="preflight-compiler-contract-preview">
              <Typography.Title level={5}>编译器合同预览（不包含真实媒体传输）</Typography.Title>
              <Alert
                type={compilerPreview.readiness === "contract_validated" ? "info" : "warning"}
                showIcon
                title={
                  compilerPreview.readiness === "contract_validated"
                    ? "已通过只读编译器合同映射"
                    : "编译器合同暂未验证通过"
                }
                description={
                  referenceDeliveryUnavailable
                    ? "当前部署未配置供应商可访问的 HTTPS 参考素材入口。请联系管理员配置后重新预检；系统不会跳过素材或自动改为文生视频。"
                    : "真实素材字节与临时传输令牌仍由 Worker 核验，发送前必须与确认指纹一致。"
                }
              />
              <pre data-testid="preflight-compiler-options" style={{ fontSize: "12px" }}>
                {JSON.stringify(compilerPreview.effective_options, null, 2)}
              </pre>
              {(compilerPreview.transformations?.length ?? 0) > 0 && (
                <div data-testid="preflight-transformations">
                  <Text>参数转换</Text>
                  <ul>
                    {compilerPreview.transformations?.map((value, index) => (
                      <li key={index}>{value}</li>
                    ))}
                  </ul>
                </div>
              )}
              {compilerPreview.wire_fingerprint && (
                <Text code data-testid="preflight-wire-fingerprint">
                  {compilerPreview.wire_fingerprint}
                </Text>
              )}
              {compilerPreview.readiness === "contract_validated" &&
                compilerPreview.redacted_wire && (
                  <Disclosure
                    compact
                    testId="preflight-redacted-wire-details"
                    title="查看完整脱敏请求结构（含模型、提示词和引用槽位）"
                  >
                    <pre
                      data-testid="preflight-redacted-wire"
                      style={{ maxHeight: 240, overflow: "auto", fontSize: "12px" }}
                    >
                      {JSON.stringify(compilerPreview.redacted_wire, null, 2)}
                    </pre>
                  </Disclosure>
                )}
              {(compilerPreview.errors?.length ?? 0) > 0 && (
                <Text type="warning">{compilerPreview.errors?.join("、")}</Text>
              )}
            </div>
          )}

          <Divider style={{ margin: "16px 0" }} />

          {/* Section C: 近似与确认指纹 */}
          <div data-testid="preflight-fingerprint-section">
            <Typography.Title level={5}>3. 差异与确认指纹</Typography.Title>

            {(hasWarningGaps || approxRefs.length > 0) && (
              <div style={{ marginBottom: "12px" }}>
                <Alert
                  type={approximationsAccepted ? "info" : "warning"}
                  showIcon
                  title={approximationsAccepted ? "已确认接受模型近似适配" : "检测到模型近似适配"}
                  description={
                    <div>
                      {capabilityGaps
                        .filter((g) => g.severity === "warning")
                        .map((g, i) => (
                          <div key={i}>{g.reason}</div>
                        ))}
                      {capabilityGaps.filter((g) => g.severity === "warning").length === 0 &&
                        approxRefs.map((r, i) => (
                          <div key={i}>
                            {r.purpose}: {r.reason || "格式或尺寸适配"}
                          </div>
                        ))}
                      {onAcceptApproximationsChange && (
                        <div style={{ marginTop: "8px" }}>
                          <Checkbox
                            checked={approximationsAccepted}
                            onChange={(e) => onAcceptApproximationsChange(e.target.checked)}
                            data-testid="accept-approximations-checkbox"
                          >
                            我理解并接受以上模型近似适配
                          </Checkbox>
                        </div>
                      )}
                    </div>
                  }
                />
              </div>
            )}

            {hasFatalGaps && (
              <div style={{ marginBottom: "12px" }}>
                <Alert
                  type="error"
                  showIcon
                  title="存在致命能力缺口，无法生成"
                  description={capabilityGaps
                    .filter((g) => g.severity === "fatal")
                    .map((g, i) => (
                      <div key={i}>{g.reason}</div>
                    ))}
                />
              </div>
            )}

            <Descriptions bordered size="small" column={1}>
              <Descriptions.Item label="确认指纹 (SHA-256)">
                <Text copyable code>
                  {plan.plan_fingerprint}
                </Text>
              </Descriptions.Item>
            </Descriptions>
          </div>
        </div>
      )}
    </Drawer>
  );
}
