export const DIRECTOR_TURN_EVENT = "director.turn.v1";
export const WORKSPACE_RECOVERY_INTERVAL_MS = 5000;

type WorkspaceEvent =
  { kind: "open" } | { kind: "fallback" } | { kind: "director"; data: Record<string, unknown> };
type Listener = (event: WorkspaceEvent) => void;
type WorkspaceEvents = {
  connected: boolean;
  listeners: Set<Listener>;
  timer?: ReturnType<typeof setInterval>;
};
const workspaces = new Map<string, WorkspaceEvents>();

function channel(workspaceId: string): WorkspaceEvents {
  let value = workspaces.get(workspaceId);
  if (!value) {
    value = { connected: false, listeners: new Set() };
    workspaces.set(workspaceId, value);
  }
  return value;
}

function updateRecovery(events: WorkspaceEvents) {
  if (events.connected || events.listeners.size === 0) {
    clearInterval(events.timer);
    events.timer = undefined;
  } else {
    events.timer ??= setInterval(() => {
      for (const listener of events.listeners) listener({ kind: "fallback" });
    }, WORKSPACE_RECOVERY_INTERVAL_MS);
  }
}

export function setWorkspaceEventsConnected(workspaceId: string, connected: boolean) {
  const events = channel(workspaceId);
  events.connected = connected;
  updateRecovery(events);
  if (connected) for (const listener of events.listeners) listener({ kind: "open" });
  if (!connected && !events.listeners.size) workspaces.delete(workspaceId);
}

export function publishDirectorWorkspaceEvent(workspaceId: string, event: MessageEvent<string>) {
  const events = workspaces.get(workspaceId);
  if (!events?.listeners.size) return;
  let data: Record<string, unknown>;
  try {
    data = JSON.parse(event.data);
  } catch {
    return;
  }
  if (!data || data.workspace_id !== workspaceId) return;
  for (const listener of events.listeners) listener({ kind: "director", data });
}

export function subscribeWorkspaceEvents(workspaceId: string, listener: Listener) {
  const events = channel(workspaceId);
  events.listeners.add(listener);
  updateRecovery(events);
  if (events.connected) listener({ kind: "open" });
  return () => {
    events.listeners.delete(listener);
    updateRecovery(events);
    if (!events.connected && !events.listeners.size) workspaces.delete(workspaceId);
  };
}
