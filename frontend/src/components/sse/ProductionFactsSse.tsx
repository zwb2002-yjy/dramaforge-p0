import { useQueryClient, type QueryFilters } from "@tanstack/react-query";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { fetchCurrentUser } from "../../features/access/api";
import { Button } from "../ui";
import { ApiError, openEventStream } from "../../lib/api";
import {
  DIRECTOR_TURN_EVENT,
  publishDirectorWorkspaceEvent,
  setWorkspaceEventsConnected,
  subscribeWorkspaceEvents,
} from "../../lib/workspaceEvents";
import {
  needsWorkspaceRecovery,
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
  const statusRef = useRef<HTMLDivElement>(null);
  const missed = useRef(false);
  useLayoutEffect(() => {
    const status = statusRef.current;
    const app = status?.parentElement;
    if (!status || !app) return;
    const updateHeight = () =>
      app.style.setProperty("--df-production-stream-status-height", `${status.offsetHeight}px`);
    // The workbench's sticky bars reserve the notice's measured, wrapping height.
    const observer =
      typeof ResizeObserver === "undefined" ? null : new ResizeObserver(updateHeight);
    updateHeight();
    observer?.observe(status);
    return () => {
      observer?.disconnect();
      app.style.removeProperty("--df-production-stream-status-height");
    };
  }, [disconnected]);
  useEffect(() => {
    if (!workspaceId) return;
    const currentProject = () => window.location.pathname.match(/^\/projects\/([^/]+)/)?.[1];
    const pending = new Map<string, ProductionChange>();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let disposed = false;
    const followup = new Set<string>();
    async function refreshFacts(filters: QueryFilters) {
      const busy = queryClient
        .getQueryCache()
        .findAll({ ...filters, type: "active", fetchStatus: "fetching" })
        .filter((query) => !followup.has(query.queryHash));
      for (const query of busy) followup.add(query.queryHash);
      const refresh = queryClient.invalidateQueries(filters, { cancelRefetch: false });
      await Promise.all(
        busy.map(async (query) => {
          try {
            await query.promise;
          } catch {
            // A failed original read still needs the trailing refresh.
          } finally {
            followup.delete(query.queryHash);
          }
          if (!disposed) {
            void queryClient.invalidateQueries(
              { queryKey: query.queryKey, exact: true },
              { cancelRefetch: false },
            );
          }
        }),
      );
      await refresh;
    }
    const flush = () => {
      timer = undefined;
      const changes = [...pending.values()];
      pending.clear();
      void refreshFacts({ predicate: (query) => productionQueryAffected(query, changes) });
    };
    const unsubscribe = subscribeWorkspaceEvents(workspaceId, (event) => {
      if (event.kind === "director" && event.data.kind === "state_changed") {
        const projectId = event.data.project_id;
        if (typeof projectId === "string") {
          pending.set(`director:${projectId}`, { projectId, kind: "director_turn_changed" });
          timer ??= setTimeout(flush, PRODUCTION_EVENT_BATCH_MS);
        }
      }
      if (event.kind !== "fallback") return;
      const projectId = currentProject();
      if (projectId) {
        void refreshFacts({
          type: "active",
          predicate: (query) => needsWorkspaceRecovery(query, projectId),
        });
      }
    });
    const source = openEventStream(workspaceId);
    if (!source) return unsubscribe;
    function refreshCurrent() {
      const projectId = currentProject();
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
      setWorkspaceEventsConnected(workspaceId, true);
      if (missed.current) refreshCurrent();
      missed.current = false;
      setDisconnected(false);
    };
    const onError = () => {
      setWorkspaceEventsConnected(workspaceId, false);
      if (!missed.current) {
        void fetchCurrentUser().catch((error: unknown) => {
          if (error instanceof ApiError && error.code === "UNAUTHORIZED") {
            // The login screen owns authentication feedback. A remembered
            // workspace alone cannot establish an authenticated subscription.
            source.close();
            unsubscribe();
            setDisconnected(false);
          }
        });
      }
      missed.current = true;
      setDisconnected(true);
    };
    source.addEventListener("open", onOpen);
    source.addEventListener("error", onError);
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
    const onDirector = (event: Event) => {
      publishDirectorWorkspaceEvent(workspaceId, event as MessageEvent<string>);
    };
    source.addEventListener(DIRECTOR_TURN_EVENT, onDirector);
    source.addEventListener(PRODUCTION_FACTS_TOPIC, onProductionFacts);
    return () => {
      disposed = true;
      if (timer !== undefined) clearTimeout(timer);
      pending.clear();
      source.removeEventListener(PRODUCTION_FACTS_TOPIC, onProductionFacts);
      source.removeEventListener("open", onOpen);
      source.removeEventListener("error", onError);
      source.removeEventListener(DIRECTOR_TURN_EVENT, onDirector);
      unsubscribe();
      setWorkspaceEventsConnected(workspaceId, false);
      source.close();
    };
  }, [queryClient, workspaceId, reconnect]);
  return disconnected ? (
    <div ref={statusRef} role="status" className="df-section-actions df-production-stream-status">
      制作状态连接中断，恢复连接后将刷新进度。
      <Button tone="ghost" onClick={() => setReconnect((v) => v + 1)}>
        重新连接
      </Button>
    </div>
  ) : null;
}
