# External Codex Launcher

Optional `codex-companion.mjs` bridge. Load the launcher instructions through `delegate` only when Codex and this launcher are available and external delegation is relevant. Native Codex workers do not use this bridge. Once Codex is selected, § Routing applies to native workers too.

## Contents

- When to Enlist Codex
- Routing
- Direct Dispatch
- Plan-Approval Gate
- Sandbox & Workdir — The Load-Bearing Rules
- Monitoring a Codex Job
- Recovering a Stale Broker

**Dispatch directly, never through `codex:codex-rescue`.** That subagent is pure overhead — one `Bash` call forwarding stdout, unreliable lifecycle signals, and no `--cwd`/`--prompt-file` (root cause of most bugs below). Call `codex-companion.mjs task` directly (§ Direct Dispatch). `codex:codex-rescue` stays for the user-typed `/codex:rescue`, which this skill doesn't govern.

## When to Enlist Codex

Select Codex per [Token Economy](../SKILL.md#token-economy) and the applicable review rules. Role skills work on either host.

## Routing

Apply this policy to native Codex workers and external jobs. Honor any explicit user model choice. Set the model and effort explicitly.

- **Code: always Astra `high` or higher, never Sol**: every code change (few-file changes, bug fixes, tests, refactors, lint, dependency bumps, and cross-crate root cause, concurrency, security, crypto, consensus, wallet or funds code, large ambiguous specs). **Astra `xhigh`** for large (many files or several hundred changed code lines) or risky work. Architecture and planning: Astra `high`.
- **Every Codex code review uses Astra `high` or higher**, whatever its size; documentation review passes follow tier R.
- **Sol only for auxiliary non-code work**: tier R (docs and documentation review, translation, summaries, PR/issue text, CI-log triage) at `medium`; tier M uses Luna `medium` ([delegate § Tiers](../SKILL.md#tiers)).
- **Daybreak on safety refusal, once**: when Sol or Astra declines any task (reviews and security or exploit work included) on safety or security policy grounds (not a technical failure), reroute the same brief to Daybreak at `high`. From `$CODEX_HOME/models_cache.json` (default `~/.codex/models_cache.json`), use the listed latest Daybreak alias supporting `high` (for example `gpt-daybreak-blue-latest`), else the newest listed Daybreak supporting `high`. If none is listed or Daybreak declines or fails, stop and report to the user; never try other models.
- **Review-round escalation** ([delegate § Review-Round Escalation](../SKILL.md#review-round-escalation)) applies first.
- **Fix-round escalation**: code already at Astra `high` rises to `xhigh` on a reported or visible blocker, or after 2 fix rounds (self-fix, test, CI, or review), continuing from the existing diff and logs, not from scratch (models under-report blockers). After a failed Astra `high` then `xhigh` attempt, consult ([delegate § Consultant](../SKILL.md#consultant)), then park the task for the user if still blocked.
- **Record each attempt once** ([tracking](../SKILL.md#tracking)), in the same call that collects the job result: model, effort, first pass or escalation, trigger, outcome.
- Resolve Sol, Astra or Luna at dispatch time with [the resolver](../../../scripts/codex_model.py) and the selected family. Check stderr even on exit 0. A missing or unsuitable catalog, pinned-fallback warning, or account access denial makes that model unavailable. Report the reason, including Trusted Access restrictions for Astra, then use an eligible Claude model of the same tier or stop. Never substitute Sol or Daybreak for an unavailable Astra, code included.

## Direct Dispatch

Resolve the installed `codex` plugin's script root once per session — version-pinned cache dirs shift on plugin updates, never hardcode a version:

```bash
CODEX_ROOT=$(find ~/.claude/plugins/cache/openai-codex/codex -maxdepth 1 -mindepth 1 -type d | sort -V | tail -1)
```

Write the prompt to a file — never inline it as a shell argument (nested quotes and Rust `Debug` dumps corrupt under shell quoting). `task` accepts `--prompt-file <path>` (also reads piped stdin); a relative path resolves against `--cwd`, so always pass an **absolute** path under the coordinator's configured scratch location (e.g. `/data/tmp` on this host).

Every dispatch prompt must identify a leaf worker, prohibit peer dispatch, and supply the role's skill paths. Review workers must load `report-format` and `severity`; implementation workers load `coding-best-practices`. Do not suppress role dependencies.

Select the model per § Routing. This example resolves Astra for code. Replace `<plugin-root>` with the installed plugin's absolute path.

```bash
model=$(python3 "<plugin-root>/scripts/codex_model.py" astra) &&
node "$CODEX_ROOT/scripts/codex-companion.mjs" task \
  --cwd <worktree-abs-path> \
  --prompt-file <scratch-abs-path>/<descriptive-name>.txt \
  --write --background \
  --model "$model" --effort high
```

- **`--cwd <worktree-abs-path>` binds the broker/workspace slug to the intended worktree** — pass it on every dispatch; never rely on the shell's cwd or on prompt text telling Codex to `cd` (zero effect — rule 3).
- **`--write` is not implied** — without it the run is silently read-only (completes normally, touches zero files).
- **`--background`** returns a job id almost instantly; the coordinator polls job state (§ Monitoring a Codex Job) rather than blocking.
- **Continuing a thread:** `--resume-last` (= `--resume`) with the **identical** `--cwd` — threads are found by workspace, so a mismatched `--cwd` resumes nothing.

## Plan-Approval Gate

**Sandbox write mode is pinned when the Codex app-server creates a thread; a resume cannot escalate it.** A thread first dispatched without `--write` stayed read-only under `--resume-last --write` (`apply_patch` rejected). Never plan without `--write` then resume with it.

For a well-scoped task that might write anything, dispatch the first turn with `--write`. For a genuine approval gate on large or risky work:

1. Dispatch a read-only investigation and plan without `--write`.
2. After approval, start a **fresh job** (never `--resume-last`) with `--write`, embedding the approved plan plus any revisions in its prompt.

The fresh job rebuilds context but is the only safe read-only-to-writable boundary. `delegate` § Development-Work Delegation remains the source of truth for the coordinator's plan review.

## Sandbox & Workdir — The Load-Bearing Rules

Codex runs under `sandbox_mode = "workspace-write"` (`~/.codex/config.toml`). Three rules:

1. **Write scope = cwd + the effective `writable_roots`.** Rely on the configured worktree root (`$CLAUDIUS_WORKTREE_ROOT`; see `grand-admiral` § Worktree Isolation), scratch location, and shared cargo target dir, plus `network_access = true`. Do **not** assume the configured artifacts location is writable even when config lists it; use the coordinator-owned delivery path in sibling `codex-sandbox-and-recovery.md` § `workspace-write` Config. Paths outside cwd and the effective roots are read-only.

2. **Codex `git commit` in a linked worktree is inconsistent** — one dispatch commits cleanly, the next hits "Git metadata is read-only"/`index.lock`, with identical config. **Coordinator-commit is the reliable default:** tell Codex to attempt `git add`/`git commit` last (with an explicit message), then verify via `git log`/`git status` in the worktree — never trust its self-report — and commit yourself (unsandboxed) when it didn't land. Details: sibling `codex-sandbox-and-recovery.md` § Git Commit in a Linked Worktree.

3. **Worktrees live at `<worktree-root>/<slug>`** (`$CLAUDIUS_WORKTREE_ROOT`; default `/data/git-worktrees`; slug from the startup `$PWD`), pre-created by the coordinator per `grand-admiral` § Worktree Isolation. **The broker keys off `codex-companion.mjs`'s own resolved cwd, not any path in prompt text** — a dispatch told via prompt to `cd` into a worktree still bound to the coordinator's checkout and blocked ALL writes, even on the first dispatch. Pass the worktree via `--cwd` (§ Direct Dispatch); each `--cwd` is self-contained, so N worktrees dispatch concurrently.

### Never Dispatch Concurrently to the Same `--cwd`

**Never fire dispatch N+1 at the same `--cwd` until dispatch N's job JSON shows a terminal `status`** (`completed`/`failed`). One broker serves each workspace slug (keyed off `--cwd`), not each job; same-cwd dispatches collide even minutes apart — only polling for terminal status protects, never a fixed stagger delay. A collision silently strands the earlier job at `running` forever, or instantly returns generic capabilities boilerplate with `touchedFiles: []` (looks like a trivial done, isn't). After any dispatch, check the job's `workspaceRoot` matches the intended worktree and its `rawOutput` engages the dispatched task — a suspiciously fast, generic completion is a collision red flag. Detail: sibling `codex-sandbox-and-recovery.md` § Same-`--cwd` Collisions.

## Monitoring a Codex Job

A `--background` dispatch is a detached Node process with on-disk job-state files — no agent lifecycle to watch, nothing to shut down. (`codex:codex-rescue` `idle_notification`s are worthless: jobs sat `completed` 40–85 min before the wrapper reported.)

- **Primary method: read the job's on-disk state directly** (mtime-gated, minimal fields, never the full blob) — sibling `codex-sandbox-and-recovery.md` § On-Disk Job State.
- **Get notified, don't wait for a user request:** run `<plugin-root>/scripts/codex_wait.py <job-id>`, as a `Bash` `run_in_background` call for long jobs; it exits on a terminal status, a dead `pid`, or its timeout (sibling `codex-sandbox-and-recovery.md` § Monitoring Loop). The waiter can itself be silently killed — periodically confirm it's alive; silence is not health.
- `ScheduleWakeup` is not a substitute (`/loop` dynamic-mode-only).
- The stall watchdog (`grand-admiral` § Recovery → Stall Watchdog) emits `CODEX_*` events — **mandatory** for every dispatch, but best-effort on top of the direct job-state check, never a substitute. **Codex discovery follows the coordinator's and selected team members' session IDs across the Codex store**, including worktrees outside the coordinator's checkout; `--worktrees` supplies Claude activity clocks, not Codex ownership. Don't guess the Monitor's `--session-id`: derive `--team-dir` from a spawn's own `agent_id` per `grand-admiral` § Stall Watchdog.

## Recovering a Stale Broker

Recreating a worktree at the **same path** while its broker (`app-server-broker.mjs`) still runs strands it: the next dispatch fails in ~0 s with a misleading auth-shaped error (`failed to resolve feature override precedence` / `auth.loggedIn: false`). Kill the orphaned broker, remove its `/tmp/cxc-<id>`, redispatch — commands in sibling `codex-sandbox-and-recovery.md` § Broker Recovery.
