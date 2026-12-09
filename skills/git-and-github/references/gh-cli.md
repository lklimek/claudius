# GitHub CLI

All GitHub API operations use the `gh` CLI and the wrapper scripts at `<plugin-root>/scripts/`.

Full `gh` reference: <https://cli.github.com/manual/>

## Quiet reads

`gh` 2.106+ prints an eight-line `gh event listen` hint on stderr when viewing an open PR, with no config toggle. Add `2>/dev/null` to hint-emitting read-only calls in agent commands. Check the exit code of `gh` itself (use `--jq` or shell `pipefail`) and rerun failures with stderr visible. For PR state and waits use [pr_watch.py](#pr-waiter-pr_watchpy), for failed CI logs `ci_failures.py`, for review threads `pr_threads.py` (PR-review reference, § Wrapper Scripts) — not hand-run `gh pr view`/`gh pr checks`/`gh run view`/`gh api` sequences.

## Creating a PR

Check for a PR template first:

```bash
git ls-tree HEAD --name-only -r .github/ | grep -i pull_request_template
```

If a template exists, fold its required content into the linked skeleton below. See the main skill's §Creating a PR for the rationale (plain language up top, technical detail in `Detailed discussion`).

Fill in the PR-body skeleton (`git-and-github` § Creating a PR links it; fenced block only, not the page's title or prose), and save it to a file for local review. Once the coordinator pushes the reviewed head, create the draft explicitly from that branch:

```bash
gh pr create --draft --base <base> --head <published-branch> --title "<type>: <description>" --body-file /path/to/filled-in-pr-body.md
```

## Reviewing a PR

The full procedure (fetching PR context, deduplication, diff verification, posting draft reviews) is the PR-review reference that `git-and-github` § Reviewing a PR links.

## Using `gh api`

**Avoid `gh api`** — prefer high-level `gh` subcommands. Use `gh api` only for read-only queries when no subcommand exists. Never use `gh api` for write operations — use wrapper scripts or `gh` subcommands instead.

Prefer `--jq` over `| jq` — `--jq` is processed internally by `gh`, avoiding shell expansion issues (`!` triggers history expansion).

**`-f` vs `-F` footgun**: `-f key=value` ALWAYS sends a raw string, even when the value starts with `@` — it does NOT read the file. Only `-F key=@filename` (capital F) triggers type detection and reads the file. `-f body=@c1.md` silently posts the literal string `"@c1.md"`. To send a body from a file, always use `-F body=@file`.

## Issues

Check for issue templates before creating:

```bash
git ls-tree HEAD --name-only -r .github/ | grep -i issue_template
```

If none exists, fill in the issue-body skeleton (fenced block only; `git-and-github` § Issues links it), save the completed body to a file, then:

```bash
gh issue create --title "<title>" --body-file /path/to/filled-in-issue-body.md
```

## PR waiter (`pr_watch.py`)

`python3 <plugin-root>/scripts/pr_watch.py` — `--repo owner/name` (or `REPO`) outside a checkout, `--help` for all options:

- `snapshot [--gate-bot <login> [--gate-marker <text>]] [--gate-feed-url <url>] <pr> [<pr> ...]` — one-shot read, one block per PR: state, draft, head vs the same-named local branch (`same`/`ahead`/`behind`/`diverged`/`none`), base, title, merge state and conflicts, review decision, stack (native position or a non-default base), failed/pending/cancelled checks, unresolved threads by author, Hygiene, gate. Exit 0 = every field known; 2 = something unknown or failed, named on the block's last line.
- `gate --gate-bot <login> [--gate-marker <text>] [--gate-feed-url <url>] <pr>` — one-shot observation of a bot's mutable status comment and optional review snapshot. Match the live head; conflicting evidence stays unknown. Exit 3 = observed running; 0 = known non-running; 2 = unknown/error. No exit code grants push or completion permission. `GATE_BOT` / `GATE_MARKER` / `GATE_FEED_URL` set defaults; markers default to `<login>-gate` (case-insensitive).
- `watch [--no-events] [--quiet-init] [--oneshot] [--ignore-pending] [--checks <regex>] [--gate-bot <login> [--gate-marker <text>]] [--gate-feed-url <url>] [--feed-max-age <seconds>] <pr> [<pr> ...]` — emits for a new head, unresolved thread, submitted verdict or review body (latest 100 reviews examined), failed check attempt, or current-head gate verdict. Removals, progress, cancellations and thread replies alone do not emit. The first reading prints unless `--quiet-init`. Output shows current PR state, review decision, unresolved threads, checks and configured adapters. `--ignore-pending` hides pending checks and build progress and groups pending review messages. `--interval` (120 s; `PR_WATCH_INTERVAL`) controls full readings. Conditional probes (`--probe-interval`, 30 s; `PR_WATCH_PROBE_INTERVAL`; 0 disables) trigger an early reading when data changes. Failed fetches are reported once per outage; stale Hygiene blocks are omitted. `--oneshot` exits 0 on the first event batch or 2 after 5 consecutive failed full readings for every PR.
- On GitHub.com with `gh` 2.105+ and preview access, an [event](https://docs.github.com/en/integrations/how-tos/using-github-event-streams) triggers a full reading. Each distinct PR in the batch has one listener and the same subscription is reused across runs until it expires. Polling still catches lost events, gate comment and PR body/Hygiene edits, and check starts. Attached listeners double both polling intervals. Unsupported or disconnected listeners use the original intervals. Use `--no-events` for polling alone.
- For background waits use `--quiet-init --oneshot`, with `--checks` scoped to required checks. Bound the wait and read current PR state before relaunching. Check for green CI, merge or closure separately (`snapshot`).

`python3 <plugin-root>/scripts/ci_failures.py [--repo owner/name] (<pr> | --run <id>)` — failed jobs of the PR head (or one run) with a bounded log excerpt ending at the last `##[error]` (`--lines`, `--max-jobs`), then pending and cancelled names. Exit 2 incomplete (fetch error, no checks, log unavailable), else 1 any failed/cancelled (even with checks pending), else 3 pending, else 0 green.

With a configured `--gate-feed-url`, `watch` enriches emitted events with current-head snapshot evidence, once per batch; feed-only changes do not generate events. Failure/staleness is unknown without hiding the GitHub event. `--feed-max-age` defaults to 900 s. The model interprets the evidence.

## Elevated Permissions (ghsudo) -- Optional

If using a **read-only default token** with `gh`, install [ghsudo](https://github.com/lklimek/ghsudo) (`pip install ghsudo`) for write operations. When a `gh` or `git` command fails with HTTP 403 (Forbidden), 404 (Not Found), or "Resource not accessible", re-run it through ghsudo. The `scripts/gh-*.sh` wrappers do this once themselves, also for a triage-role token's GraphQL FORBIDDEN "does not have the correct permissions to execute"; never re-run them by hand. **Never fork the repository** — forking creates a separate repo and breaks push/PR workflows. GitHub may return 404 instead of 403 for private resources when the token lacks permissions.

`resolveReviewThread` FORBIDDEN "Resource not accessible by personal access token" (also under ghsudo) means a fine-grained PAT without that access: resolve the thread in the GitHub UI, or use a classic PAT (`repo` scope); `gh-resolve-review-threads.sh` says so and exits 1.

```bash
ghsudo <original-command-and-args>
# Or with explicit org:
ghsudo --org dashpay <original-command-and-args>
```

```
ghsudo [--org ORG] <cmd> | --setup <org> | --verify [org] | --revoke [org] | --list
```

ghsudo auto-detects the target org from `-R owner/repo` flags or the current repo's git remote, then shows a GUI popup (or terminal prompt) with the exact command and org for user approval. If approved, it re-executes the command with the org's stored read-write token.

- Exit code 4 -> no token stored. Tell the user to run `ghsudo --setup <org>` to configure their read-write PAT.
- Exit code 2 -> user denied the request. Do not retry.
- Exit code 3 -> no GUI and no terminal available. Inform the user.

## Troubleshooting

* `gh` fails with network/connection errors -> sandbox is blocking `api.github.com`. Fix: add `"api.github.com"` to `sandbox.network.allowedDomains` in `settings.json`. Fallback: `dangerouslyDisableSandbox: true` on the Bash tool call.
* `gh` fails with "Projects (classic)" GraphQL error -> `gh` version is outdated, upgrade needed.
