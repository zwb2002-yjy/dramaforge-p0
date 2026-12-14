import type { components } from "../../shared/api/generated";
import type { StudioMedia, StudioSubject } from "../../components/workstation/StudioSelection";

type Context = components["schemas"]["AgentUIContext"];
type Request = components["schemas"]["AgentRequest"];
type Target = Pick<Request, "ui_context" | "expected_versions">;

export function discussionTarget(
  subject: StudioSubject | null,
  media?: StudioMedia | null,
): Target {
  const refs = subject?.context.selected_refs ?? [];
  const episode = subject?.context.episode_id;
  return {
    ...((refs.length || episode || media) && {
      ui_context: {
        ...subject?.context,
        selected_refs: [
          ...refs,
          ...(media && !refs.some((ref) => ref.kind === "shot")
            ? [{ kind: "shot" as const, id: media.shotId }]
            : []),
          ...(media ? [{ kind: "artifact" as const, id: media.id }] : []),
        ],
      },
    }),
    ...(subject?.expectedVersions && { expected_versions: subject.expectedVersions }),
  };
}

function references(context?: Context | null) {
  return (context?.selected_refs ?? []).map(({ kind, id }) => `${kind}:${id}`).sort();
}

export function sameTarget(
  target: Target,
  context: Context | null | undefined,
  versions: Record<string, unknown>,
) {
  const current = target.expected_versions ?? {};
  return (
    (context?.episode_id ?? null) === (target.ui_context?.episode_id ?? null) &&
    JSON.stringify(references(context)) === JSON.stringify(references(target.ui_context)) &&
    Object.keys(versions).length === Object.keys(current).length &&
    Object.entries(current).every(([id, version]) => versions[id] === version)
  );
}

/** Only the closing message of the verified, current project turn may offer a reply. */
export function questionTarget(
  projectId: string,
  threadId: string | null,
  thread: components["schemas"]["DirectorAgentThreadRead"] | undefined,
  turn: components["schemas"]["DirectorTurnRead"] | null,
  subject: StudioSubject | null,
  media?: StudioMedia | null,
): Target | null {
  const last = thread?.messages?.at(-1);
  if (
    !thread ||
    thread.id !== threadId ||
    thread.scope_type !== "project" ||
    thread.scope_entity_id !== projectId ||
    thread.has_more ||
    !last?.question ||
    last.role !== "assistant" ||
    !last.id ||
    !last.turn_id ||
    turn?.id !== last.turn_id ||
    turn.thread_id !== threadId ||
    turn.project_id !== projectId ||
    turn.status !== "completed" ||
    (turn.output_snapshot?.assistant_message_id != null &&
      turn.output_snapshot.assistant_message_id !== last.id) ||
    !turn.input_versions
  )
    return null;

  // A newly attached picture is part of the draft. Only compare the player if the
  // original question actually referred to that picture (or its implicit shot).
  const original = last.context;
  const target = discussionTarget(subject);
  const withMedia = original?.selected_refs?.some((ref) => ref.kind === "artifact");
  const candidate = withMedia ? discussionTarget(subject, media) : target;
  if (!sameTarget(candidate, original, turn.input_versions)) return null;
  return {
    ...(original && { ui_context: original }),
    ...(candidate.expected_versions && { expected_versions: candidate.expected_versions }),
  };
}
