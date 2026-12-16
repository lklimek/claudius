---
name: git-and-github
description: "This skill should be used when running git or gh commands, interacting with GitHub, resolving git and gh access or permission-denied failures, or when the user says \"push\" or asks to \"commit and push\", \"create a PR\", \"ship this\", \"open a pull request\", or \"publish this branch\". It defines commit, push, PR, issue, and review conventions, the commit-push-PR workflow, the attribution footer, and the safety rules for publishing."
---

# GitHub Workflow

**Tooling**: `git` for repository operations; `gh` CLI and the `scripts/gh-*.sh` wrappers for all GitHub API operations — see [gh-cli.md](references/gh-cli.md) for the wrapper catalog, `ghsudo` usage, and exit codes.

**Attribution**: every commit, PR, issue, and comment posted to GitHub **must** include this footer (blank line before it) — except a bot command whose protocol requires an exact body (e.g. `/skip-bots`):

```
<sub>🤖 Co-authored by [Claudius the Magnificent](https://github.com/lklimek/claudius) AI Agent</sub>
```

## Before Starting Work

1. Verify you're on a base branch — if on an unrelated feature branch, switch to base or confirm with user.
2. Pull (fast-forward only). On diverged history, rebase if trivial, otherwise alert user.
3. **Always search for related work first**: open and closed issues and PRs on the same or a similar topic (keywords, error text, touched paths; `gh search issues`, `gh search prs` with `--limit`). Found → link it, build on it, or ask the user; never duplicate in-progress work.

## PR Scope and Size

One PR addresses **one problem**; include only its necessary implementation, tests, and documentation. Separate unrelated fixes even when their combined diff is small. Keep it one thread from creation: scripts, dev tooling, and docs apart from product features; refactors apart from behaviour fixes.

Target **fewer than 3000 changed code lines**; **5000 is the hard maximum**. Count added plus deleted code lines, including tests and generated/vendored code, across the PR's merge-base (three-dot) diff against its intended base; exclude comments, blank lines, and documentation. For a stacked PR, use its immediate parent branch, not the root base, so ancestor changes are not counted again.

Apply this during planning: at 3000–5000 lines, seek smaller coherent PRs; above 5000, split the plan into separate PRs **before implementation**. Use dependency-ordered stacks (§ Before Every Push → Stacked PRs) when needed; each PR must have a focused, reviewable scope. Recheck scope and actual size before each push; if the cap is exceeded, propose a split plan and obtain human feedback before restructuring or publishing.

## Committing

Create feature branches; NEVER commit to a base branch. [Conventional commits](https://www.conventionalcommits.org/en/v1.0.0/#summary) (`feat`, `fix`, `docs`, `refactor`, `test`, `chore`, `perf`; `!` for breaking changes), message passed via HEREDOC, ending with the trailer `Co-Authored-By: Claude <your-model-name> <noreply@anthropic.com>` — your actual current model, never a version copied from a doc. Never create or edit `CHANGELOG.md` in a feature PR — concurrent PRs conflict on it; it is written at release time (`release` skill). Exception: a project policy that explicitly requires a per-PR entry.

## Before Every Push

**Wait for bots and branch writers.** Hold the push while a bot is reviewing the current head or an agent is writing to the branch. Reconcile their commits. A pending review request or debounce alone does not mean a review is running. Use configured repo evidence, such as `pr_watch.py` ([gh-cli.md](references/gh-cli.md) § PR waiter) or [Reviewsys](references/reviewsys.md). Resolve unknown bot activity with current evidence. If activity stays unknown or work is still active after about 30 minutes, report the blocker and keep commits local.

**Always integrate the PR's base.** Fetch the remote and resolve the current PR base from GitHub metadata; before a PR exists, use the documented target branch or repository default. Verify that the freshly fetched remote base is an ancestor of `HEAD` (`git merge-base --is-ancestor <remote>/<base> HEAD`; `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/git_state.py . --fetch --base <remote>/<base>` shows it as `-0` behind, with dirty state, in-progress operations and the live remote head). A stale local base or an earlier session check is insufficient. For a stacked layer, native or manual, follow [stacked-prs.md](references/stacked-prs.md): its base is taken in only on that file's triggers, so a layer's own change is pushed on its current tip without the ancestry requirement. Otherwise, if behind, invoke [merge-base](../merge-base/SKILL.md) with the resolved ref. Validate the result and recheck ancestry before pushing. If fetching, base resolution, integration, or the final ancestry check fails, stop the push and report the blocker. Apply this gate to every push, including follow-ups and retries.

**Finish the change locally.** After integrating the base, commit and validate the complete change on a clean worktree. Run the required independent review against the intended base and local head (§ Creating a PR, [pr-fleet](../pr-fleet/SKILL.md) § Internal review, and `coding-best-practices` § Workflow Discipline). Commit all required fixes and re-review as needed until coverage is complete and the final PR diff is cleared. Before pushing, recheck bot activity, fetch the base again and confirm the worktree is clean. For required reviews, match the base and head SHAs and, on creation, the planned title and body. Re-validate and re-review if any reviewed input changes. The coordinator pushes the cleared head once per request or bot round, with `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/gated_push.py --pr <n> --expect-head <reviewed-sha> [--gate-bot <bot>] [--stacked]` (`--stacked` for a stacked layer's own change; mechanical gates, lease-only force, `ls-remote` verification; exit 3 = HOLD). It does not replace the review gate or force-push approval; on 403 wrap the whole command in ghsudo, and keep PR edits separate.

**Stacked PRs**: identify native membership even for the bottom PR targeting trunk. Read [stacked-prs.md](references/stacked-prs.md) before creating, updating, or merging a stack layer. Size and conflict checks use the layer's immediate base.

## Commit, Push, PR Workflow

On a bare "push", "commit and push", "create a PR", "ship this", or similar — always the full workflow, PR included:

1. **Feature branch**: on a base branch (`gitStatus` "Main branch", else `git remote show origin`), fetch and create one (`feat/`, `fix/`, `chore/` …) per § Committing.
2. **Version bump**: when the project's `CLAUDE.md` defines a versioning policy, the PR carries exactly one bump before merge — none again on a branch that has one, re-bumped only if the SemVer category grows (`coding-best-practices` § Unmerged code isn't released).
3. **Commit** per § Committing and Safety Rule 3.
4. **Review and fix locally** per § Before Every Push. For a new PR, prepare its title and body for the pre-push review below.
5. **Push once** after all gates clear. Create the draft from that reviewed head. For an existing PR, sync its title and body with the final change and reconcile § Readiness. For PRs assigned to Reviewsys, [request expedited review](references/reviewsys.md#work-and-requests).

## Pull Requests

### Creating a PR

Check for a PR template first; if one exists, fold its required content into the skeleton linked below rather than replacing it.

The PR body **must lead with a plain-language summary before any implementation detail** — a technical product manager or external reviewer with no code context must understand everything before `Detailed discussion` at a glance. Fill in the skeleton from [pr-body-template.md](references/pr-body-template.md) (fenced block only, not the page's title or prose).

**`TL;DR` / `User story` / `Scenario` are user-facing** — plain language only: no specialized terms, internal implementation details, or code identifiers. Describe strictly user-observable behavior (for an API/CLI, the calling developer *is* the user). `User story` uses the same "As a `<role>`..." shape as Issues below, phrased for a change already made. `Scenario` isn't only for bugs: for a new feature, `Actual behavior` is what's missing/impossible today, `Expected behavior` is what becomes possible after this PR — no failure required. For a pure internal change with no user-observable effect, drop `User story` and `Scenario` and say so in `Detailed discussion`. Note blocking relationships (prerequisite for / depends on / stacked atop PR #N) in `Detailed discussion`.

**`Detailed discussion` is for implementors and AI agents** — as technical as needed. Fill its `Out of scope` and `Known limitations` from creation (`None` when empty), plus `Threat model` when the PR touches security-sensitive code.

`TL;DR` → `User story` → `Scenario` → `Detailed discussion`, in that order. Always create PRs as drafts; native stack layers per [stacked-prs.md](references/stacked-prs.md) § Creating PRs.

**Review before creation**: run [review-pr](../review-pr/SKILL.md) in local mode on the committed diff and planned title/body before the first push, whatever the size. For an existing empty PR, do this before its first push carrying changes. Pass the mode explicitly: full by default (shared or often-used code, workflows, interfaces), basic for contained effects (isolated module, test, or tooling). Report findings in chat and finish the local fix/review loop before publishing.

**Readiness**: a PR is ready when it targets the base branch, is not blocked by another PR, is not labelled `postponed`, and required internal review is complete with its blockers addressed; otherwise draft. A native stack layer counts as targeting the base and is not blocked by the layers below it: merging it lands them too, each gated by approval and passing checks ([stacked-prs.md](references/stacked-prs.md)). Keep new PRs draft on creation. Reconcile on later updates or readiness requests, and when blockers, target, or label change. Where CI skips drafts, dispatch the needed workflows on demand (`gh workflow run`).

**PR descriptions describe net final state only** — no development history, changelog, or iteration/debugging narrative; that belongs in commit messages. `### Actual behavior` (the pre-existing problem being solved) and concise final `### Testing` results describe state, not history, and are expected.

### Reviewing a PR

**Never submit a final review (approve/request-changes). Always create draft/pending reviews** — the user publishes them. Before posting any review comment, read [pr-review.md](references/pr-review.md): fetching PR context, deduplication, diff-bounds verification, inline comments.

### Issues

Before creating, run § Before Starting Work step 3 — duplicates found → show the user and ask before proceeding. If an issue template exists, fold its required content into the skeleton rather than replacing it.

Issue bodies use the same plain-language-first skeleton as PRs (see §Creating a PR): fill in [issue-body-template.md](references/issue-body-template.md) (fenced block only) — `TL;DR` → `User story` → `Scenario` → `Detailed discussion`. `User story`: "As a **\<role\>**, I want to ..., to achieve ..." — multiple personas fine, repeat the line. Append the attribution footer last.

### Requesting Reviewers

`${CLAUDE_PLUGIN_ROOT}/scripts/gh-request-reviewer.sh <owner/repo> <pr_number> <reviewer> [reviewer ...]` for every reviewer request (multiple reviewers, `@copilot`). `@copilot` requires `gh` ≥ 2.88.0 — on failure, check `gh --version` and escalate to the user if an upgrade is needed.

## Safety Rules

1. **Pushing is coordinator-only.** Spawned/specialist agents never push — they commit and stop, and the coordinator pushes on their behalf. A coordinator push to a feature branch needs no confirmation, its own discretion. Publishing anything else to GitHub (PRs, issues, comments, reviews) still requires explicit confirmation, even if the user agreed earlier. **Never push to a base/protected branch** (`main`, `master`, `dev`, `vX.Y-dev`, or any other configured trunk or protected branch) — that's not a confirmation gate, it's an outright block; if a base-branch push is ever genuinely warranted, the human does it.
2. **Native-stack feature branches require linear history.** The coordinator is pre-approved to force-push native-stack rebases and linearization with `--force-with-lease` pinned to the checked remote tip ([procedure](references/stacked-prs.md#native-stacks)), only where it allows an update. Other force-pushes are user-only. Never amend commits. Safety Rules 1 and 8 still apply.
3. **Never `git add .` or `git add -A`** — stage specific files; check for `.env`, credentials, or secret files before staging and warn if found.
4. **Never use interactive flags** (`-i`); **never skip hooks** (`--no-verify`) unless explicitly requested.
5. **Avoid `gh api`** — prefer high-level `gh` subcommands and the wrapper scripts. Use `gh api` only for read-only queries with no subcommand equivalent (with `--jq`, not `| jq` — `!` triggers shell history expansion); never for writes. Exception: `gh api graphql` for mutations with no CLI equivalent (e.g., thread resolution).
6. **Never fork repositories** — forking creates a separate repo and breaks the workflow. On 403/404 or "Resource not accessible" from `gh` or `git push`, retry the same command through [ghsudo](https://github.com/lklimek/ghsudo) if installed, else ask the user.
7. **Sandbox**: `gh`/`ghsudo` need network access to `api.github.com`. Preferred fix: add `"api.github.com"` to `sandbox.network.allowedDomains` in `settings.json`. If unconfigured and `gh` fails with network errors, fall back to `dangerouslyDisableSandbox: true` on the Bash call.
8. **User-only actions** — ask one question per action; earlier or blanket consent does not carry over: dismissing a bot's `CHANGES_REQUESTED` review; posting a bot-override command (e.g. `/skip-bots`); retargeting, unstacking, or merging a PR (a user-confirmed `dependabot-merge` run covers its merges). Editing `.github/workflows/` when the permission classifier blocks it: ask for one-time consent, then make the edit.

## Context Management — Large GitHub Responses

For read-only PR output, apply [Quiet reads](references/gh-cli.md#quiet-reads).

`gh` output can run 10k+ tokens (file lists, diffs, review threads, CI logs). Delegate unbounded calls — `gh pr diff`, `gh pr view --json files`, `gh-fetch-review-comments.sh`, `gh run view --log` (`ci_failures.py` returns a bounded failure excerpt), `gh * list`/`gh search *` with many results — to a disposable subagent that returns a concise summary (`Explore` for read-only extraction, `general-purpose` when writes are needed; level per `delegate` § Models), telling it exactly what to extract and in what format. Bounded calls (single `gh pr view`/`gh issue view` with selected `--json` fields, single commit) are fine directly.
