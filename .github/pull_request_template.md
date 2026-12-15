## Scope

- Task ID:
- Owned paths:
- User-visible result:

## Verification

- [ ] Checks match the change scope; for a PR into `main`, `policy` and all required quality/security checks passed.
- [ ] For a release candidate, `container-gates` passed (backend + PostgreSQL + OpenAPI + frontend + E2E + LiteLLM).
- [ ] No generated formal evidence was committed from a dirty worktree.
- [ ] This is either the release PR `dev -> main` or an optional isolation PR into `dev` (no CI while dev is in fast-development mode). Urgent fixes also integrate into `dev` first.

## Approval

- [ ] For `main`, `@zwb2002-yjy` has reviewed and approved this PR; agents do not approve or merge it.
- [ ] For `dev`, the user explicitly authorized the integration action and target in this task.

## Release Evidence

For a release PR, link the commit-bound Full results and Owner sign-off under
[the release checklist](../docs/RELEASE.md).

- Source commit:
- Evidence path:
- Gate result:
