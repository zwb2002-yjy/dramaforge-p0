import { useState } from "react";

import { Alert, Button, Dialog } from "../../components/ui";
import { AssetAdoptionPreview } from "./AssetAdoptionPreview";
import {
  draftFromPublicDisplay,
  emptyPublicDisplay,
  publicDisplayFromDraft,
} from "./adoptionDisplay";
import { assetDecisionKey, promoteAssetVersion, type AssetAdoptionReceiptRead } from "./api";
import { useAssetAdoption, type AdoptionDecision } from "./useAssetAdoption";

type PromoteDecision = AdoptionDecision & {
  expectedVersion: number;
};

export function PromoteAssetVersionDialog({
  projectId,
  assetId,
  versionId,
  versionName,
  assetVersion,
  onAdopted,
  onClose: onClosed,
}: {
  projectId: string;
  assetId: string;
  versionId: string;
  versionName: string;
  assetVersion: number;
  onAdopted: (receipt: AssetAdoptionReceiptRead, restricted: boolean) => void;
  onClose: () => void;
}) {
  const [open, setOpen] = useState(true);
  const [publicDraft, setPublicDraft] = useState(emptyPublicDisplay);
  const adoption = useAssetAdoption<PromoteDecision>({
    projectId,
    target: { asset_version_id: versionId },
    commit: ({ requestKey, expectedVersion, display, eligibility }) =>
      promoteAssetVersion(projectId, assetId, versionId, {
        request_key: requestKey,
        expected_asset_version: expectedVersion,
        ...(display && {
          public_display: display,
          eligibility_fingerprint: eligibility.eligibility_fingerprint,
        }),
      }),
    onSuccess: (receipt, decision) => {
      onAdopted(receipt, decision.eligibility.status === "restricted");
      setOpen(false);
    },
    onRejected: ({ display }) => {
      if (display) setPublicDraft(draftFromPublicDisplay(display));
    },
  });
  const pending = adoption.pending;
  const display = publicDisplayFromDraft(publicDraft);
  const registration = adoption.eligibility && adoption.eligibility.status !== "private";
  const canSubmit = Boolean(
    pending || (!adoption.versionChanged && adoption.eligibility && (!registration || display)),
  );
  const close = () => {
    if (adoption.canClose) setOpen(false);
  };

  return (
    <Dialog
      open={open}
      title="采用素材版本"
      testId="asset-version-adoption-dialog"
      onClose={close}
      afterClose={onClosed}
    >
      <p>采用「{versionName}」作为本项目的正式版本。</p>
      <AssetAdoptionPreview
        eligibility={pending?.eligibility ?? adoption.eligibility}
        loading={!pending && adoption.loading}
        error={pending ? null : adoption.previewError}
        retry={adoption.retryPreview}
        draft={publicDraft}
        onChange={setPublicDraft}
        locked={adoption.busy || Boolean(pending)}
        originalDisplay={pending?.display}
      />
      {(adoption.rejection || (pending && !adoption.busy)) && (
        <Alert
          role="alert"
          type={pending ? "warning" : "error"}
          showIcon
          description={adoption.rejection ?? "采用结果待核对。核对会沿用本次已确认的内容。"}
        />
      )}
      <div className="qc-unsaved-actions">
        <Button type="button" tone="default" disabled={!adoption.canClose} onClick={close}>
          {pending ? "关闭" : "取消"}
        </Button>
        <Button
          type="button"
          data-testid="asset-version-adoption-confirm"
          disabled={adoption.busy || !canSubmit}
          onClick={() => {
            if (pending) adoption.submit(pending);
            else if (adoption.eligibility && canSubmit) {
              adoption.submit({
                requestKey: assetDecisionKey(),
                eligibility: adoption.eligibility,
                expectedVersion: assetVersion,
                display: registration ? (display ?? undefined) : undefined,
              });
            }
          }}
        >
          {pending
            ? "核对本次采用"
            : registration
              ? "采用并登记到公共资产库"
              : "采用为项目正式版本"}
        </Button>
      </div>
    </Dialog>
  );
}
