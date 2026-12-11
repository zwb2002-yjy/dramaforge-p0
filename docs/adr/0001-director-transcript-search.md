# ADR 0001 · Search authorized Director transcripts in place

Director conversation history is durable in the PostgreSQL transcript. Index the existing messages for lexical and substring lookup, including Chinese text. Preserve message IDs, checkpoint formats and evidence hashes. Search is confined to completed turns of the active conversation and actor under the current project. Apply the existing transcript and source-basis checks before returning excerpts. Return stable citations and carry the matched turns' source basis into subsequent model preflight.

Use bounded excerpts as advisory evidence. Keep the existing pinned-memory authority and settlement path. Recalled history cannot confer proposal, Apply, Save, Formal or Export authorization.
