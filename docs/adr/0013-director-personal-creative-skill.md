# ADR 0013: Record personal creative skills by exact memory reference

**状态：Accepted（已实现）**
**日期：2026-12-08**
**当前实现权威：[DIRECTOR_RUNTIME.md](../DIRECTOR_RUNTIME.md)**

The Director keeps a single current personal creative skill for each project and actor. Only an explicit user action can create a version. Keep the original preference in the conversation memory and store its exact identity and origin in the skill revision. This lets the existing evidence, freshness and forgetting checks decide whether the version can still be used. A removal revision closes the current selection without exposing old versions again.

Offer the action only for an active preference made entirely of authorized user quotes without attached source dependencies. Other sources retain their original conversation scope. Freeze the selected version for a turn and recheck it whenever Director uses it. The saved skill supplies advisory guidance to conversation prompts. Creative skill compilation and the proposal and production gates continue to use their existing inputs.
