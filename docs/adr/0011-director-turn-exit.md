# ADR 0011: End Director turns at natural completion or a bounded halt

**状态：Accepted（已实现）**
**日期：2026-12-08**
**当前实现权威：[DIRECTOR_RUNTIME.md](../DIRECTOR_RUNTIME.md)**

A Director turn completes when the model returns a final answer or a durable proposal reaches the user's Apply decision. Remove per-turn model and tool totals from execution policy. Master Run authorization limits, model context constraints and single tool contracts still apply.

Measure the execution deadline from worker adoption. Stop at two hours, after 180 seconds without a new result, or when the same call and result repeats. Allow five repetitions for a verified read-only tool and three for other tools. A terminal turn records its stop reason, completed results and unresolved calls so continuation can distinguish confirmed work from an ambiguous submission.

Each checkpoint is bound to its original model, sources, execution and lease epoch. An unknown submission, incomplete side effect or lost authority cannot be replayed. Continuation uses safe checkpoint evidence and a separately authorized execution.
