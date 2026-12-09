---
name: delegate
description: "This skill should be used before delegating work to an agent (one spawn or a whole wave) and when the user says \"spawn an agent\", \"delegate this\", \"parallelize this\", \"use a subagent\", \"send this to Codex\", \"use Codex Astra\", \"ask Aga\", \"use Antigravity\", or \"ask Deep Thought\". It covers the spawn decision (inline vs spawn, model and effort tier, batching), review-round escalation, the read-only consultant, required prompt contents, WHAT-not-HOW development briefs with the one-agent plan/TDD/implement/self-review loop for changes up to 1000 LOC, durable tracking of multi-step work, and external Codex dispatch, job monitoring, and broker recovery."
---

# Delegate

Load before the first native worker dispatch of a session; re-read after compaction. Use the host's available tools (`spawn_agent`/native messaging in Codex, `Agent` workers in Claude). Supply skill paths explicitly. Named identities (Claude `claudius:<identity>` agent types) add personality, a least-privilege tool list (the coordinator is unrestricted), preloaded skills, and model and effort fallbacks, but no working logic; in Claude prefer the matching identity over a generic worker. Other hosts use generic workers with the same skills.

Resolve relative links from the loaded skill file. If the host does not substitute `${CLAUDE_PLUGIN_ROOT}` or `${CLAUDE_SKILL_DIR}`, replace them with the verified installation paths before running a command. Never assume they are shell environment variables.

## Pre-Delegation Checklist

Before sizing or dispatching workers, apply [git-and-github](../git-and-github/SKILL.md) § PR Scope and Size to the plan. Identify one problem and estimated code-line count per proposed PR; split oversized or unrelated work into smaller PRs before implementation. Worker batching or file-scope splitting does not replace PR decomposition.

1. **Total scope size** — sum the estimated diff (excluding comments) across the whole batch, not per item. Under ~300 lines total (soft): do it in the coordinator, or reuse a worker already live in scope through native messaging. Required independent reviews are exempt from this size threshold.
2. **Genuine parallelism** — a real wall-clock or file-independence need, or would sequential merely take "a bit longer"? No real need → one agent, sequential. Tightly coupled cross-file work → one agent, never a parallel split.
3. **Reuse** — an agent already live in the same file/domain scope? → `SendMessage` it (`grand-admiral` § Agent Reuse).
4. **Model tier and context** — set model and effort explicitly on every dispatch (§ Token Economy); identity frontmatter is only a fallback. Prepare the context packet before a tier-I or tier-S dispatch (§ Context Preparation).
5. **Worktree** — code-mutating agents: pre-create it and inject the resolved SHA; never rely on `isolation: "worktree"` (`grand-admiral` § Worktree Isolation).
6. **Monitoring** — track native worker IDs or external launcher jobs per `grand-admiral` § Recovery → Stall Watchdog.
7. **Development work?** — brief the goal, acceptance criteria, and supporting context (§ Development-Work Delegation).
8. **Tracked?** — one entry per dispatched unit in the durable file (§ Tracking).

**Anti-pattern — file-independence is not spawn-justification.** Four doc-only fixes, each under 20 lines in its own file, got four Opus spawns — the batch belonged to one agent. Independent files justify a separate worktree or commit, NOT automatically a separate agent.

## Token Economy

1. **Spawn discipline**: inline small/sequential work in the warm parent context. Spawn ONLY for genuinely parallel independent work, large scope (~20k+ output tokens, many files), or required context isolation.
2. **Provider and model**: follow the user's current usage-limit and model instructions. Choose among providers available on the host and allowed by the user, project and review rules, at the task's tier (§ Tiers). Read dependency source even after a passing scan. When Codex is selected, apply [Codex routing](references/external-codex-dispatch.md#routing), including native workers. Gemini code and reviews require [Neon](references/external-agy-dispatch.md#model).
3. **Read discipline**: Grep/Glob first, Read with offset/limit. Delegate unavoidably large fetches for concise extraction (`git-and-github` § Context Management).
4. **Coordinator context**: the inline-vs-spawn axis is bounded-vs-bulk, not small-vs-large. Inline only BOUNDED work; anything pulling in bulk or unbounded data (large files, logs, wide searches) goes to a disposable subagent so those bytes never enter the coordinator's context. For long sessions, summarise completed work to the tracking file and rely on compaction rather than carrying full history.

### Tiers

| ID | Tasks | Claude | Codex ([Routing](references/external-codex-dispatch.md#routing)) | Gemini |
|---|---|---|---|---|
| S | Every code review pass; security (crypto, auth/key handling, network/transport, deserialization, untrusted input, dependency audits, every dependency bump until `review-dependency` clears it, large or opaque diffs); consensus; funds/wallet; concurrency; architecture and planning; requirements/path analysis; substantive or risky implementation; unreproduced bugs; cross-cutting doctrine | `opus` `high`; `xhigh` when expected to exceed 30 min (multi-hour fix loop, whole-PR review over 2000 lines) | Astra `high`; code outside Routing's Astra list: Sol `xhigh` | Neon `high`, reviews |
| I | Well-specified few-file changes, bug fixes with a clear repro, tests, refactors, dependency bumps `review-dependency` classified as non-security, lint fixes | `sonnet` `high`; `medium` when the brief names the exact files and expected change | Sol `high` | — |
| R | Docs and documentation review passes, translation and localisation (normative text included), PR/issue text, TODO grooming, research and reading summaries, CI-log triage, thread summaries, conflict-free base merges, CI watch | `sonnet` `medium` | Sol `medium` | — |
| M | File location, field extraction, small known edits, lookups, searches | `haiku` `medium`; `low` only for a single known-path read or one-field answer | Luna `medium` | — |

1. **Explicit model and effort**: every Agent and Codex dispatch sets both: the Agent tool's `model` alias and `effort` parameters (Claude Code ≥ 2.1.292; ≥ 2.1.329 for named teammates), Codex `--model` and `--effort` or the native equivalents; Gemini effort is part of the model ID. An omitted effort can fall to defaults below the table: Opus `medium`, Codex Sol and Astra `low`.
2. **Reasons**: a dispatch above the task's tier, or above the identity's fallback, carries a one-line reason in the dispatch message or tracking entry: `escalation: <N> review rounds`, or uncertain adequacy limited to security, consensus- or funds-critical reasoning, cross-cutting design or doctrine, concurrency, or an unreproduced bug. Document size or importance never counts. The table's own effort qualifiers (such as `xhigh` when expected to exceed 30 min) need no reason. Below an identity's fallback but within the task's tier needs no reason; never dispatch below the task's tier without one.
3. **Fidelity-critical translation**: tier R translates; a tier-S pass reviews the result.
4. **Explore**: the built-in `Explore` agent runs on Opus unless the call sets a model; tier-M searches pass `model: haiku`.
5. **Effort override**: a user-set `CLAUDE_CODE_EFFORT_LEVEL` overrides every per-agent effort; claudius never sets it.

Identity fallbacks: `opus` `high` for Claudius, Bilby, Nagatha, Diziet, Adams, Smythe and Marvin; `sonnet` `medium` for Trillian; `fable` `high` for Deep Thought.

### Review-Round Escalation

1. **Trigger**: a task on a PR with more than 5 review rounds goes up one tier: M→R, R→I, I→S; S stays S at `xhigh` (Claude `opus`). Codex: code escalated to or within S goes to Astra `high`, work already on Astra to `xhigh`; other steps follow the target tier's column. Reason line: `escalation: <N> review rounds`.
2. **Review round**: one distinct `commit_id` among the PR's submitted reviews (GitHub Reviews API) by anyone but the PR author that are `CHANGES_REQUESTED`, or `COMMENTED` with a non-blank body or at least one inline comment that is not a thread reply. Several such reviews on one head count once. `APPROVED`, `DISMISSED` and `PENDING` reviews, reply-only reviews, conversation-tab comments and local pre-push reviews never count.
3. **Count** read-only: `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/review_rounds.py <owner/repo> <pr>` prints `review_rounds: <N> @ <head sha>`.
4. **Record** that line in the PR's tracking entry (§ Tracking). Recount at each round close (`pr-fleet` § Round close) and before every dispatch for that PR.

## Independent Verification

1. Identify who performed the work being checked (implementation, review, or any other artifact), including its model/provider when known.
2. Use a different eligible provider for verification when available.
3. For PRs covered by `review-changes` § Two-provider gate, dispatch the required pair of reviewers independently of the author and of each other.
4. PR-comment verification workers get the `check-pr-comments` [verify-only brief](../check-pr-comments/references/verify-worker.md).

## Context Preparation

Before a tier-I or tier-S dispatch, assemble a concise context packet proportional to the task. Reuse known context; bound discovery to what removes likely repeated searches. For a small, obvious task, existing paths and references may suffice; skip a separate discovery worker when its dispatch and handoff would cost more than direct execution.

Use the coordinator for bounded lookups, or a reused/suitably cheaper worker for mechanical discovery under the dispatch rules above. Choose its tier per § Token Economy.

Supply the packet alongside the required brief and context digest:

- Candidate layers/modules, file paths, entry points, and relevant symbols, with source references; mark uncertain ownership.
- Applicable project instructions, architecture/style documentation, and analogous existing code.
- Related tests, documented validation commands, and any existing reproduction evidence.
- Open questions; separate verified observations from hypotheses. Prefer paths and short excerpts over whole files or raw search output.

Treat candidate files as starting points, not implementation boundaries. Leave diagnosis and solution design to the tier-I or tier-S worker; require it to verify key evidence against live files and expand discovery as needed. Assess savings by total task cost, including discovery, handoff, repeated searches, and rework.

## Scaling

**Splitting:** large tasks (50+ files) → multiple agents of the same type with different file scopes by package/module/layer.

**Batching:** merge small tasks so each agent gets roughly 300+ lines of work (soft target; a small follow-up to a live agent is still fine via `SendMessage`). Respect specialization boundaries — don't merge frontend with backend, security with docs, or unrelated domains; group by same layer, language, agent type.

## Agent Prompt Requirements

Agents have NO conversation history. Every prompt MUST include:

1. **Role/scope** — what to do, focus area. Development work: goal, acceptance criteria, and supporting context without prescribing the solution (§ Development-Work Delegation).
2. **File list** — explicit paths or globs; for development work, supply discovered candidates as starting points (§ Context Preparation).
3. **Output format** — structure, severity, where to write. Standalone agents write to `<tmpdir>/<agent-name>-report.md` (session dir: `mktemp -d /tmp/claudius-XXXXXX`); named teammates report via `SendMessage`. Each agent reports skills used. For user decisions, give the user's language and point to [grand-admiral § User Decisions](../grand-admiral/SKILL.md#user-decisions).
4. **Constraints** — what NOT to do.
5. **Context digest** — goal, non-goals, operational profile (invocation, concurrency reality, failure cost, each with evidence), UX/DX priorities; `review-pr` § Context Digest. Unevidenced fields are `unknown`, never guessed.
6. **Change visibility** — how to see what changed: `git diff` AND `git status` (untracked files are invisible to `git diff HEAD`), `git show`, or explicit paths.
7. **Worktree base sync** (code-mutating) — absolute worktree path plus a resolved SHA and `git merge --ff-only <sha>` as first action; never a branch name or symbolic ref (`grand-admiral` § Worktree Isolation).
8. **Prior knowledge** — MemCan results relevant to the task (§ MemCan Context Injection).
9. **Bug/diagnosis tasks** — quote the user's exact reproduction steps and the literal entry point (button/command); instruct "trace from this entry point; if you can't reproduce the observed symptom, you haven't found the cause — see `bug-investigation`".
10. **Skills** — give absolute paths to the role's skills (or `claudius:<skill>` names for the Skill tool) and tell the worker to load them and their dependencies first. All code workers load `coding-best-practices`; findings producers also load `report-format` and `severity`. Never assume frontmatter preloading: teammates and `--agent` sessions don't get it.
11. **Cargo scope** (code agents) — name the narrowest cargo scope allowed (`-p` covering its files) and brief the OUTCOME ("clippy clean and tests green for `-p X`"), never a command chain. Require the ledger evidence line (command, tree key, exit, log path) and the provenance check in the report (`grand-admiral` § Verification Economy). Workspace-wide runs only for real cross-cutting regression risk.
12. **Executable brief** — require only tools the worker actually has. A leaf worker does not dispatch peers; supply an external validation rubric as reading material when needed.
13. **Reporting channel** — state that the agent is always a subagent, never the top-level session: inline assistant text reaches no coordinator. Give the exact `to:` value (the coordinator's identity, or `team-lead`); `to:"main"` is rejected for a named subagent and has orphaned full reports. A correctly addressed agent that goes silent is not necessarily idle — `grand-admiral` § Recovery → Reporting Channel Failures.

### MemCan Context Injection

Before spawning (skip for trivial tasks): `search(query="<2-4 keywords: domain terms, API names, error text>", project="<repo>")` — the MCP tool directly, not the save/dedup workflow `lessons-learned` owns. Keep score ≥ 0.7, max 5; inject as `## Prior Knowledge (from MemCan)`, one bullet per memory: `- <memory text> [id: <short-id>]`. Do not assume the worker has the coordinator's memory tools.

## Development-Work Delegation

**Brief WHAT, not HOW.** Implementation workers (nicknamed Bilby) load `coding-best-practices`. Review, security, docs, and UX delegation keep the file-list briefing above.

- **Stay high-level.** Brief the goal, acceptance criteria, Prior Knowledge, and the context packet (§ Context Preparation). Read source to locate evidence and analogues, without prescribing an implementation approach; the worker validates and extends this starting context.
- **Evidence is not a verdict.** Logs plus a suspected cause are useful, but label the cause a hypothesis and tell the agent to verify or refute it before proposing implementation. Never ask an agent to implement a coordinator hypothesis on faith.
- **Coordinator selects the gate.** Well-scoped work runs through the single-worker loop below. For large or risky work, request a plan first and approve it within existing authorization. External launchers with immutable write permissions require a fresh writable job after a read-only plan.
- **Review scope**: requirements fit, architecture fit, conflicts with other in-flight agents — not implementation correctness (QA's job afterward).
- **User involvement**: when the plan is genuinely ambiguous/high-stakes, explicitly requested, or a loaded skill requires a user decision (such as dependency defects in `bug-investigation`) — otherwise approve or send back revisions autonomously.
- **Design artifacts**: when requirements, UX specs, or architecture need work, apply `product-design` or `architecture`; a separate worker is warranted only by the dispatch rules above.

### Single-Agent Loop (bug fix or change ≤1000 LOC)

One agent at tier I or S (§ Tiers; Codex per [Routing](references/external-codex-dispatch.md#routing) when selected, including its escalation; follow any standing dev-routing preference) runs the implementation cycle, with no phase handoffs within it. The coordinator then applies the independent-review threshold in `coding-best-practices` § Workflow Discipline. Put the loop in its brief:

1. **Plan** — investigate, decide the approach, note it briefly before writing code.
2. **TDD** — tests first; they must fail before implementation.
3. **Implement** — until tests pass.
4. **Self-review** the full diff: correctness, edge cases, duplication, comment discipline, formatting/linting (`coding-best-practices`). This author check precedes any required independent review.
5. **Self-fix, then repeat 4–5** until a pass finds nothing new; cap at 5 passes (Codex Sol: 2, for Astra handover per Routing), then stop and report the remainder.

Out-of-scope findings go in the final report, never fixed inline (`coding-best-practices` § Cross-Cutting Rules, PR scope). Ambiguous requirement, no reproduction, or a capped loop → surface to the coordinator rather than guess. The agent commits and stops. The coordinator completes required local review and fixes before pushing per `git-and-github` § Before Every Push. Final report: approach, tests added, self-review passes, fixes applied, what was left out of scope.

## Consultant

Deep Thought gives advice, not verdicts; it is not a worker tier. In Claude, dispatch `claudius:consultant-deep-thought`; other hosts use a read-only worker on their strongest model.

1. **Triggers**: the coordinator consults, on its own or a worker's request, only when:
   a. a diagnosis is stuck: two hypotheses refuted, or no reproduction after `bug-investigation`;
   b. a design trade-off has no clear winner after the architecture pass;
   c. agents, reviewers or sources give conflicting evidence;
   d. author and reviewer still dispute a finding after one exchange;
   e. a tier-S task failed at `xhigh`, before parking it.
   Never for routine tasks or tasks that merely feel important.
2. **Packet**: the coordinator prepares a bounded § Context Preparation packet plus the exact question and the decision it feeds, what was tried and ruled out with evidence, and the constraints.
3. **Dispatch**: `fable` `high`; `xhigh` only when the user names it. Read-only: no edits, builds, shell or long tasks. It messages only the coordinator that asked.
4. **Answer** once: recommendation, reasoning, confidence, and what would falsify it.
5. **Use**: verify the answer against live code and evidence before acting; log question, answer and outcome in tracking. One consult per question; a repeat needs new evidence.

## Tracking

An in-context checklist dies on compaction — exactly how multi-task work silently drops tasks. Applies to solo, delegated, and multi-agent work alike.

- **In-session**: a plain file outside any git tree and outside anything wipeable (not `/tmp`). One entry per logical unit (dispatch, phase, file group) before starting; update as units start, complete, or block; **after compaction or any context loss re-read it** — never assume the in-context view is complete.
- **Cross-session / cross-project**: `memcan:todo` only for work that must survive a `/clear` or restart, or spans projects. Scope by `project` = repo short name from `git remote get-url origin`; `list_todos(project=<repo>, status="pending")` at session start recovers what a previous session left.

## Scope

This skill owns whether/how to dispatch, capability selection, briefs, consults, and tracking. Coordinator lifecycle, worktrees, recovery, and multi-project management live in `grand-admiral`.

## External Codex launcher

Optional integration: first check whether external Codex dispatch is available through the host's tools or an installed launcher. If unavailable, skip bridge-specific procedures and use an eligible worker.

When Codex is available and external dispatch is relevant, load [external-codex-dispatch.md](references/external-codex-dispatch.md) for the `codex-companion.mjs` bridge. Load [codex-sandbox-and-recovery.md](references/codex-sandbox-and-recovery.md) only when that bridge needs sandbox, monitoring, collision, or broker guidance. Native Codex workers use the same model routing and skip bridge-specific procedures. The integration does not override role skills or select the default host.

## External Antigravity launcher

Optional integration: when `agy` is installed and an Antigravity worker (Aga) is relevant, load [external-agy-dispatch.md](references/external-agy-dispatch.md). If unavailable, continue without her; do not install `agy`.
