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

- Finish a replacement in one batch. Remove its superseded routes, writers, UI
  entry points, fixtures, scripts and current instructions, and regenerate any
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
- A failed tool call means that route failed. Do not infer that the whole
  integration is disconnected, stop the task, or ask the user to repair it
  before checking available, already-authorized alternatives. For example, if
  GitHub MCP fails, check `gh auth status`; when authenticated, use `gh` for the
  same read-only PR/issue query and verify that it returned the requested
  object. Report which route failed and which route supplied the evidence.
  Never print tokens or secrets. A read-only fallback does not authorize writes,
  broader scopes, product-runtime/model fallback, or a new external operation.
- Continue work that does not depend on the blocker. Ask the user only when a
  concrete decision, access step, or approval is required and cannot be completed
  through an available authorized route. Before asking, exhaust relevant
  read-only diagnostics and state the exact unresolved action and why it is
  needed.


## Verification

- Before editing, identify branch/SHA, existing changes, affected authority and
  the smallest relevant verification scope. Record results in the conversation;
  do not create a new task report or copy of the plan for every iteration.
- Use the development feedback and evidence lifecycle in
  [DEVELOPMENT.md](docs/DEVELOPMENT.md). Re-run passed checks only after relevant
  source/dependency/environment changes, failures or unresolved concerns.
- Batch related edits into a coherent slice before verification. Cleanup does
  not require a new test, report, snapshot or full gate for every deleted file;
  retain independent risk coverage and follow DEVELOPMENT for test selection,
  evidence retention and coordinator-owned final verification.
- Choose verification proportionate to the change (focused tests plus affected
  regression); formal gates required by CI are not reduced.
- Command facts come from [`frontend/package.json`](frontend/package.json),
  [`backend/pyproject.toml`](backend/pyproject.toml), the current
  [CI](.github/workflows/ci.yml) and the
  [container quality config](docker-compose.quality.yml). Do not invent
  commands or substitute host-installed dependencies for container gates.
- Take the exit status from the verification command itself. `pwsh -Command`
  reports only the last statement, and it flattens any non-zero native status to
  1, so a failing gate followed by a successful command reads as green. Run each
  gate in its own call, or end the script with `exit $LASTEXITCODE`; only that
  form preserves the real code. Read `rg` 1 as "no match", never as a failed
  search; 2 and above are real errors.
- When a gate redirects output to a log, read that log in the same call and exit
  with the captured code; an empty result does not prove the gate passed.
- Resolve repository documentation paths with `Test-Path` before reading them
  inside a worktree, and fall back to `git show HEAD:<path>` when the branch
  predates the file. Never continue from a guessed rule because the authority
  document could not be read.
- Report outcomes truthfully: uncommitted work is reported as such; do not
  fabricate formal completion, evidence, or release claims.

## Git and Ownership

- Use a separate checkout for each parallel writing task. Create it under
  `tmp/worktrees/<name>` with `git worktree add -b codex/<name> tmp/worktrees/<name> <base>`.
- Full and the institution smoke runner require an empty `git status --porcelain`
  before starting. Keep the caller HEAD and worktree unchanged until they finish.
- Routine integration targets `dev`, currently in fast-development mode with no
  dev PR CI or active dev ruleset. This describes the allowed integration path;
  it does not authorize a push or merge. Perform either only when the user
  explicitly authorizes that action in the current task and identifies its
  intended target. A request to implement or verify code alone does not imply
  integration authorization. `main` only advances through a protected `dev -> main`
  PR; only `@zwb2002-yjy` approves and merges it, agents never do.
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
- A new paid Provider create (production, repair, batch fill) must be
  explicitly triggered by the Owner. A batch create binds the current preview
  fingerprint and states the maximum number of Provider operations it may
  create. Provider pricing and actual charges are managed by the provider
  account; DramaForge keeps no money budget, balance or credits. Poll,
  download, resume and recovery of an existing remote task reuse the facts
  frozen at creation; they are not a new create, are never resubmitted and
  never blind-retried, nor is any possibly billed or `unknown_submission`
  call. Generation probes stay unavailable until a standalone Owner
  paid-probe authorization contract exists. Agents run paid operations only
  under Owner authorization for the current task; historical authorization
  never extends to a new task.

## Image Evidence Handling

- Treat Playwright screenshots as evidence artifacts, not conversational input.
- Do not use `view_image` for an additional visual spot-check after Playwright
  assertions have already established the result.
- Use Playwright DOM, accessibility, network, console, layout, and business-flow assertions as the primary verification method.
- Before calling `view_image`, inspect the image file size and dimensions.
- Do not call `view_image` on an image larger than 200 KiB or with a long edge over 1200 pixels.
- If automated evidence cannot answer a narrowly defined visual question, create the smallest useful temporary thumbnail or focused crop. The derived image must stay within both limits before it is passed to `view_image`, and only that specific question may be inspected.
- If Playwright evidence and a minimal visual sample are still insufficient or ambiguous, do not load additional or larger images. Ask the user to perform a manual visual review with concrete steps and expected observations, then confirm or modify the implementation from the user's feedback.
- While evidence is needed, keep original screenshots unchanged and in place.
  This is an integrity rule, not permanent retention. Apply DEVELOPMENT's lifecycle
  when the task, candidate or retired environment no longer needs the evidence.
  Use metadata, dimensions, SHA-256 hashes, Playwright assertions, and structured evidence files for primary verification.
- Do not print base64 data, hex dumps, or binary file contents through shell commands.
- Do not use `Get-Content` or equivalent text readers on PNG, JPEG, WebP, MP4, ZIP, or other binary files.
- Do not pass local evidence screenshots to `view_image` when metadata or automated assertions answer the question.
- For evidence under `tmp/p0-evidence/`, verify existence, dimensions, hashes, and assertion results without loading the original pixels into the conversation.

## Local Path and Image Input

- A Windows path is usable by a local tool but is not directly readable by the model or a remote provider.
- `view_image` reads the local file on the client side and packages the image bytes as a data URL, commonly `data:image/<format>;base64,...`, for multimodal model input.
- Treat that encoded image as conversation payload. It can be persisted in the session and replayed on later turns.
- Prefer local metadata and structured test evidence. Use a bounded thumbnail or crop only when visual inspection is necessary.
