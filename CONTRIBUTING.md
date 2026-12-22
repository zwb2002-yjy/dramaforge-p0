# Contributing to DramaForge

Thank you for helping make AI-assisted short-drama creation more reliable.

## Before opening a change

- Use the [documentation index](docs/CURRENT.md) to find the relevant domain
  rules and read the [architecture principles](docs/CANONICAL_ARCHITECTURE.md).
- Agree the scope of large product, schema, workflow, security, or Provider changes
  in the existing issue or current Owner-authorized task; do not duplicate an
  accepted task contract merely to create another tracking artifact.
- Never commit API keys, BYOK ciphertext/plaintext, private media, face embeddings,
  generated evidence containing personal data, or unlicensed model weights.
- Do not make claims about Provider quality, platform support, or AIOS compatibility
  without reproducible evidence.

## Development checks

Use the [verification matrix](docs/DEVELOPMENT.md#日常反馈与收尾) to select checks
for each batch of changes. For documentation alone, review the diff, links and
relevant contracts without starting services. Record results in the conversation.

Run product checks in containers. Do not create a host Python environment or
install Node dependencies on the host. When the change or release requires the
[full gate](docs/DEVELOPMENT.md#完整验证), run it from a clean checkout with
PowerShell 7.

```powershell
pwsh -NoProfile -File ./scripts/run_quality_in_docker.ps1 -Stage Full
```

Use a throwaway `.env` and isolated databases in tests. Pull requests should be
small, explain user-visible behavior, list exact verification commands, and keep
generated artifacts out unless the active contract explicitly requires them.

Follow the [branch permissions](AGENTS.md#git-and-ownership) for commits, task
branch pushes and integration. Pushing a task branch does not authorize a push
or merge into `dev`. Only the Owner can approve and merge the protected
`dev -> main` PR after the [release checks](docs/RELEASE.md).

## Contributions and licensing

Unless explicitly stated otherwise, contributions intentionally submitted to
this project are licensed under Apache License 2.0 as described in `LICENSE`.
By contributing, you confirm you have the right to submit the material.
