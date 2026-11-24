import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRef, useState, useSyncExternalStore } from "react";

import { ApiError } from "../../lib/api";
import {
  getSelectedWorkspaceId,
  subscribeSelectedWorkspaceId,
} from "../../lib/navigationPreferences";
import { queryKeys } from "../../lib/queryKeys";
import { fetchCurrentUser } from "../access/api";
import {
  fetchAssetAdoptionEligibility,
  type AssetAdoptionEligibility,
  type AssetAdoptionReceiptRead,
  type AssetAdoptionTarget,
  type AssetPublicDisplay,
} from "./api";

export type AdoptionDecision = {
  requestKey: string;
  eligibility: AssetAdoptionEligibility;
  display?: AssetPublicDisplay;
};

function useAdoptionScope(projectId: string, enabled = true) {
  const user = useQuery({
    queryKey: queryKeys.auth.currentUser(),
    queryFn: fetchCurrentUser,
    enabled,
    staleTime: 0,
    refetchOnMount: "always",
    refetchOnWindowFocus: false,
    retry: false,
  });
  const workspaceId = useSyncExternalStore(subscribeSelectedWorkspaceId, getSelectedWorkspaceId);
  const account = user.isFetchedAfterMount && !user.isError && user.data?.id ? user.data.id : null;
  const scope = account ? [account, workspaceId ?? "", projectId] : null;
  return { user, scope };
}

function adoptionStorageKey(scope: string[] | null, target: AssetAdoptionTarget): string | null {
  if (!scope) return null;
  const subject =
    "artifact_id" in target
      ? ["artifact", target.artifact_id]
      : ["version", target.asset_version_id];
  return `df:asset-adoption:${[...scope, ...subject].map(encodeURIComponent).join(":")}`;
}

function readDecision<T extends AdoptionDecision>(key: string | null): T | null {
  if (!key) return null;
  try {
    const value: T | null = JSON.parse(sessionStorage.getItem(key) ?? "null");
    return value &&
      typeof value.requestKey === "string" &&
      value.requestKey &&
      typeof value.eligibility?.eligibility_fingerprint === "string"
      ? value
      : null;
  } catch {
    return null;
  }
}

export function usePendingVersionAdoption(projectId: string, enabled: boolean) {
  const { scope } = useAdoptionScope(projectId, enabled);
  return (versionId: string) =>
    Boolean(readDecision(adoptionStorageKey(scope, { asset_version_id: versionId })));
}

function storeDecision(key: string | null, value: AdoptionDecision | null): boolean {
  if (!key) return false;
  try {
    if (value) sessionStorage.setItem(key, JSON.stringify(value));
    else sessionStorage.removeItem(key);
    return true;
  } catch {
    return false;
  }
}

function clearDecision(key: string | null, original: AdoptionDecision) {
  if (readDecision(key)?.requestKey === original.requestKey) storeDecision(key, null);
}

function decisionErrorCode(error: ApiError): string {
  return typeof error.details.code === "string" ? error.details.code : error.code;
}

const accessLost = new Set([401, 403, 404]);

// These domain replies are produced after checking for the original receipt.
const knownRejectionAfterLookup = new Set([
  "PUBLIC_DISPLAY_REQUIRED",
  "PUBLIC_DISPLAY_NOT_APPLICABLE",
  "ASSET_ADOPTION_ELIGIBILITY_CHANGED",
  "ASSET_ADOPTION_ELIGIBILITY_REQUIRED",
  "ASSET_STALE_VERSION",
  "ASSET_VERSION_ALREADY_ADOPTED",
]);

function isDefiniteAdoptionRejection(error: ApiError, replay: boolean): boolean {
  if (replay) {
    return !accessLost.has(error.status) && knownRejectionAfterLookup.has(decisionErrorCode(error));
  }
  return (
    error.details.request_accepted === false ||
    [400, 401, 403, 404, 409, 422].includes(error.status)
  );
}

function rejectionText(error: ApiError): string {
  const code = decisionErrorCode(error);
  switch (code) {
    case "PUBLIC_DISPLAY_REQUIRED":
    case "PUBLIC_DISPLAY_NOT_APPLICABLE":
    case "ASSET_ADOPTION_ELIGIBILITY_CHANGED":
    case "ASSET_ADOPTION_ELIGIBILITY_REQUIRED":
      return "可登记范围已变化。请重新核对预览，再确认采用。";
    case "PUBLIC_DISPLAY_INVALID":
      return "库中展示信息不符合要求。请检查名称、说明和标签。";
    case "ASSET_STALE_VERSION":
      return "项目素材已有更新。请打开最新版本后再采用。";
    case "ASSET_VERSION_ALREADY_ADOPTED":
      return "这个版本已经采用。请查看当前正式版本和公共资产库。";
    default:
      if (error.status === 409 && /already exists/i.test(error.message)) {
        return "项目中已有同一类型的同名资产，请修改项目内名称。";
      }
      if (error.status === 401 || error.status === 403) {
        return "当前账号无权采用此素材。请核对账号及工作区。";
      }
      return "此次采用未完成。请核对项目素材状态后重试。";
  }
}

export function useAssetAdoption<T extends AdoptionDecision>({
  projectId,
  target,
  commit,
  onSuccess,
  onRejected,
}: {
  projectId: string;
  target: AssetAdoptionTarget;
  commit: (decision: T) => Promise<AssetAdoptionReceiptRead>;
  onSuccess: (receipt: AssetAdoptionReceiptRead, decision: T) => void;
  onRejected: (decision: T) => void;
}) {
  const client = useQueryClient();
  const { user, scope } = useAdoptionScope(projectId);
  const storageKey = adoptionStorageKey(scope, target);
  const currentScope = useRef(storageKey);
  currentScope.current = storageKey;
  const submitting = useRef(false);
  const [attempt, setAttempt] = useState<{
    storageKey: string | null;
    decision: T | null;
    persisted: boolean;
  } | null>(null);
  const [rejection, setRejection] = useState<string | null>(null);
  const [versionChanged, setVersionChanged] = useState(false);
  const currentAttempt = attempt?.storageKey === storageKey ? attempt : null;
  const pending = currentAttempt ? currentAttempt.decision : readDecision<T>(storageKey);
  const preview = useQuery({
    queryKey: queryKeys.asset.adoptionEligibility(storageKey),
    queryFn: ({ signal }) => fetchAssetAdoptionEligibility(projectId, target, signal),
    enabled: Boolean(scope),
    retry: false,
  });
  const mutation = useMutation({
    mutationFn: ({ decision }: { decision: T; storageKey: string | null; replay: boolean }) =>
      commit(decision),
    retry: false,
    onSuccess: (receipt, submitted) => {
      clearDecision(submitted.storageKey, submitted.decision);
      if (currentScope.current !== submitted.storageKey) return;
      setAttempt({ storageKey: submitted.storageKey, decision: null, persisted: false });
      if (receipt.publication_id)
        void client.invalidateQueries({ queryKey: queryKeys.asset.publicLibraryRoot() });
      onSuccess(receipt, submitted.decision);
    },
    onError: (error, submitted) => {
      if (!(error instanceof ApiError)) return;
      if (isDefiniteAdoptionRejection(error, submitted.replay)) {
        clearDecision(submitted.storageKey, submitted.decision);
        if (currentScope.current !== submitted.storageKey) return;
        setAttempt({ storageKey: submitted.storageKey, decision: null, persisted: false });
        setRejection(rejectionText(error));
        onRejected(submitted.decision);
        if (
          ["ASSET_STALE_VERSION", "ASSET_VERSION_ALREADY_ADOPTED"].includes(
            decisionErrorCode(error),
          )
        ) {
          setVersionChanged(true);
          void client.invalidateQueries({ queryKey: queryKeys.asset.root(projectId) });
          void client.invalidateQueries({ queryKey: queryKeys.asset.versionsRoot(projectId) });
        }
        void preview.refetch();
      } else if (currentScope.current === submitted.storageKey && accessLost.has(error.status)) {
        setRejection("采用结果仍待核对。请用原账号和工作区重新访问，再核对本次采用。");
      }
    },
    onSettled: () => {
      submitting.current = false;
    },
  });
  const submit = (decision: T) => {
    if (!storageKey || submitting.current) return;
    submitting.current = true;
    const original = pending ?? decision;
    setRejection(null);
    setAttempt({
      storageKey,
      decision: original,
      persisted: storeDecision(storageKey, original),
    });
    mutation.mutate({ decision: original, storageKey, replay: Boolean(pending) });
  };
  return {
    busy: mutation.isPending,
    canClose: !mutation.isPending && (!pending || currentAttempt?.persisted !== false),
    eligibility: !preview.isFetching && !preview.isError ? preview.data : undefined,
    loading: !user.isFetchedAfterMount || user.isPending || preview.isFetching,
    previewError:
      user.isError || (user.isFetchedAfterMount && !scope)
        ? "账号身份未确认，请重新登录后查看登记范围。"
        : preview.isError
          ? "无法读取素材的登记范围，请重试。"
          : null,
    retryPreview: () => {
      if (!user.data) void user.refetch();
      else void preview.refetch();
    },
    pending,
    rejection,
    versionChanged,
    submit,
  };
}
