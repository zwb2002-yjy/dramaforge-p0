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
      const targetChanged =
        !row ||
        pending ||
        urlValue.trim() !== config.data?.base_url ||
        modelValue.trim() !== row.gateway_ref?.remote_model_id ||
        contractValue !== savedContract;
      if (targetChanged) {
        if (!urlValue.trim() || !modelValue.trim() || !apiKey.trim())
          throw new Error(
            "请填写服务地址、真实模型 ID 和 Key；更换地址、模型或协作方式时需重新填写 Key。",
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
            )
              setContractProfile(value);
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
        保存和核验配置不会生成内容。更换地址、模型或协作方式会创建新版本，保留旧执行记录。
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
