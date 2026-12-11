# Director conversation events and interjections

Director answer deltas share the existing workspace SSE connection. The worker batches public
answer text in 200 ms windows and writes private frames with a per-turn sequence. The API checks
the authenticated workspace, actor and current project access before delivery. Redis holds only a
bounded live projection. On reconnect the browser reconciles a scoped snapshot with newer frames,
and a shared recovery timer reads receipts while the workspace connection is down. PostgreSQL
still supplies terminal receipts, answers and citations.

An interjection is a text-only user command against one accepted turn and thread. The worker
consumes commands in order at safe model boundaries under its lease. The checkpoint stores the
last injected sequence, so earlier committed commands are recovered if a checkpoint lags, and
checkpointed commands are skipped. The turn row lock orders the final intake check against new
commands. A pending formal proposal still stops the loop and retains the explicit user gate.
