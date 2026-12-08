# Director Runtime

The Director uses a checkpointed tool loop and typed proposals. Discussion and source reads do not adopt a proposal, save formal content, authorize production, or export a film. The current [architecture principles](ARCHITECTURE.md) govern those transitions.

## Turn execution

The worker starts the two-hour wall clock when it adopts an accepted turn. Queue wait is recorded separately. The model's final answer and the user's pending proposal decision end the turn naturally. The loop stops after 180 seconds without a new result or on the fifth identical read-only call and result (third for other tools). A halt preserves a bounded receipt with the stopping point, completed tool results and continuation guidance. Balance and quota rejections stop the turn and prompt the user to check their connection. Known authentication and content rejections also end the turn. An ambiguous provider submission keeps its original evidence and cannot be replayed.

Continuation is manual by default. A safe read checkpoint can be continued through
the authenticated retry action. The new turn carries only the prior read results
whose receipt and source access still validate under the original model binding.
Standalone read-only exploration may opt in to `auto_on_checkpoint`. A worker
can continue once from a safe checkpoint in its active lease and remaining
execution time. An unfinished operation, ambiguous submission or expired
worker lease prevents checkpoint continuation.

## Conversation history and memory

The active prompt uses a bounded window of complete turns and evidence-backed pinned memory. The `history_search` tool can recover excerpts outside that window from completed turns in the current actor's project conversation. Results identify the exact message and turn and are advisory. Search excludes inaccessible history and messages suppressed by the current memory record. It applies the same source checks as prompt assembly. Each search has its own result limit.

A connection that explicitly supports image input can replay visual attachments from the
three most recent complete turns in the active history window. The original user message
carries the image, rebuilt from the exact source and transform frozen on that turn.
Compaction drops its image with its message. Current attachments take priority within the
shared four-image and 4 MiB request limits, followed by complete historical attachment
groups in newest-first order. A text-only connection receives the authorized transcript.
Before preflight and generation, the worker rechecks the selected connection, original
source revisions and current `director_text` and `vision_input` destination permissions.
Invocation evidence records source identities and prepared image hashes.

The turn settlement transaction validates memory candidates, records outcomes and publishes the assistant message under the existing lease and context checks. Changes in source permission exclude affected content from model-visible memory. Version-stale facts remain historical evidence and cannot authorize any formal write.

Memory candidates are settled in the current transaction. A rejected update records a bounded
`director.memory_audit` event with reason codes and keeps the valid answer. The conversation
memory disclosure shows authorized active and stale notes and the number forgotten in the last
successful update. Stale notes remain advisory and are excluded from evidence labels for new
pinned notes. Tool metrics count authorized search hits without recording queries or excerpts.

## Model window and history budget

The selected text connection can declare its model window, input cap and output reserve.
New turns freeze the selected connection's prompt budget at admission. The prompt receives
five sixths of the available input window after a 128-token framing reserve. The estimate
counts the serialized text and tool definitions. Complete historical turns are retained or
compacted within that budget. Required instructions, the current turn, and matched tool
receipts stay intact. The preflight of a strictly verified connection still checks its
exact outgoing request before submission.

The default prompt byte budget follows a declared window up to the runtime's 512,000-byte
transport cap. Other supplied byte budgets remain limits. Connections with no declared
window keep the current byte budget. Existing turns retain their recorded prompt limits and
projection behavior.

New turns freeze a result budget for each tool. Identity and status reads use a small
response budget, transcript excerpt tools use a separate advisory budget, and paginated
source reads keep room for their structured results. Library reads have a longer per-call
timeout within the turn deadline. Tool result limits and timeouts from existing turns stay
bound to the original tool snapshot.

## Live conversation

The worker coalesces public answer deltas over 200 ms and publishes them to the authenticated
workspace SSE connection. The API filters Director updates by actor and current project access.
The browser reconciles the scoped live snapshot on reconnect and displays the committed
transcript once the turn settles. Redis projections expire and do not change turn state.
The workspace stream invalidates the scoped turn, goal and final film queries when durable
facts change. A shared timer refreshes active work in the open project while disconnected.
The same stream publishes token totals from completed calls as the turn runs. A reconnect
can restore those totals from the turn receipt. The conversation shows a monetary amount
when every invocation has reported a cost. The provider's account remains authoritative
for billing.

## Interjections and interrupted turns

The operator can send a text interjection to the currently accepted turn. The actor, project,
workspace and thread are checked before enqueueing. Request keys identify individual commands
within a turn. A turn accepts at most eight commands and 12,000 UTF-8 bytes in total. The worker
injects them in sequence at guarded model boundaries. The checkpoint records the last injected
sequence. The final acceptance check and enqueue both lock the turn, and pending formal proposals
retain their existing explicit decision gate.

The transcript distinguishes pending, consumed and unused interjections. Consumed interjections
appear before the final answer in completed model history. Failed and cancelled turns contribute
recent advisory status and reason codes to the model. These advisories exclude unfinished answers
and tool results and confer no authority.

## Runtime monitoring

The worker can expose aggregate Prometheus metrics on its internal service port.
Set `WORKER_METRICS_PORT=9100` for the Compose worker and scrape `worker:9100`
from the monitoring network. Import the [Director runtime dashboard](../infra/grafana/director-runtime.json)
into Grafana and select the Prometheus data source. The dashboard shows prompt compaction,
halt reasons, memory settlement and recall, and model token totals. Metrics contain counts
and bounded status labels. Compaction and token totals use completed turns. The worker port
defaults to disabled and Compose leaves it inside the network.
