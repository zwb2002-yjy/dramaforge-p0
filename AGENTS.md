# DramaForge Codex Rules

## Authority and Reading Order

- The single documentation entry point is [`docs/CURRENT.md`](docs/CURRENT.md).
  Each core domain has exactly one authoritative document listed there.
- Code, migrations, tests, runtime state, and evidence establish current facts;
  the authoritative docs describe intended behavior. A conflict requires diagnosis:
  fix defective code or outdated documentation against current requirements and
  valid decisions; never redefine intended behavior merely to match a defect.
- Historical designs, deleted task contracts, reviews, and execution records
  live only in Git history (`git log` / `git show`). They never justify new
  work or override current authority.
- For questions, audits, and non-behavioral wording changes, read only the
  relevant files and authority needed; do not automatically launch services or
  run full product gates.

## Task Scope

- This project is unreleased and has no production business to preserve. Maintain
  one current implementation per capability; remove replaced runtimes, transitional
  writers, obsolete DTO aliases and speculative parallel schemas. Update all current
  callers and tests directly. Retain data/evidence only for a current purpose under
  DEVELOPMENT's lifecycle; do not silently adapt
  an old execution into the new contract or re-submit a possibly billed operation.

- Implement and verify replacements in coherent stages as needed. Before delivery,
  migrate every current caller, remove superseded routes, writers, UI entry
  points, fixtures, scripts and current instructions, and regenerate any
  changed public API from the new backend. Keep reads of frozen historical facts
  scoped to their original identity. Extend the existing canonical-surface check
  when an exact retired public identifier or path can guard against recurrence.

- Complete the requested outcome and relevant fixes; do not expand product
  scope, rewrite intended behavior to make a failing test pass, or create
  unrelated follow-up work.
- Preserve the canonical boundaries enforced by the quality gate: single
  creation mainchain, typed proposal / explicit Apply-Save-Formal-Export user
  gates, unified ProductionGraph / NodeRun / ProviderOperation / Artifact,
  Editing never rewrites production truth, ModelManifest / execution identity
  with no silent fallback, retired surfaces stay deleted (see
  `scripts/check_canonical_surface.py`).

## Collaboration

- When a task is blocked, first classify the failure from current state and
  evidence: product behavior, local environment, tool/service connectivity, or
  a missing business/architecture decision. Reproduce or inspect the smallest
  relevant failure before asking another person to diagnose it.
- If a tool fails, check authorized read-only alternatives for the same object.
  Verify the result and identify the failed route and evidence source. Keep
  secrets private. This grants no write, broader access, model substitution
  or new Provider call. Stop when further checks cannot change the decision.
  Continue independent work and request only the missing decision or access.

## Verification

- Before editing, identify branch/SHA, existing changes, affected authority and
  the smallest relevant verification scope. Record results in the conversation;
  do not create a new task report or copy of the plan for every iteration.
- Follow [DEVELOPMENT.md](docs/DEVELOPMENT.md) for risk-based test selection,
  reuse, coordinator-owned Full verification and evidence retention. Keep all
  required CI and release gates. Use PowerShell 7 (`pwsh`) for quality scripts.
- Command facts come from [`frontend/package.json`](frontend/package.json),
  [`backend/pyproject.toml`](backend/pyproject.toml), the current
  [CI](.github/workflows/ci.yml) and the
  [container quality config](docker-compose.quality.yml). Do not invent
  commands or substitute host-installed dependencies for container gates.
- Preserve the gate's actual exit code, including 75 for a blocked browser
  environment. Report missing results as inconclusive.
- Check documentation paths with `Test-Path`. If absent, check the current
  commit, then the confirmed task baseline or an explicitly designated revision.
  Record which revision applies. If unresolved, pause only work requiring that
  rule. Do not restore a retired contract or guess the current policy.
- Report outcomes truthfully: uncommitted work is reported as such; do not
  fabricate formal completion, evidence, or release claims.

## Git and Ownership

- Use a separate checkout for each parallel writing task. Follow the host's
  worktree location and registration rules. Keep each task's edits isolated.
- Full and the institution smoke runner require an empty `git status --porcelain`
  before starting. Keep the caller HEAD and worktree unchanged until they finish.
- Implementation tasks may save verified, task-owned changes in local commits
  on the assigned development branch. Check the index and exclude unrelated
  edits. Each push or merge requires explicit current-task authorization for
  that action and target. A local commit grants neither. Routine integration
  targets `dev`. Only `@zwb2002-yjy` may approve and merge the protected
  same-repository `dev -> main` PR, manage release tags or publish a release.
  Agents never perform those Owner actions, even with a shared login.
  See [RELEASE.md](docs/RELEASE.md) for enforcement and sign-off.
- No force push, history rewrite, `reset --hard`, or `clean -fd`. Routine cleanup
  is limited to resources created by the current task and verified as disposable.
  Historical cleanup requires current-task authorization naming the exact paths
  or resource set and permitted operation. That authorization covers only the
  named scope; newly discovered or adjacent resources are excluded. A reset does
  not identify active resources.
- When a merge is explicitly authorized, inspect the final commit title, body,
  author and all attribution trailers before merging. For squash merges, provide
  an explicit reviewed title and body; never accept automatically concatenated
  branch history or unverified `Co-authored-by` trailers. Preserve only verified,
  intended attribution, then inspect the resulting remote commit before proceeding.

## Provider operations and data sharing

- Before a real call, check business scope, current-task Owner approval for
  paid operations, and permission to send each source to the destination.
  Apply [MODEL_PROVIDER.md](docs/MODEL_PROVIDER.md) and the active restrictions
  in [EXECUTION_STATUS.md](docs/implementation/EXECUTION_STATUS.md#授权边界).
  A complete plan may explicitly cover multiple actions. Historical approvals
  never transfer. Keep generation probes disabled pending their own Owner contract.
- Poll, download, resume and recover only the original task under its frozen
  identity. Never resubmit a possibly billed or `unknown_submission` call.
  The provider account manages charges. DramaForge keeps no monetary balance.

## Image Evidence Handling

- Prefer Playwright DOM, accessibility, network, console, layout and flow
  assertions. Keep originals unchanged while needed. For `tmp/p0-evidence/`,
  verify existence, dimensions, SHA-256 and assertions without loading originals.
- For unresolved visual questions such as readability, overlap or composition,
  inspect only necessary non-sensitive crops or thumbnails. Check dimensions
  and size first. Default to at most 200 KiB and 1200 px on the long edge.
  Avoid redundant samples. Request manual review with concrete steps only if
  the evidence cannot resolve the question reliably.
- Images passed to `view_image` become conversation content. Keep sensitive
  images private. Never read binary files as text or print binary, hex or base64.
