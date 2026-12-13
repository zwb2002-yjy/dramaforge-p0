# ADR 0010: Freeze the Director prompt budget with the model binding

**状态：Accepted（已实现）**
**日期：2026-12-08**
**当前实现权威：[DIRECTOR_RUNTIME.md](../DIRECTOR_RUNTIME.md)**

Connections can declare the input and output capacity of their exact model. The Director
freezes the resulting planning budget in the new turn's admission snapshot. This keeps
history selection and model fitting consistent when a turn resumes. Provider-side proof
continues to use the selected connection's existing verified preflight where configured.

The local planning estimate leaves room for request framing. It applies to complete
history groups and preserves the current request and required source evidence. The
transport cap bounds memory and serialization for large windows. Older turns continue to
use their original projection rules.
