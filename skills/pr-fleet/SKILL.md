---
name: pr-fleet
description: "This skill should be used when driving one or several open GitHub PRs through the push, bot-review and fix loop until each waits only for the maintainer — e.g. \"babysit these PRs\", \"drive the PR fleet\", \"get these PRs merge-ready\", \"handle the bot reviews\". It sets when the internal whole-PR review runs, which findings justify a push, when a round closes, when to take in the base, and when to ask the maintainer to merge."
allowed-tools: Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/pr_watch.py *), Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/ci_failures.py *)
---

# PR Fleet

Coordinator rules for driving PRs until only maintainer actions remain. A delta over [git-and-github](../git-and-github/SKILL.md) (push gates, § Readiness, user-only actions, [stacked PRs](../git-and-github/references/stacked-prs.md)), [check-pr-comments](../check-pr-comments/SKILL.md), [review-changes](../review-changes/SKILL.md), and [grand-admiral](../grand-admiral/SKILL.md) — load them. Bot logins, gate markers and status feeds are repository-specific: take them from project or user instructions. The waiter and readers are plugin scripts ([gh-cli.md § PR waiter](../git-and-github/references/gh-cli.md#pr-waiter-pr_watchpy)); replace hand-run `gh pr view`/`gh pr checks`/`gh api` queries with them.

## Loop

Per PR: one worktree and one owning implementer, reused for every round (`grand-admiral` § Agent Reuse); decisions go to tracking (`delegate` § Tracking); PR heads come from `gh` and git, not notes.

1. **Prepare locally**: finish and commit the change or the round's approved fixes (§ Fix pushes). Integrate the current base per `git-and-github` § Before Every Push and validate.
2. **Internal review**: review the local diff, fix findings and re-review as needed (§ Internal review).
3. **Push once**: the coordinator publishes the finished head per `git-and-github` § Before Every Push, with its `gated_push.py` command directly or as one line of a queued script (not granted here: it can force-push with a lease).
4. **Bot round and CI**: after the final push and once the PR exists, request [expedited review](../git-and-github/references/reviewsys.md#work-and-requests) if Reviewsys is a reviewer. For other bots, skip a separate request if the push schedules their review. Observe the pushed head (§ Round close): wait with `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/pr_watch.py watch --quiet-init --oneshot <pr>...`, then read state, checks, threads, Hygiene and gate in one call with `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/pr_watch.py snapshot <pr>...`.
5. **Decisions**: use `check-pr-comments` for every bot and human comment. Record the maintainer's choice with its ID and thread links, then return to 1 when fixes are due.

Use [grand-admiral § User Decisions](../grand-admiral/SKILL.md#user-decisions) for every maintainer question.

Done = only maintainer actions remain: required local and external reviews complete with acceptable verdicts on the current head, its CI green, every comment decided and executed. Resolved threads alone prove no approval.

## Internal review

Before every push carrying production code, including internal and CI fixes, run independent `review-changes` basic on the **whole PR** (`<base>...<local-head>`) for any reviewer model. Fix every valid in-scope finding, blocking or not (aim: a clean bot verdict; only a `severity` § 5 proportionate deferral may stay, with its disposition), and clear the resulting whole diff before pushing. Apply the same scope when marking ready or taking over a PR. For a new PR or an existing empty PR's first changes, use `git-and-github` § Creating a PR.

- **Dispositions**: every finding gets a recorded disposition with the review: `fixed <sha>`, `invalid` (evidence), `out of scope` (link), or `not fixed` (reason, e.g. a proportionate deferral per `severity` § 5); none is silently dropped. Dismissing a MEDIUM+ finding as invalid needs a check by a provider other than the one that raised it. LOW findings are never escalated to the user as separate decisions.
- One PR per review. Select reviewers independent of the author through `review-changes` and `delegate`. Apply the `review-changes` § Two-provider gate before declaring an affected PR merge-ready.
- Pass the maintainer's earlier per-ID decisions on the PR as the review's prior decisions (`review-changes` § 1).
- A coordinator audit never replaces this review. Tests-only, docs-only, empty and tree-identical merge pushes skip the fleet review unless another gate requires it. Reuse completed coverage only under `review-changes` § Modes.

## Fix pushes

Fix every valid in-scope finding locally, `blocking` or not (§ Internal review). Include approved external fixes and finish review before the round's single push. A `non_blocking` finding alone never triggers a push, except an introduced MEDIUM+ defect.

## Round close

A round closes only with the CI result on the pushed head. Red CI is a finding of that round — read it with `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/ci_failures.py <pr>` (failed jobs with a bounded log excerpt); pending required checks are not green; skipped checks count as absent and block nothing. On close, recount review rounds (`delegate` § Review-Round Escalation).

## Base updates

Push to take in the base only when the PR conflicts with it or CI is red because of it, together with the round's fixes when there are any. Other pushes take it in through `git-and-github` § Before Every Push. For native stacks, use the [linear update and repair procedure](../git-and-github/references/stacked-prs.md#native-stacks), only in the cases it allows: a merged parent alone never triggers a restack. A stacked PR, native or manual, takes in its parent only on a GitHub-reported base conflict or user request (`stacked-prs.md`); its own fixes are plain commits on its current tip, never combined with taking in a newer parent, and a change to a lower layer triggers nothing above it. The red-CI exception applies to ordinary PRs only. Existing merge commits on a layer block readiness; repair them only on the same two triggers. Never update a PR that waits only for the maintainer — a new head resets bot reviews, CI, and approvals.

## Merge question

After the third bot round (a push with its bot reviews and CI; not a review round) and completion of required internal reviews, ask the maintainer once: merge now or one more round. List the open items with their merge class (`severity` § 5) and a recommendation — merge and decline the rest, or one more round because of a named blocker.

## Maintainer-only actions

`git-and-github` § Safety Rules (8) owns the list. Dismiss a bot's `CHANGES_REQUESTED` only on the maintainer's request for that PR; no standing authorisation exists, even once every blocker is decided.
