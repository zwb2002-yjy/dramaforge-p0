import { Button, Dialog, Field, Input, Select, Alert, SegmentedControl } from "../../components/ui";
import { useMutation } from "@tanstack/react-query";
import { useState } from "react";

import { assetKindLabel } from "../../lib/assetLabels";
import { AssetAdoptionPreview } from "./AssetAdoptionPreview";
import {
  draftFromPublicDisplay,
  emptyPublicDisplay,
  publicDisplayFromDraft,
} from "./adoptionDisplay";
import {
  assetKindsForArtifactType,
  createAssetFromArtifact,
  createShotReference,
  roleLabel,
  rolesForAssetKind,
  type AssetAdoptionReceiptRead,
  type AssetRead,
} from "./api";
import { useAssetAdoption, type AdoptionDecision } from "./useAssetAdoption";

type AddArtifactToAssetDialogProps = {
  projectId: string;
  /** Immutable Artifact being added; never re-resolved from "current formal". */
  artifactId: string;
  /** Default card name, normally the Shot's character or scene name. */
  defaultName: string;
  /** Asset kind proposed from the artifact type. */
  defaultKind: string;
  /** Media type of the Artifact, which bounds the kinds it may become. */
  artifactType?: string | null;
  /** Human-readable provenance shown before the explicit confirmation. */
  sourceLabel: string;
  /** Shot that may be bound to the new asset version afterwards. */
  shotId?: string | null;
  sourceAsset?: Pick<AssetRead, "id" | "name" | "kind" | "version">;
  onCreated?: (receipt: AssetAdoptionReceiptRead, displayName: string) => void | Promise<void>;
  onClose: () => void;
};

type CreateDecision = AdoptionDecision & {
  local: Parameters<typeof createAssetFromArtifact>[1];
};

/**
 * Explicit "generated Artifact becomes an Asset" confirmation dialog.
 *
 * Creation is one action; binding the new version to a Shot is a second,
 * separate action. Neither happens on its own.
 */
export function AddArtifactToAssetDialog({
  projectId,
  artifactId,
  defaultName,
  defaultKind,
  artifactType,
  sourceLabel,
  shotId,
  sourceAsset,
  onCreated,
  onClose: onClosed,
}: AddArtifactToAssetDialogProps) {
  const [open, setOpen] = useState(true);
  // Only kinds this Artifact may actually become: the server refuses the rest,
  // and a late refusal after an explicit confirmation is a dead end.
  const allowedKinds = assetKindsForArtifactType(artifactType);
  const initialKind = allowedKinds.includes(defaultKind)
    ? defaultKind
    : (allowedKinds[0] ?? defaultKind);
  const [originalAsset] = useState(() =>
    sourceAsset && allowedKinds.includes(sourceAsset.kind) ? sourceAsset : undefined,
  );
  const [destination, setDestination] = useState<"version" | "new">(
    originalAsset ? "version" : "new",
  );
  const [name, setName] = useState(defaultName);
  const [kind, setKind] = useState(initialKind);
  const [referenceRole, setReferenceRole] = useState(
    rolesForAssetKind(initialKind)[0] ?? "primary",
  );
  const [description, setDescription] = useState("");
  const [publicDraft, setPublicDraft] = useState(emptyPublicDisplay);
  const [created, setCreated] = useState<{
    receipt: AssetAdoptionReceiptRead;
    decision: CreateDecision;
  } | null>(null);
  const [bound, setBound] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const adoption = useAssetAdoption<CreateDecision>({
    projectId,
    target: { artifact_id: artifactId },
    commit: ({ local, requestKey, display, eligibility }) =>
      createAssetFromArtifact(
        projectId,
        local,
        requestKey,
        display
          ? {
              public_display: display,
              eligibility_fingerprint: eligibility.eligibility_fingerprint,
            }
          : undefined,
      ),
    onSuccess: (receipt, decision) => {
      setCreated({ receipt, decision });
      void onCreated?.(receipt, decision.local.name);
    },
    onRejected: ({ local, display }) => {
      setDestination(local.target_asset_id ? "version" : "new");
      if (!local.target_asset_id) {
        setName(local.name);
        setKind(local.kind);
      }
      setDescription(local.description ?? "");
      setReferenceRole(local.reference_role);
      if (display) setPublicDraft(draftFromPublicDisplay(display));
    },
  });
  const onClose = () => {
    if (adoption.canClose) setOpen(false);
  };
  const pending = adoption.pending;
  const locked = adoption.busy || Boolean(pending);
  const display = publicDisplayFromDraft(publicDraft);
  const registration = adoption.eligibility && adoption.eligibility.status !== "private";
  const target = destination === "version" ? originalAsset : undefined;
  const adoptingVersion = pending ? Boolean(pending.local.target_asset_id) : Boolean(target);
  const localName = pending?.local.name ?? target?.name ?? name;
  const localKind = pending?.local.kind ?? target?.kind ?? kind;
  const roles = rolesForAssetKind(localKind);
  const localRole =
    pending?.local.reference_role ??
    (roles.includes(referenceRole) ? referenceRole : (roles[0] ?? "primary"));
  const canSubmit = Boolean(
    pending ||
    (adoption.eligibility &&
      localName.trim() &&
      artifactId &&
      (!registration || display) &&
      (!adoptingVersion || !adoption.versionChanged)),
  );

  const bindMut = useMutation({
    mutationFn: async ({ receipt, decision }: NonNullable<typeof created>) => {
      if (!shotId) throw new Error("请先选择镜头，再绑定资产版本。");
      // Bind the exact Artifact this dialog turned into the asset ("direct
      // artifact"). AssetRead does not carry the current version id, and the
      // browser must not invent one; choosing "current formal" stays a separate
      // action the user can take later from the asset panel.
      return createShotReference(projectId, shotId, {
        purpose:
          decision.local.kind === "video"
            ? "action"
            : decision.local.kind === "audio"
              ? "audio_rhythm"
              : decision.local.kind === "scene"
                ? "scene_layout"
                : decision.local.kind === "character"
                  ? "identity"
                  : "generic_reference",
        asset_id: receipt.asset_id,
        artifact_id: artifactId,
        resolution_mode: "direct_artifact",
        label: decision.local.name,
      });
    },
    onSuccess: () => {
      setError(null);
      setBound(true);
    },
    onError: (cause: unknown) => {
      setError(cause instanceof Error ? cause.message : String(cause));
    },
  });

  return (
    <Dialog
      open={open}
      afterClose={onClosed}
      title="将生成结果加入资产"
      kicker="显式动作"
      testId="add-artifact-to-asset-dialog"
      onClose={onClose}
    >
      <p className="muted" data-testid="add-asset-source">
        来源：{sourceLabel} · 素材 {artifactId.slice(0, 8)}
      </p>

      {created ? (
        <div data-testid="add-asset-result" role="status">
          <p>
            {created.decision.local.target_asset_id
              ? `已保存「${created.decision.local.name}」的新正式版本。`
              : `已创建资产「${created.decision.local.name}」并采用该版本（revision ${created.receipt.accepted_asset_revision}）。`}
          </p>
          {created.receipt.publication_id && (
            <p>
              已登记到公共资产库。
              {created.decision.eligibility.status === "restricted" && "本次登记受限。"}
            </p>
          )}
          {shotId ? (
            <Button
              type="button"
              data-testid="add-asset-bind-shot"
              disabled={bound || bindMut.isPending}
              onClick={() => bindMut.mutate(created)}
            >
              {bound ? "已绑定到当前镜头" : "绑定到当前镜头"}
            </Button>
          ) : (
            <p className="muted">未选择镜头，本次不会自动绑定引用。</p>
          )}
          <div className="qc-unsaved-actions">
            <Button type="button" onClick={onClose} tone="default">
              完成
            </Button>
          </div>
        </div>
      ) : (
        <>
          {originalAsset && (
            <SegmentedControl
              label="保存位置"
              value={adoptingVersion ? "version" : "new"}
              options={[
                { value: "version", label: "保存为当前素材的新版本" },
                { value: "new", label: "新建素材" },
              ]}
              onChange={setDestination}
              disabled={locked}
            />
          )}
          {adoptingVersion ? (
            <p data-testid="asset-adoption-target">
              目标素材「{localName}」 · {assetKindLabel(localKind)}
            </p>
          ) : (
            <>
              <Field>
                资产名称
                <Input
                  aria-label="资产名称"
                  value={localName}
                  onChange={(event) => setName(event.target.value)}
                  disabled={locked}
                />
              </Field>
              <Field>
                资产类型
                <Select
                  aria-label="资产类型"
                  value={localKind}
                  onChange={(next) => {
                    setKind(next);
                    setReferenceRole(rolesForAssetKind(next)[0] ?? "primary");
                  }}
                  disabled={locked}
                >
                  {allowedKinds.map((option) => (
                    <option key={option} value={option}>
                      {option === "subtitle" ? "字幕" : assetKindLabel(option)}
                    </option>
                  ))}
                </Select>
              </Field>
            </>
          )}
          <Field>
            参考角色
            <Select
              aria-label="参考角色"
              value={localRole}
              onChange={(event) => setReferenceRole(event)}
              disabled={locked}
            >
              {roles.map((role) => (
                <option key={role} value={role}>
                  {roleLabel(role)}
                </option>
              ))}
            </Select>
          </Field>
          <Field>
            说明
            <Input
              aria-label="资产说明"
              value={pending?.local.description ?? description}
              onChange={(event) => setDescription(event.target.value)}
              disabled={locked}
            />
          </Field>

          <AssetAdoptionPreview
            eligibility={pending?.eligibility ?? adoption.eligibility}
            loading={!pending && adoption.loading}
            error={pending ? null : adoption.previewError}
            retry={adoption.retryPreview}
            draft={publicDraft}
            onChange={setPublicDraft}
            locked={locked}
            originalDisplay={pending?.display}
          />
          {(adoption.rejection || (pending && !adoption.busy)) && (
            <Alert
              data-testid="add-asset-error"
              role="alert"
              type={pending ? "warning" : "error"}
              showIcon
              description={adoption.rejection ?? "采用结果待核对。核对会沿用本次已确认的内容。"}
            />
          )}

          <div className="qc-unsaved-actions">
            <Button type="button" onClick={onClose} tone="default" disabled={!adoption.canClose}>
              {pending ? "关闭" : "取消"}
            </Button>
            <Button
              type="button"
              data-testid="add-asset-confirm"
              disabled={adoption.busy || !canSubmit}
              onClick={() => {
                if (pending) adoption.submit(pending);
                else if (adoption.eligibility && canSubmit) {
                  const local = {
                    kind: localKind,
                    name: target ? localName : localName.trim(),
                    artifact_id: artifactId,
                    description: description.trim(),
                    metadata: { source_artifact_id: artifactId },
                    reference_role: localRole,
                  };
                  adoption.submit({
                    requestKey: `asset-from-artifact:${globalThis.crypto.randomUUID()}`,
                    eligibility: adoption.eligibility,
                    local: target
                      ? {
                          ...local,
                          target_asset_id: target.id,
                          expected_asset_version: target.version,
                        }
                      : local,
                    display: registration ? (display ?? undefined) : undefined,
                  });
                }
              }}
            >
              {pending
                ? "核对本次采用"
                : registration
                  ? "采用并登记到公共资产库"
                  : adoptingVersion
                    ? "保存为项目正式版本"
                    : "创建资产并将此版本设为正式"}
            </Button>
          </div>
        </>
      )}

      {created && error && (
        <Alert
          data-testid="add-asset-error"
          role="alert"
          type="error"
          showIcon
          description={<>{error}</>}
        />
      )}
    </Dialog>
  );
}
