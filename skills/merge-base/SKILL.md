---
name: merge-base
description: "This skill should be used when the user asks to \"merge the base branch\", \"update this feature branch from base\", or resolve conflicts while merging base into a feature branch. It merges the remote base into ordinary or manual-stack branches and routes native stacks to their linear update procedure."
allowed-tools: Read, Grep, Glob, Edit, Write, Bash(git branch --show-current), Bash(git status*), Bash(git rev-parse *), Bash(git fetch --all --prune), Bash(git symbolic-ref refs/remotes/origin/HEAD*), Bash(git merge-base *), Bash(git log *), Bash(git diff *), Bash(git merge *), Bash(git add *), Bash(git commit --no-edit), Bash(gh pr view *), Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/branch_rebase.py *)
---

# Merge Base Branch

Merge the remote base branch into the current feature branch: pre-merge analysis, conflict resolution, behavioral change report. **Before syncing**, detect [native stack membership](../git-and-github/references/stacked-prs.md#detect-the-kind), including the bottom layer. For a native layer, skip all merge steps. The coordinator follows the [linear update or repair procedure](../git-and-github/references/stacked-prs.md#native-stacks); delegated workers stop and report. When the user asks to rebase an ordinary or manual-stack branch instead, run `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/branch_rebase.py <remote>/<base> [--old-base <old-parent>] [--test "<cmd>"]` (backup ref, range-diff, patch check, push lease); it never pushes, and the force-push still needs user approval (git-and-github Safety Rule 2). **Output**: summaries only — never dump raw diffs, file contents, or initial state unless asked.

## 1. Sync

`git fetch --all --prune`, then merge the branch's own upstream if it has one (`git merge --no-edit @{upstream}`). **For ordinary and manual-stack branches, merge only. Never `git pull`** (its `--upload-pack` runs arbitrary code). Conflicts here are resolved per step 4.

## 2. Base Branch

If the caller supplies an already resolved remote/base ref, use that ref after fetching its remote; do not rediscover or replace it with the default branch. Substitute that remote/base for `origin/<base>` in the following steps.

Otherwise resolve from PR metadata (prints the bare branch name `<base>`); fall back to the repo default branch (prints `origin/<base>` already — do not prefix it again); if neither resolves, ask the user:

```bash
gh pr view --json baseRefName -q .baseRefName
git symbolic-ref refs/remotes/origin/HEAD --short
```

Merge from `origin/<base>` (the remote-tracking ref the fetch just updated) — never the local base branch, which may be stale.

## 3. Pre-Merge Analysis

Read both sides' logs and diffs since `git merge-base origin/<base> HEAD` internally. Find files modified on both sides AND **semantic overlaps** — no textual conflict, but upstream changed something local code relies on (a signature, a default, a schema). Tell the user in a few lines: what each side changed, overlapping files, semantic overlaps.

## 4. Merge

```bash
git merge origin/<base> --no-edit
```

On conflicts, per file: resolve preserving both sides' intent (when ambiguous, preserve existing behavior), `git add <file>`, and present a summary table — not raw source:

| Area | Ours | Theirs | Resolution |
|---|---|---|---|
| `function_name()` | Added X | Changed Y | Combined: X + Y |

**Do not wait for approval**: once every conflict is resolved, `git commit --no-edit`; the table and the step 5 report are the deliverable.

## 5. Behavioral Change Report

The key deliverable: anything in the merge result that could change runtime behavior — upstream signature changes affecting local callers, changed defaults (config, function, env fallbacks), control-flow changes in overlapping code, schema/API changes, lock files merged to incompatible versions, upstream imports shadowing local ones, tests that may now fail. Assign an overall **Risk Factor (0–100%)**, the likelihood of unintended behavioral change:

- **0–20%**: routine, disjoint changes
- **21–50%**: minor touches — new defaults, backward-compatible parameters
- **51–80%**: significant — modified control flow, changed defaults affecting existing callers, schema changes
- **81–100%**: breaking — incompatible signatures, algorithm swaps, data format changes

```
## Behavioral Change Report — Risk: <N>%

### Safe Changes
- <file> — <what changed, why it's safe>

### Changes Requiring Attention
- <file> — <what changed, potential impact>

### Relevant Upstream Contributors
| Author | Key Changes |
|---|---|
| @<github-handle> | <PR(s) that caused conflicts or semantic issues> |

### Recommended Follow-up
- [ ] <action items, if any>
```

Safe changes first. Contributors: only the upstream authors whose changes caused conflicts or flagged items. If clean (risk ~0%), say so in one line and skip the sections.

## Error Recovery

On any mid-merge failure: `git merge --abort`, report what happened, and let the user decide.
