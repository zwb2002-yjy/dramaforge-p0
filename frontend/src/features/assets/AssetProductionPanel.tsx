import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Button, Dialog, Field, Input, Select, Textarea } from "../../components/ui";
import { EgressSummary } from "../../components/EgressSummary";
import { ExecutionBindingSelect } from "../../components/provider/ExecutionBindingSelect";
import { artifactContentUrl } from "../../lib/api";
import { ASSET_KIND_LABEL } from "../../lib/assetLabels";
import { nodeRunStatusLabel } from "../../lib/runLabels";
import { queryKeys } from "../../lib/queryKeys";
import { AddArtifactToAssetDialog } from "./AddArtifactToAssetDialog";
import {
  assetDecisionKey,
  createAssetDraft,
  listAssetProduction,
  listAssetProductionGoals,
  previewAssetProduction,
  submitAssetProduction,
  type AssetRead,
  type AssetPlanInput,
  type AssetPlan,
} from "./api";
import { productionGoalUnavailable, type ProductionPlanRef } from "../director/api";
import { ProductionGoalSelect } from "../director/ProductionGoalSelect";

export function NewAssetSetting({
  projectId,
  initialKind,
  onClose,
  onCreated,
}: {
  projectId: string;
  initialKind?: string;
  onClose: () => void;
  onCreated: (asset: AssetRead) => void;
}) {
  const [name, setName] = useState(""),
    [kind, setKind] = useState(initialKind || "character"),
    [key, setKey] = useState(assetDecisionKey);
  const create = useMutation({
    mutationFn: () => createAssetDraft(projectId, key, name.trim(), kind),
    retry: false,
    onSuccess: onCreated,
  });
  return (
    <Dialog
      title="新建素材设定"
      open
      onClose={() => {
        if (!create.isPending) onClose();
      }}
      actions={
        <>
          <Button disabled={create.isPending} onClick={onClose}>
            取消
          </Button>
          <Button disabled={!name.trim() || create.isPending} onClick={() => create.mutate()}>
            保存设定草稿
          </Button>
        </>
      }
    >
      <Field>
        <span>素材名称</span>
        <Input
          value={name}
          maxLength={160}
          disabled={create.isPending}
          onChange={(e) => {
            setName(e.target.value);
            setKey(assetDecisionKey());
          }}
        />
      </Field>
      <Field>
        <span>素材类别</span>
        <Select
          value={kind}
          disabled={create.isPending}
          onChange={(v) => {
            setKind(v);
            setKey(assetDecisionKey());
          }}
          options={Object.entries(ASSET_KIND_LABEL).map(([value, label]) => ({ value, label }))}
        />
      </Field>
      {create.isError && <p role="alert">{create.error.message}</p>}
    </Dialog>
  );
}

export function AssetProductionPanel({
  projectId,
  asset,
}: {
  projectId: string;
  asset: AssetRead;
}) {
  const client = useQueryClient();
  const [text, setText] = useState("");
  const [bindingId, setBindingId] = useState("");
  const [voiceId, setVoiceId] = useState("");
  const [preview, setPreview] = useState<{ input: AssetPlanInput; plan: AssetPlan } | null>(null);
  const [selectedOutput, setSelectedOutput] = useState<{
    artifactId: string;
    kind?: string | null;
  } | null>(null);
  const voice = asset.kind === "audio",
    video = asset.kind === "video",
    media = voice ? "语音" : video ? "视频" : "图片";
  const key = ["asset-production", projectId, asset.id];
  const history = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => listAssetProduction(projectId, asset.id, signal),
    retry: false,
    refetchInterval: (q) =>
      q.state.data?.some((row) => ["queued", "running", "leased", "submitted"].includes(row.status))
        ? 2500
        : false,
  });
  const input: AssetPlanInput = voice
    ? {
        stage: "asset_voice",
        request: {
          expected_asset_version: asset.version,
          text: text.trim(),
          ...(bindingId
            ? {
                requested_binding_id: bindingId,
                voice_options_for_binding_id: bindingId,
                voice_options: { voice_id: voiceId.trim() },
              }
            : {}),
        },
      }
    : video
      ? {
          stage: "asset_video",
          request: {
            expected_asset_version: asset.version,
            requirements: { schema_version: 1, summary: text.trim() },
            mode_id: "text_to_video",
            ...(bindingId ? { requested_binding_id: bindingId } : {}),
          },
        }
      : {
          stage: "asset_image",
          request: {
            expected_asset_version: asset.version,
            requirements: { schema_version: 1, summary: text.trim() },
            mode_id: "text_to_image",
            ...(bindingId ? { requested_binding_id: bindingId } : {}),
            operation: "image_generate",
            output_count: 1,
          },
        };
  const show = preview && JSON.stringify(input) === JSON.stringify(preview.input) ? preview : null;
  const [deliveryPlan, setDeliveryPlan] = useState<ProductionPlanRef>();
  const productionGoals = useQuery({
    queryKey: ["asset-production-goals", projectId, asset.id],
    queryFn: ({ signal }) => listAssetProductionGoals(projectId, asset.id, signal),
    enabled: Boolean(show),
    retry: false,
  });
  const unavailableGoal = productionGoalUnavailable(deliveryPlan, productionGoals.data);
  const planQuery = useMutation({
    mutationFn: async (decision: AssetPlanInput) => ({
      input: decision,
      plan: await previewAssetProduction(projectId, asset.id, decision),
    }),
    retry: false,
    onSuccess: (value) => setPreview(value),
  });
  const send = useMutation({
    mutationFn: () => {
      if (!show || show.plan.egress.blockers.length || unavailableGoal)
        throw Error("请先重新预览并核对许可");
      return submitAssetProduction(projectId, asset.id, show.input, show.plan, deliveryPlan);
    },
    retry: false,
    onSettled: () => {
      void client.invalidateQueries({ queryKey: key });
    },
    onSuccess: () => {
      setPreview(null);
      setBindingId("");
      setVoiceId("");
      setDeliveryPlan(undefined);
    },
  });
  return (
    <section aria-label={media + "制作"}>
      <ExecutionBindingSelect
        kind={voice ? "voice" : video ? "video" : "image"}
        bindingId={bindingId}
        voiceId={voiceId}
        disabled={send.isPending || planQuery.isPending}
        onChange={(id) => {
          setBindingId(id);
          setVoiceId("");
          setPreview(null);
          send.reset();
        }}
        onVoiceChange={(id) => {
          setVoiceId(id);
          setPreview(null);
          send.reset();
        }}
      />
      <Field>
        <span>{voice ? "配音文字" : media + "制作要求"}</span>
        <Textarea
          rows={3}
          value={text}
          disabled={send.isPending}
          maxLength={voice ? 64000 : 16000}
          onChange={(e) => {
            setText(e.target.value);
            setPreview(null);
            send.reset();
          }}
        />
      </Field>
      <Button
        disabled={
          !text.trim() ||
          (voice && !!bindingId && !voiceId.trim()) ||
          planQuery.isPending ||
          send.isPending
        }
        onClick={() => planQuery.mutate(input)}
      >
        预览{media}制作
      </Button>
      {planQuery.error && <p role="alert">{planQuery.error.message}</p>}
      {show && (
        <section aria-label="素材制作预览">
          <ProductionGoalSelect
            goals={productionGoals.data ?? []}
            value={deliveryPlan}
            onChange={setDeliveryPlan}
            standaloneLabel="只制作此素材"
          />
          <p>
            {show.plan.model_id} · 最多 {show.plan.max_provider_operations}{" "}
            次模型请求。费用按该模型的账号规则结算。
          </p>
          <p>{"prompt" in show.plan ? show.plan.prompt : show.plan.text}</p>
          {"segments" in show.plan && show.plan.segments && show.plan.requires_concat && (
            <p>分为 {show.plan.segments.length} 段，完成后在本地拼接。</p>
          )}
          {"voice_options" in show.plan && show.plan.voice_options && (
            <p>音色：{String(show.plan.voice_options.voice_id ?? "")}</p>
          )}
          <EgressSummary egress={show.plan.egress} />
          <Button
            disabled={
              !!show.plan.egress.blockers.length ||
              send.isPending ||
              productionGoals.isPending ||
              unavailableGoal
            }
            onClick={() => send.mutate()}
          >
            确认按此预览生成{media}
          </Button>
        </section>
      )}
      {send.error && <p role="alert">{send.error.message}。可刷新制作记录核对原任务。</p>}
      {send.data && <p role="status">制作请求已受理。</p>}
      <h4>制作记录</h4>
      <Button disabled={history.isFetching} onClick={() => void history.refetch()}>
        刷新制作记录
      </Button>
      {history.isError && <p role="alert">{history.error.message}</p>}
      {history.data?.length === 0 && <p>尚无制作记录。</p>}
      <ul>
        {history.data?.map((row) => (
          <li key={row.node_run_id}>
            <span>
              第 {row.attempt_no} 次 · {nodeRunStatusLabel(row.status)}
            </span>
            {row.result_artifact_id && (
              <>
                <a
                  href={artifactContentUrl(projectId, row.result_artifact_id)}
                  target="_blank"
                  rel="noreferrer"
                >
                  打开生成结果
                </a>
                <Button
                  onClick={() =>
                    setSelectedOutput({
                      artifactId: row.result_artifact_id!,
                      kind: row.media_kind,
                    })
                  }
                >
                  采纳为素材
                </Button>
              </>
            )}
          </li>
        ))}
      </ul>
      {selectedOutput && (
        <AddArtifactToAssetDialog
          projectId={projectId}
          artifactId={selectedOutput.artifactId}
          artifactType={selectedOutput.kind}
          defaultName={`${asset.name.slice(0, 156)} 成品`}
          defaultKind={asset.kind}
          sourceLabel={asset.name}
          sourceAsset={asset}
          onCreated={async (receipt) => {
            await Promise.all([
              client.invalidateQueries({ queryKey: queryKeys.asset.root(projectId) }),
              client.invalidateQueries({
                queryKey: queryKeys.asset.versions(projectId, receipt.asset_id),
              }),
              client.invalidateQueries({
                queryKey: queryKeys.asset.card(projectId, receipt.asset_id),
              }),
              client.invalidateQueries({ queryKey: queryKeys.director.goals(projectId) }),
            ]);
          }}
          onClose={() => setSelectedOutput(null)}
        />
      )}
    </section>
  );
}
