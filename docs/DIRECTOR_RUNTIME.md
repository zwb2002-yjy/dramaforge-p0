# Director Runtime

The Director Agent uses an explicit Python tool loop and typed proposals. Discussion and source reads do not adopt a proposal, save formal content, authorize production, or export a film. The current [architecture principles](ARCHITECTURE.md) govern those transitions.

<a id="director-agent-target"></a>
## Turn execution

The worker starts the two-hour wall clock when it adopts an accepted turn. Queue wait is recorded separately. The model's final answer and the user's pending proposal decision end the turn naturally. The loop stops after 180 seconds without a new result or on the fifth identical read-only call and result (third for other tools). A halt preserves a bounded receipt with the stopping point, completed tool results and continuation guidance. Balance and quota rejections stop the turn and prompt the user to check their connection. Known authentication and content rejections also end the turn. An ambiguous provider submission keeps its original evidence and cannot be replayed.

After a safe read halt, the authenticated retry action starts a new turn. The
settlement seals the model binding, frozen tool grants, runtime revision and lease
epoch, completed read receipts, and consumed instruction identities. The new turn
verifies that evidence, limits its tool grants to the original scope, and recalls
only read results that still pass source and version checks. After a known
balance or quota rejection on the first model call, a separate retry can start a
new turn on the original binding. To change bindings, start a fresh discussion.

A standalone read-only exploration may opt in to `auto_on_checkpoint`. Its
worker can continue once with the same in-memory state, lease and deadline. An
unfinished operation or ambiguous submission ends continuation. The Agent does
its work from the admitted turn and appends invocation and tool receipts as it
goes. A lost worker is fenced and possibly submitted requests stay on their
original receipts. Old Agent graph bindings preserve their identity and stored
evidence. A queued old binding settles with `agent_engine_retired` before any call.

## Fixed Workflow waits

`DirectorTurn` stores the current wait, proposal ID, command key, NodeRun ID and
runtime revision. The original start wakeup supplies the frozen execution input.
Proposal decisions and Formal selection reference persisted decisions. Production
wakeups read the status of the NodeRun on the turn. The worker checks the wait,
revision and lease before publishing progress. It commits the updated turn and
signal outcome in one transaction. A worker retry reuses the original production
authorization and command receipt even if the earlier worker failed after
submission. The wait releases the worker. Reconciliation can schedule a missed
notification from the original proposal, execution or Formal event.

The legacy checkpoint schema remains for historical backups during the migration.
Active Workflow dispatch requires the new binding. An unfinished old workflow
retains its original identity and requires cutover reconciliation before it can
advance. Project and production facts remain independently readable.

## Conversation history and memory

Each accepted Agent turn stores the current task-root user message ID. A deterministic replacement detector changes it only when the user explicitly negates or replaces the old deliverable and names a different output; changing a detail does not reset it. The reference preserves the older task as an archival root, not as authority. When model fitting omits history, the active root is revalidated against its original actor, thread, message hash, source permissions and memory suppression before a 200-character quote is included in the bounded compaction directory.

The project conversation stays open across episode, scene and shot changes. The server
resolves the selected object chain and freezes the applicable notes at acceptance. A note
binds its original quote, actor, thread, target, dependencies, explicit replacements and
any broader rule it qualifies. A local exception becomes stale when its parent changes.
An incidental edit alone does not set a lasting preference. Historical notes without
verified scope remain available for review in their own thread.

Scope determines where a note applies. Stability determines what invalidates it. Only
server-verified, source-free project rules quoted directly from the current user can
be `thread` stable. An explicit project scope can outlive the selected shot. A focused
edit alone cannot establish a global rule. Object-bound notes, local exceptions,
assistant suggestions and source-dependent notes are `scoped` and retain their
version checks. Quotation never grants access or production authority. Personal skills
and answers to previous questions retain their own validation requirements.

Scene and shot threads may also read matching user constraints, preferences and vetoes
from their direct ancestor chain. Only source-free user quotes may cross this boundary.
The child cannot write, replace, forget or save the ancestor's notes as personal skills.
The combined selection is limited to 16 notes and 8 KiB of serialized note data. Labels
and instructions also count toward the overall prompt. Overflow preserves the previous
record and requires the user to narrow the selection or explicitly free space.

Model-visible history, `director_history_read` and `history_search` exclude mixed-scope,
unproven and suppressed turns, including replies that used a revoked note. Search checks
this thread first, then the parent project or scene conversation following the memory
hierarchy. Only source-free turns cross a conversation boundary, and every hit names its
exact origin thread and scope. Parent conversations never search downward into child
notes. The user can still inspect the original dialogue. The latest successful update remains
a boundary even if its assistant message is missing. On corruption the reader may check
at most three earlier records, verifying parent identities and hashes and intersecting
the surviving note IDs at every intervening update. Every recovered note still needs its
original quote, scope, producer and current source permissions. A broken chain cannot
restore a note. When suppression evidence cannot be proved, transcript recall closes;
repair needs fresh user evidence. A new explicit message has its own evidence identity.

Suppressions retain the 128 most recently updated source keys in explicit order, independent
of JSON object ordering. On overflow a conservative time boundary excludes the evicted
history without closing newer history. An already closed history stays closed. Search,
paged history and task roots respect the same restrictions.

Guards recheck relevant parent notes and the active sources before further processing,
including recovery and settlement. Responses arriving after revocation stay on the original
invocation. They cannot publish an answer, authorize another request or replace a decision.
Memory updates also recheck the focus versions recorded at admission. A proposal checks its
own target version and exposes a retry if that target changes.

Every request tells the model the current UTC time, frozen with the turn, and when its
retained earlier turns started and ended. A search
hit carries the UTC time of the turn that said it. A client may report the user's clock
with `utc_offset_minutes`; it is frozen with the request and the model then reads a
relative date such as tomorrow or last week in that clock instead of UTC. A request
without it keeps its previous identity. The model is told never to guess a date.

### Asking the user

The closing answer may offer two to four short choices. The reply protocol's optional
`question` key holds them and the answer is the question itself. Only the closing answer
keeps them: choices sent with a tool call are dropped, and unusable choices leave the
question as a plain answer. The assistant message stores its choices and the thread read
returns them. The conversation shows them as buttons under the latest assistant message.
Tapping one sends only the choice and its verified question and object references as a
read-only discussion. The original draft and attachments stay in place. A successful formal
proposal stops at the review gate. Other discussion reads can continue. Apply, Save, Formal selection and Export stay
explicit actions and are never offered as a choice.

The server verifies the originating invocation, selected notes, personal skill and permissions
before accepting a choice. Its source references stay attached even when the question falls
outside the retained history. A repeated request key returns the original admission.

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

### Promoting a note to the project

The user can explicitly promote an active, source-free preference, constraint or rejection
quoted directly from their own message into a project-wide rule. Suggestions, accepted
discussions, source-dependent notes and local exceptions stay in their original scope. The
action copies the exact quote into the project thread's `memory_promotions` for that actor,
validates the original producer, message hash and quote range again, and makes no model call.
The promoted rule follows the existing project-to-child inheritance and 16-note/8 KiB budget.
Promoting the same note again is idempotent; the user can withdraw the promotion from the
memory disclosure. Withdrawal leaves the original scoped note intact. A promoted rule remains
advisory memory, never a production fact or permission.

### Personal creative skill

A user can explicitly save an active pinned preference as their personal creative skill for the current project. Eligible preferences quote the user's own messages and have no attached source dependencies. The action records an immutable version referencing the exact preference in its original thread. Replacing or removing it records a new version. Director uses at most one current version across that actor's conversations in the project as advisory text, subject to current user instructions and formal facts.

Before use, Director rechecks the source against the latest authorized memory in its origin thread and freezes the selected skill version for the turn. A forgotten, replaced or stale source stops contributing to the prompt. Model-visible history and memory also exclude assistant responses that relied on a version that can no longer be used. User-visible transcripts retain their original records. The skill contributes no tool, model selection or production authorization.

## Model window and history budget

The selected text connection can declare its model window, input cap and output reserve.
New turns freeze the selected connection's prompt budget at admission. The prompt receives
five sixths of the available input window after a 128-token framing reserve. The estimate
counts the serialized text and tool definitions. Complete historical turns are retained or
compacted within that budget. Required instructions, the current turn, and matched tool
receipts stay intact. The preflight of a strictly verified connection still checks its
exact outgoing request before submission. A rejected count re-fits the request and recounts
within a bounded four-pass loop; exhausting the bound halts closed with `context_limit`.

Admission freezes an instruction version (`director_v2`), the SHA-256 of the exact UTF-8
system instruction and separate hashes for base, scope and intent. The model invocation
records this evidence under `request_snapshot.prompt` after checking the outgoing policy.
A changed instruction stops execution before submission. Historical evidence keeps its
original identity. The context format version is independent of the instruction version.

Optional ledger, film revision bases and pending draft blocks share a quarter of the
byte budget (minimum 1 KiB). The fitter sheds them as whole blocks before dropping
complete conversation groups. Current intent, confirmed direction and goal state are
required. Per-bucket limits, measured bytes and omitted blocks accompany each projection.
Tools, current receipts and active memory cannot be silently truncated to fit a hard cap.

When complete groups are omitted, the frozen prompt version identifies the compaction
policy. A directory of up to 4 KiB indexes the authorized goal, memory and ledger, including
the latest veto, pending decision, recovery receipt and omitted counts when present.
The directory and tool definitions count toward the same limit. A repeated projection or a
change after strict counting stops submission. Metrics keep the estimate, count and model
usage separate and identify the tool-set digest and reasons for omission.

The default prompt byte budget follows a declared window up to the runtime's 512,000-byte
transport cap. Without a declared window, planning or revising a complete film defaults
to 128,000 bytes so the richer tool contract leaves room for current tool receipts;
other turns keep the 64,000-byte default. Non-default caller byte limits still apply.
Existing turns retain their recorded prompt limits and projection behavior.

The estimate behind that budget is learned per model. Admission looks at the project's
completed text calls of the exact same model and needs at least six. It freezes the highest
recorded prompt-token ratio with a five percent margin, kept between one eighth and three
fifths of a token per byte. The default byte budget and the retained history follow the
frozen ratio for the whole turn. An explicit non-default budget or an undeclared model
window does not grow with calibration. A model without recorded usage keeps the
original three-bytes-per-token estimate. The turn receipt reports the ratio, how many
calls taught it, the declared window and how much of it the latest model pass used.

New turns freeze a result budget for each tool. Identity and status reads use a small
response budget, transcript excerpt tools use a separate advisory budget, and paginated
source reads keep room for their structured results. Library reads have a longer per-call
timeout within the turn deadline. Tool result limits and timeouts from existing turns stay
bound to the original tool snapshot.

`film_materials_list` pages through eligible private references and linked public members.
The inventory includes licensed image, video and audio members. A complete-film clip can
bind one fixed `audio_source` through its existing project or public-library reference.
The plan freezes that audio's identity and hash before Apply, checks current permissions
again at Save and Export, and keeps its audio source fact distinct from the visual fact.
An adopted character shot can also declare a speech generation slot with its exact dialogue,
speaking AssetVersion, Binding, voice and rate. `voice_capabilities` reads the project's
selected Binding, available voice IDs, default voice, current status and revision hashes
through the scoped read-only model port. The plan previews its frozen voice identity
and counts the operation before confirmation. The existing shot voice worker produces the
audio, and the original generation/adoption receipts bind it to the clip before Save.
The sender rechecks plan control, shot version, speaker, source permissions and destination.
Unknown submissions retain their original operation. A later goal can reuse the delivered
take through the original export's audio binding after current source permissions validate.

During an explicit revision of a paused goal, the first page of `goal_execution_get`
can attach `voice_timing_draft` to a current wait for longer shot dialogue. It checks the
original adopted take and its measured length, the authorized frozen project still,
the current project inputs, and the exact accepted plan and clip hash. It composes
evidence review and cutting guidance for a one-clip proposal with no new generation;
the normal proposal and user confirmation gates still apply. A status-only read, a
withdrawn or changed input, narration, an unknown submission, or a non-still visual
does not acquire this suggestion. The stored draft is re-derived before a resumed or
new model call and before a formal proposal; a changed basis stops reuse.
The draft verifies timing, not creative quality.

`knowledge_read_chunk`, `knowledge_search`, `project_reference_list` and `director_history_read`
can continue a bounded selection. Follow `next_cursor` with the original arguments. A changed
scope, query, revision or authorization invalidates the cursor. History continuations use the
same signed `next_cursor` across complete turn groups and oversized message fragments.
Long passages carry their citation and
character range. Receipts include the exact page, and the byte budget includes the envelope.
The original search ranking is reused without sending another embedding query.

Material pages expose eligible source pointers and descriptive metadata. They do not grant
access to media bytes. The journal links each page to its turn and result hash. Later prompts
and read continuation check the actual members and current grants, including external processing
where applicable. Read continuation drops changed story reads even for hand-written shots.

Parallel tool calls require an explicit declaration on the accepted connection and a frozen
read-only tool set. Project discussions can run up to three independent inventory reads at
once, each in its own session. Results return in request order. Mixed calls, repeated arguments,
scoped reads and production planning run sequentially. The model may issue one call at a time.

Argument errors identify the known field, its list position when applicable and the
expected type from the admitted tool contract. The receipt omits submitted values and
unrecognized field names. For an unavailable tool name, correction hints can name only
read tools from the same admitted set. A correction is a new model tool call and passes
the same scope, input, source and proposal checks.

## Live conversation

The worker coalesces public answer deltas over 200 ms and publishes them to the authenticated
workspace SSE connection. The API filters Director updates by actor and current project access.
Answers that depend on revocable sources, active discussion notes or a personal skill stay out of
the live stream and Redis replay until the authorized transcript is committed. Operation
progress and first-token timing remain available while the worker checks the answer.
The browser reconciles the scoped live snapshot on reconnect and displays the committed
transcript once the turn settles. Redis projections expire and do not change turn state.
The workspace stream invalidates the scoped turn, goal and final film queries when durable
facts change. A shared timer refreshes active work in the open project while disconnected.
New model output and live answer replay share a 128,000-byte UTF-8 cap. The bound model's
output token limit still applies. Existing invocation receipts keep their original contract.
The same stream publishes token totals from completed calls as the turn runs. A reconnect
can restore those totals from the turn receipt. The conversation shows a monetary amount
when every invocation has reported a cost. The provider's account remains authoritative
for billing.

Once a turn's cumulative provider-reported tokens reach 100,000 or its model calls reach 20,
the turn receipt, live snapshot and `metrics` stream event carry a deterministic
`usage_advisory`. It only informs the user that the turn is long and keeps running; it never
halts, downgrades or changes the terminal state. Text submissions on one connection revision
also share a per-process gate of four in-flight calls.

While a turn runs, the conversation shows how many model steps and tool operations have
happened, the newest four operations and their state, and the time since execution started.
Once the turn reports its window it also shows how much of that window is used. The
committed "本轮工作记录" also shows each tool call's latency, bounded failure code,
observed object version count and short result hash when present. The live snapshot carries
the turn's newest four operations with their state, so a browser that reloads or reconnects
shows them and the current step at once. A snapshot of another turn starts with an empty trace.

## Interjections and interrupted turns

The operator can send a text interjection to the currently accepted turn. The actor, project,
workspace and thread are checked before enqueueing. Request keys identify individual commands
within a turn. A turn accepts at most eight commands and 12,000 UTF-8 bytes in total. The worker
injects them in sequence at guarded model boundaries. A safe halt references the consumed commands
for continuation. The final acceptance check and enqueue both lock the turn. Pending formal proposals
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

Completed turns persist a deterministic `response_summary.effect` projection with
`no_zero_tool_completion`, `utilization_in_band`, and `schema_share_bounded` verdicts. Each
verdict records `passed` (`true`, `false`, or `null`), applicability, a reason, and bounded
numeric evidence. Tool necessity comes from the accepted intent and frozen tool contract.
For the tool check, discussions are inapplicable and unrecognized contracts have unknown
applicability. A required turn needs at least one completed receipt with `ok=true`.
Attempts alone cannot satisfy this check. If the recorded total is absent or a positive
total lacks matching receipts, the result is unknown. A successful call does not establish
that the Director selected the right tool or delivered the user's goal.
Utilization uses the final model pass's provider-reported prompt tokens and declared context
window, with an inclusive valid band of 45-85%. Schema share uses final-pass tool schema bytes
divided by prompt bytes, with a 25% limit. Missing evidence remains unknown.

The worker also exposes `dramaforge_director_no_zero_tool_completion_failed_total`,
`dramaforge_director_utilization_out_of_band_total`, and
`dramaforge_director_schema_share_exceeded_total`. They increment for applicable failed
verdicts after the first terminal completion is committed. Duplicate terminal finishes and
request replays preserve the original count. The persisted effect summary is authoritative. These
Prometheus counters are process-local and can miss an increment if a worker exits after the
database commit and before the counter update.

[The read-only report](../scripts/agent_metrics_report.py) rechecks the selected turns
against their tool receipts. Historical stored verdicts retain their original meaning.
`sample.truncated` marks a limited window. `proposal_turns` compares context diagnostics
with same-version reads **before** each successful proposal. Missing target evidence stays
unknown. Inspect `in_bounds_but_unread` for turns where both budget checks passed despite
an absent or stale read. `shot_prompt_review` counts kept shots, blocked attempts by safe
reason, and Apply decisions. For accepted items it compares the current project-scoped
prompt with the adopted proposal. Missing evidence stays unknown. No prompt or rationale
text is included. Compare successful-call P95 with all timed attempts, failures
and missing samples. Missing baseline tools, failures or missing timings prevent a positive
comparison. An observed regression remains a failure even with other evidence missing.

## 请求留存与还原

新受理轮次保存有序的工具许可引用，而不是内联复制完整定义。完整定义按项目和摘要保存，
包括描述、输入输出、风险、副作用、超时及容量限制；schema hash 仍只表示输入输出结构。
恢复执行还要与当前可用工具合同核对，不能把历史许可扩展成新版工具集。

新的普通 Agent 调用把当次实际投影的每条消息和整组工具定义保存为轮次内可复用的片段。
请求行保留有序引用、裁剪、许可、附件及发送身份记录；片段不存在递归引用。片段保存为规范
JSON 文本，避免 JSONB 将消息参数中的数值表示改写。引用读回时核对项目、轮次、片段摘要和
完整请求的原输入指纹。资料用途校验和未知提交门仍独立生效；读回不调用供应商，不构成重试授权。

新格式不改写旧内联证据，也不改变结构化文本调用的记录路径。请求片段随轮次删除；
项目级工具定义随项目删除。应用只插入和验证片段，不更新既有正文。迁移不删除已有证据，
已有新格式数据时拒绝向下迁移；回退运行版本须保留能读该格式的代码或按恢复合同核对备份及在途事实。

轮次热记录只保留当前和累计用量、进度及模型步数，不再随工具执行重写逐次计数。逐次计数
仍由调用记录保存：轮次详情和终态遥测按需投影，实时流仍可展示逐次计数，旧轮次已有的计数
证据不改写。这不改变实际模型输入量，也不代表检查点已减量。

## 镜头提示词改稿

`shot_prompt_propose` submits one proposal with one independently decidable prompt change per
shot. Single-shot edits use the same tool. Every target must match a successful, untruncated
shot read actually delivered to the model before its proposal, and the current saved version.
For a whole-scene review the supplied changes and explicit keeps must cover the current
scene inventory. A keep records its reason and observed version without creating an Apply item.
A shot thread cannot expand to a scene. Existing v1 tool receipts remain historical evidence;
they are not executed by the v2 contract.

The original thread exposes pending proposals independently of its newest message. Review
compares the frozen before and proposed values; a dirty selected shot cannot be accepted.
Apply rechecks each selected target independently, preserves hand edits on conflict, and leaves
unselected items pending. No generation, formal selection or export is authorized.

## 镜头批量制作提案

在项目目标对话中，导演可以建议同一制作阶段的一组现有镜头，并为每个镜头指定已存在的模型绑定。计划使用镜头已保存的提示词、参考和制作设置。修改这些输入须先采用并保存，再预览批次。预览冻结镜头版本、实际解析的模型、有效输出设置、解析后的参考版本和素材、计划指纹及编译指纹，并显示本次操作数和用户可授权的上限。

Owner 在查看预览后明确确认该计划的指纹和本次 Provider 操作数上限。确认前只保存待确认的提案与计划。确认在同一事务应用计划并建立登记的镜头 BusinessFlow，每个流程最多受理一个原生产命令。开始提交前校验当前计划、确认项、控制代次、项目和镜头版本以及冻结的编译结果。变更后须重新预览。已受理流程只观察原 NodeRun 回执，未知提交保留原回执和未决状态。候选采用和正式保存继续由对应的用户操作决定。
