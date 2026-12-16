import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";

import {
  getGatewayConfiguration,
  reconcileGatewayModel,
  rotateGatewayCredential,
  saveGatewayModel,
  updateProviderConnection,
  type GatewayModelWrite,
  type ProviderConnectionRead,
} from "../../features/model-controls/api";
import { queryKeys } from "../../lib/queryKeys";
import { Button, Dialog, Field, Input, Select } from "../ui";
import { probeErrorText } from "./providerSetup";
import { useWorkspaceTextModel } from "./useWorkspaceTextModel";

type TextContextContract = NonNullable<GatewayModelWrite["context_budget"]>;
const UNVERIFIED_BUDGET: TextContextContract = {
  mode: "unverified",
  counter_profile: null,
  counter_version: null,
  context_window_tokens: null,
  max_input_tokens: null,
  max_output_tokens: null,
  reserved_output_tokens: 4096,
  tokenizer_config_hash: null,
  deployment_evidence_ref: null,
};
const TOKEN_FIELDS = [
  ["context_window_tokens", "上下文窗口（tokens）"],
  ["max_input_tokens", "输入上限（tokens，可选）"],
  ["max_output_tokens", "最大输出（tokens）"],
  ["reserved_output_tokens", "输出预留（tokens）"],
] as const;
type TokenField = (typeof TOKEN_FIELDS)[number][0];
type ContextBudgetDraft = Record<TokenField, string> & {
  mode: "unverified" | "declared" | "strict";
  tokenizer_config_hash: string;
  deployment_evidence_ref: string;
};

function budgetDraft(value: TextContextContract): ContextBudgetDraft {
  return {
    mode:
      value.mode === "strict" ? "strict" : value.context_window_tokens ? "declared" : "unverified",
    context_window_tokens: String(value.context_window_tokens ?? ""),
    max_input_tokens: String(value.max_input_tokens ?? ""),
    max_output_tokens: String(value.max_output_tokens ?? ""),
    reserved_output_tokens: String(value.reserved_output_tokens ?? 4096),
    tokenizer_config_hash: value.tokenizer_config_hash ?? "",
    deployment_evidence_ref: value.deployment_evidence_ref ?? "",
  };
}

function contextBudgetFromDraft(draft: ContextBudgetDraft): TextContextContract {
  if (draft.mode === "unverified") return { ...UNVERIFIED_BUDGET };
  const tokens = (field: TokenField, optional = false) => {
    const raw = draft[field].trim();
    if (!raw && optional) return null;
    const value = Number(raw);
    if (!raw || !Number.isSafeInteger(value) || value <= 0 || value > 2147483647)
      throw new Error("请填写不超过 2147483647 的正整数 token 上限；输入上限可留空。");
    return value;
  };
  const contextWindow = tokens("context_window_tokens")!;
  const maxInput = tokens("max_input_tokens", true);
  const reserved = tokens("reserved_output_tokens")!;
  if (draft.mode === "declared") {
    if (reserved >= contextWindow || (maxInput ?? 0) > contextWindow)
      throw new Error("输出预留须小于上下文窗口，输入上限不得超过上下文窗口。");
    return {
      ...UNVERIFIED_BUDGET,
      context_window_tokens: contextWindow,
      max_input_tokens: maxInput,
      reserved_output_tokens: reserved,
    };
  }
  const maxOutput = tokens("max_output_tokens")!;
  if (reserved > maxOutput || maxOutput > contextWindow || (maxInput ?? 0) > contextWindow)
    throw new Error("输出预留不得超过最大输出，最大输出和输入上限不得超过上下文窗口。");
  const tokenizerHash = draft.tokenizer_config_hash.trim();
  if (!/^[0-9a-f]{64}$/.test(tokenizerHash))
    throw new Error("请填写该受控部署的分词器配置 SHA-256（64 位小写十六进制）。");
  const evidence = draft.deployment_evidence_ref.trim();
  if (!evidence || evidence.length > 240)
    throw new Error("请填写受控部署的核验依据，最多 240 个字符。");
  return {
    mode: "strict",
    counter_profile: "vllm_chat_render_text_v1",
    counter_version: "vllm-0.24.0:ee0da84ab9e04ac7610e28580af62c365e898389",
    context_window_tokens: contextWindow,
    max_input_tokens: maxInput,
    max_output_tokens: maxOutput,
    reserved_output_tokens: reserved,
    tokenizer_config_hash: tokenizerHash,
    deployment_evidence_ref: evidence,
  };
}

/** The same form creates and edits LLM references; upstream secrets never read back. */
export function GatewayModelEditor({
  workspaceId,
  connection,
  inline = false,
  onClose,
  onConnectionCreated,
  onBusyChange,
  defaultName = "文本服务",
}: {
  workspaceId: string;
  connection?: ProviderConnectionRead;
  inline?: boolean;
  onClose?: (connectionId?: string) => void;
  onConnectionCreated?: (connection: ProviderConnectionRead) => void;
  onBusyChange?: (busy: boolean) => void;
  defaultName?: string;
}) {
  const cache = useQueryClient();
  const usage = useWorkspaceTextModel(workspaceId);
  const [row, setRow] = useState(connection);
  const [name, setName] = useState<string | null>(null);
  const [url, setUrl] = useState<string | null>(null);
  const [modelId, setModelId] = useState<string | null>(null);
  const [contractProfile, setContractProfile] = useState<
    GatewayModelWrite["contract_profile"] | null
  >(null);
  const [editedBudget, setEditedBudget] = useState<ContextBudgetDraft | null>(null);
  const [parallelCalls, setParallelCalls] = useState<boolean | null>(null);
  const [apiKey, setApiKey] = useState("");
  const [requestId, setRequestId] = useState(() => globalThis.crypto.randomUUID());
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    if (connection) setRow(connection);
  }, [connection]);
  const config = useQuery({
    queryKey: queryKeys.provider.gateway(workspaceId, row?.id, row?.connection_revision_id),
    queryFn: () => getGatewayConfiguration(workspaceId, row!.id),
    enabled: Boolean(row?.gateway_ref?.state === "ready"),
    retry: false,
  });
  const nameValue = name ?? row?.display_name ?? defaultName;
  const urlValue = url ?? config.data?.base_url ?? "";
  const modelValue = modelId ?? row?.gateway_ref?.remote_model_id ?? "";
  const savedContract =
    row?.gateway_ref?.contract_profile ?? config.data?.contract_profile ?? "chat_text_v1";
  const contractValue = contractProfile ?? savedContract;
  const savedParallel = row?.gateway_ref?.parallel_calls ?? config.data?.parallel_calls ?? false;
  const parallelValue = contractValue !== "chat_text_v1" && (parallelCalls ?? savedParallel);
  const savedBudget = {
    ...UNVERIFIED_BUDGET,
    ...(row?.gateway_ref?.context_budget ?? config.data?.context_budget),
  };
  const budgetValue = editedBudget ?? budgetDraft(savedBudget);
  const pending = row?.gateway_ref?.state !== "ready" && Boolean(row);
  const uncertain = pending && row?.gateway_ref?.state !== "reserved";
  const refresh = async () => {
    await Promise.all([
      cache.invalidateQueries({ queryKey: queryKeys.provider.connections(workspaceId) }),
      cache.invalidateQueries({ queryKey: ["provider-gateway", workspaceId] }),
      cache.invalidateQueries({ queryKey: queryKeys.model.catalog(workspaceId) }),
    ]);
  };
  const accept = async (saved: ProviderConnectionRead) => {
    setRow(saved);
    setApiKey("");
    setError(null);
    if (saved.gateway_ref?.state === "ready") {
      setName(null);
      setUrl(null);
      setModelId(null);
      setContractProfile(null);
      setParallelCalls(null);
      setEditedBudget(null);
      setRequestId(globalThis.crypto.randomUUID());
      setMessage("配置已核验，上游生成尚未验证。");
      onConnectionCreated?.(saved);
    } else {
      setMessage("配置待核验，请先核验状态，不要重复添加。");
    }
    await refresh();
  };
  const save = useMutation({
    retry: false,
    mutationFn: async () => {
      if (!nameValue.trim()) throw new Error("请填写连接名称");
      const contextBudget = editedBudget ? contextBudgetFromDraft(editedBudget) : savedBudget;
      const targetChanged =
        !row ||
        pending ||
        urlValue.trim() !== config.data?.base_url ||
        modelValue.trim() !== row.gateway_ref?.remote_model_id ||
        contractValue !== savedContract ||
        parallelValue !== savedParallel ||
        JSON.stringify(contextBudget) !== JSON.stringify(savedBudget);
      if (targetChanged) {
        if (!urlValue.trim() || !modelValue.trim() || !apiKey.trim())
          throw new Error(
            "请填写服务地址、真实模型 ID 和 Key。更换地址、模型、协作方式、并行能力或窗口检查配置时需重新填写 Key。",
          );
        return saveGatewayModel(
          workspaceId,
          {
            request_id: pending ? row!.gateway_ref!.request_id : requestId,
            display_name: nameValue.trim(),
            base_url: urlValue.trim(),
            model_id: modelValue.trim(),
            api_key: apiKey,
            contract_profile: contractValue,
            parallel_calls: parallelValue,
            context_budget: contextBudget,
          },
          row?.id,
        );
      }
      let saved = row!;
      if (apiKey.trim())
        saved = await rotateGatewayCredential(workspaceId, row!.id, requestId, apiKey);
      if (nameValue.trim() !== saved.display_name)
        saved = await updateProviderConnection(workspaceId, saved.id, {
          display_name: nameValue.trim(),
        });
      return saved;
    },
    onMutate: () => {
      setError(null);
      onBusyChange?.(true);
    },
    onSettled: () => onBusyChange?.(false),
    onSuccess: accept,
    onError: async (cause) => {
      setError(probeErrorText(cause));
      await refresh();
    },
  });
  const reconcile = useMutation({
    retry: false,
    mutationFn: () => reconcileGatewayModel(workspaceId, row!.id),
    onSuccess: accept,
    onError: (cause) => setError(probeErrorText(cause)),
  });
  const toggle = useMutation({
    retry: false,
    mutationFn: () => updateProviderConnection(workspaceId, row!.id, { enabled: !row!.enabled }),
    onSuccess: async (saved) => {
      setRow(saved);
      await refresh();
    },
    onError: (cause) => setError(probeErrorText(cause)),
  });
  const busy =
    save.isPending || reconcile.isPending || toggle.isPending || usage.activate.isPending;
  const logicalModelId = row?.gateway_ref ? `litellm/${row.id}/${row.gateway_ref.alias}` : "";
  const active = usage.isActive(logicalModelId);
  const actions = (
    <>
      {row && (
        <Button
          aria-label={`${active ? "已启用" : "启用"} ${row.gateway_ref?.remote_model_id ?? row.display_name}`}
          disabled={busy || active || !row.enabled || !usage.canActivate(logicalModelId)}
          onClick={() => usage.activate.mutate(logicalModelId)}
        >
          {active ? "已启用" : "启用"}
        </Button>
      )}
      {row && (
        <Button disabled={busy} onClick={() => reconcile.mutate()}>
          核验配置
        </Button>
      )}
      {row && (
        <Button disabled={busy} onClick={() => toggle.mutate()}>
          {row.enabled ? "停用连接" : "启用连接"}
        </Button>
      )}
      {onClose && (
        <Button tone="ghost" disabled={busy} onClick={() => onClose(row?.id)}>
          {pending ? "关闭" : row ? "完成" : "取消"}
        </Button>
      )}
      <Button
        tone="primary"
        data-testid="add-provider-connect"
        disabled={busy || Boolean(pending && row?.gateway_ref?.state !== "reserved")}
        onClick={() => save.mutate()}
      >
        {save.isPending ? "正在保存…" : "保存 LLM 配置"}
      </Button>
    </>
  );
  const content = (
    <div className="df-add-provider-form">
      <Field>
        名称
        <Input
          aria-label="连接名称"
          value={nameValue}
          disabled={busy}
          onChange={(event) => setName(event.target.value)}
        />
      </Field>
      <Field>
        服务地址
        <Input
          aria-label="服务地址"
          value={urlValue}
          disabled={busy || uncertain}
          placeholder="兼容文本服务地址"
          onChange={(event) => setUrl(event.target.value)}
        />
      </Field>
      <Field>
        真实模型 ID
        <Input
          aria-label="真实模型 ID"
          value={modelValue}
          disabled={busy || uncertain}
          onChange={(event) => setModelId(event.target.value)}
        />
      </Field>
      <Field>
        协作方式
        <Select
          aria-label="协作方式"
          value={contractValue}
          disabled={busy || uncertain}
          onChange={(value) => {
            if (
              value === "chat_text_v1" ||
              value === "chat_tools_v1" ||
              value === "chat_tools_vision_v1"
            ) {
              setContractProfile(value);
              if (value === "chat_text_v1") setParallelCalls(false);
            }
          }}
          options={[
            { value: "chat_text_v1", label: "文本对话" },
            { value: "chat_tools_v1", label: "工具协作" },
            { value: "chat_tools_vision_v1", label: "图片理解与工具协作" },
          ]}
        />
      </Field>
      <p className="muted">
        工具协作需要兼容文本服务支持工具调用与结果回传。此选择声明服务能力，不代表已通过真实调用验证。
      </p>
      {contractValue !== "chat_text_v1" && (
        <Field>
          并行工具调用
          <Select
            aria-label="并行工具调用"
            value={parallelValue ? "supported" : "off"}
            disabled={busy || uncertain}
            onChange={(value) => setParallelCalls(value === "supported")}
            options={[
              { value: "off", label: "关闭，逐项读取" },
              { value: "supported", label: "服务支持并行调用，允许同时读取独立信息" },
            ]}
          />
        </Field>
      )}
      <Field>
        模型窗口检查
        <Select
          aria-label="模型窗口检查"
          value={budgetValue.mode}
          disabled={busy || uncertain}
          onChange={(value) => {
            if (value === "unverified" || value === "declared" || value === "strict")
              setEditedBudget({ ...budgetValue, mode: value });
          }}
          options={[
            { value: "unverified", label: "未核验" },
            { value: "declared", label: "声明窗口（估算）" },
            { value: "strict", label: "严格检查（受控 vLLM 0.24.0）" },
          ]}
        />
      </Field>
      {budgetValue.mode === "declared" && (
        <p className="muted">使用该模型声明的窗口估算输入预算。</p>
      )}
      {budgetValue.mode !== "unverified" &&
        TOKEN_FIELDS.filter(
          ([field]) => field !== "max_output_tokens" || budgetValue.mode === "strict",
        ).map(([field, label]) => (
          <Field key={field}>
            {label}
            <Input
              aria-label={label}
              type="number"
              min={1}
              max={2147483647}
              step={1}
              value={budgetValue[field]}
              disabled={busy || uncertain}
              onChange={(event) => setEditedBudget({ ...budgetValue, [field]: event.target.value })}
            />
          </Field>
        ))}
      {budgetValue.mode === "strict" ? (
        <>
          <p className="muted">
            仅适用于同一受控 vLLM 0.24.0 部署的文本、工具和结构化输出请求，暂不接受图片。
            每次生成前核对计数与部署配置；填写或保存此配置不表示已通过运行核验。
          </p>
          <Field>
            分词器配置 SHA-256
            <Input
              aria-label="分词器配置 SHA-256"
              value={budgetValue.tokenizer_config_hash}
              maxLength={64}
              disabled={busy || uncertain}
              onChange={(event) =>
                setEditedBudget({ ...budgetValue, tokenizer_config_hash: event.target.value })
              }
            />
          </Field>
          <Field>
            受控部署核验依据
            <Input
              aria-label="受控部署核验依据"
              value={budgetValue.deployment_evidence_ref}
              maxLength={240}
              disabled={busy || uncertain}
              onChange={(event) =>
                setEditedBudget({ ...budgetValue, deployment_evidence_ref: event.target.value })
              }
            />
          </Field>
          <p className="muted">
            计数会向该连接原目的地发送请求内容，仍须满足项目的来源与外发许可。
          </p>
        </>
      ) : (
        budgetValue.mode === "unverified" && (
          <p role="status">模型窗口未核验。此连接沿用现有字节限制，不提供严格 token 窗口保证。</p>
        )
      )}
      <Field>
        API Key
        <Input
          aria-label="API Key"
          type="password"
          autoComplete="new-password"
          value={apiKey}
          disabled={busy || uncertain}
          placeholder={row ? "已保存，留空不更换" : "粘贴密钥"}
          onChange={(event) => setApiKey(event.target.value)}
        />
      </Field>
      <p className="muted">
        保存和核验配置不会生成内容。更换地址、模型、协作方式、并行能力或窗口检查配置会创建新版本，保留旧执行记录。
      </p>
      {row?.gateway_ref && <code>{row.gateway_ref.remote_model_id}</code>}
      {config.isError && <p role="alert">配置读取失败，请核验连接。</p>}
      {(usage.loadError || usage.activate.isError) && (
        <p role="alert" className="df-dialog-error">
          {usage.activate.error?.message ?? "无法读取当前语言模型配置。"}
        </p>
      )}
      {message && <p role="status">{message}</p>}
      {error && (
        <p role="alert" className="df-dialog-error">
          {error}
        </p>
      )}
    </div>
  );
  if (inline || connection)
    return (
      <section className="df-provider-detail" data-testid="provider-detail" aria-label="LLM 配置">
        <header className="df-provider-detail-heading">
          <h3>{row?.display_name ?? "LLM 配置"}</h3>
        </header>
        <span className="df-status warn">
          {row?.gateway_ref?.state === "ready" ? "配置已核验" : row ? "配置待核验" : "未配置"}
        </span>
        {content}
        <div className="df-manage-row-actions">{actions}</div>
      </section>
    );
  return (
    <Dialog
      open
      title="添加 LLM 配置"
      onClose={() => {
        if (!busy) onClose?.(row?.id);
      }}
      testId="add-provider-dialog"
      size="wide"
      actions={actions}
    >
      {content}
    </Dialog>
  );
}
