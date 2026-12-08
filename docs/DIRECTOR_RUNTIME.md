# Director Runtime

The Director uses a bounded tool loop and typed proposals. Discussion and source reads do not adopt a proposal, save formal content, authorize production, or export a film. The current [architecture principles](ARCHITECTURE.md) govern those transitions.

## Conversation history and memory

The active prompt uses a bounded window of complete turns and evidence-backed pinned memory. The `history_search` tool can recover excerpts outside that window from completed turns in the current actor's project conversation. Results identify the exact message and turn and are advisory. Search excludes inaccessible history and messages suppressed by the current memory record. It applies the same source checks as prompt assembly. The run's normal tool budget limits search calls, and each call has its own result limit.

The turn settlement transaction validates memory candidates, records outcomes and publishes the assistant message under the existing lease and context checks. Changes in source permission exclude affected content from model-visible memory. Version-stale facts remain historical evidence and cannot authorize any formal write.

Memory candidates are settled in the current transaction. A rejected update records a bounded
`director.memory_audit` event with reason codes and keeps the valid answer. The conversation
memory disclosure shows authorized active and stale notes and the number forgotten in the last
successful update. Stale notes remain advisory and are excluded from evidence labels for new
pinned notes. Tool metrics count authorized search hits without recording queries or excerpts.
