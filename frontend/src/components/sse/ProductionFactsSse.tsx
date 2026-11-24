import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { fetchCurrentUser } from "../../features/access/api";
import { Button } from "../ui";
import { ApiError, openEventStream } from "../../lib/api";
import {
  parseProductionChange,
  productionQueryAffected,
  type ProductionChange,
} from "./productionInvalidation";

const PRODUCTION_FACTS_TOPIC = "production.facts.v1";
export const PRODUCTION_EVENT_BATCH_MS = 150;

export type ProductionFactsSseProps = { workspaceId: string | null };

/** Coalesce bursts and re-read only affected committed production projections. */
export function ProductionFactsSse({ workspaceId }: ProductionFactsSseProps) {
  return workspaceId ? <WorkspaceStream key={workspaceId} workspaceId={workspaceId} /> : null;
}

function WorkspaceStream({ workspaceId }: { workspaceId: string }) {
  const queryClient = useQueryClient();
  const [reconnect, setReconnect] = useState(0);
  const [disconnected, setDisconnected] = useState(false);
  const missed = useRef(false);
  useEffect(() => {
    if (!workspaceId) return;
    const source = openEventStream(workspaceId);
    if (!source) return;
    function refreshCurrent() {
      const projectId = window.location.pathname.match(/^\/projects\/([^/]+)/)?.[1];
      const changes: ProductionChange[] = projectId
        ? [
            { projectId, workspaceId, kind: "unknown" },
            { projectId, workspaceId, kind: "project_changed" },
          ]
        : [];
      void queryClient.invalidateQueries(
        {
          type: "active",
          predicate: (q) =>
            (q.queryKey[0] === "workspace-projects" && q.queryKey[1] === workspaceId) ||
            productionQueryAffected(q, changes),
        },
        { cancelRefetch: true },
      );
    }
    const onOpen = () => {
      if (missed.current) refreshCurrent();
      missed.current = false;
      setDisconnected(false);
    };
    const onError = () => {
      if (!missed.current) {
        void fetchCurrentUser().catch((error: unknown) => {
          if (error instanceof ApiError && error.code === "UNAUTHORIZED") {
            // The login screen owns authentication feedback. A remembered
            // workspace alone cannot establish an authenticated subscription.
            source.close();
            setDisconnected(false);
          }
        });
      }
      missed.current = true;
      setDisconnected(true);
    };
    source.addEventListener("open", onOpen);
    source.addEventListener("error", onError);
    const pending = new Map<string, ProductionChange>();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const flush = () => {
      timer = undefined;
      const changes = [...pending.values()];
      pending.clear();
      void queryClient.invalidateQueries(
        { predicate: (query) => productionQueryAffected(query, changes) },
        // A busy stream must not repeatedly abort an in-flight fact read.
        { cancelRefetch: false },
      );
    };
    const onProductionFacts = (event: Event) => {
      let data: unknown;
      try {
        data = JSON.parse((event as MessageEvent<string>).data) as unknown;
      } catch {
        return;
      }
      const change = parseProductionChange(data, workspaceId);
      if (!change) return;
      pending.set(JSON.stringify([change.projectId, change.kind, change.shotId]), change);
      // A fixed window (not a resetting debounce) cannot starve a busy project.
      timer ??= setTimeout(flush, PRODUCTION_EVENT_BATCH_MS);
    };
    source.addEventListener(PRODUCTION_FACTS_TOPIC, onProductionFacts);
    return () => {
      if (timer !== undefined) clearTimeout(timer);
      pending.clear();
      source.removeEventListener(PRODUCTION_FACTS_TOPIC, onProductionFacts);
      source.removeEventListener("open", onOpen);
      source.removeEventListener("error", onError);
      source.close();
    };
  }, [queryClient, workspaceId, reconnect]);
  return disconnected ? (
    <div role="status" className="df-section-actions">
      制作状态连接中断，恢复连接后将刷新进度。
      <Button tone="ghost" onClick={() => setReconnect((v) => v + 1)}>
        重新连接
      </Button>
    </div>
  ) : null;
}
