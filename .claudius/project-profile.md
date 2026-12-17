Reviewers: rate harm against Critical assets; a precondition outside Threat model or under an Accepted risks line (on the surface it names) is low-likelihood and trips no blocker gate, still reported.

# Project profile — lklimek/claudius

Read by AI reviewers and raters (`severity` skill, `skills/severity/references/system-rating.md` § Project profile). Every claim below is a maintainer decision of 2026-12-17; nothing is measured. Paths are relative to the repo root.

**Project type:** tooling/CLI
- `skills/**`, `agents/**`, `hooks/**`, `scripts/**`, `schemas/**`, `.claude-plugin/**`, `settings*.json` → development and agent tooling for Claude Code and Codex (skills, agent identities, hooks, Python and shell helpers). Run by one developer on their own machine. Not a service, not an end-user product. Source: maintainer decision 2026-12-17.
- `tests/**` → the type of the code they test. Source: maintainer decision 2026-12-17.
- `.github/**` → CI tooling for this repo. Source: maintainer decision 2026-12-17.
- `README.md`, `SETUP.md`, `CHANGELOG.md`, `references/**` → documentation. Source: maintainer decision 2026-12-17.

**System & scale:** one developer's own machine; no shared server. Source: maintainer decision 2026-12-17.

**Threat model** (source: maintainer decision 2026-12-17):
- In: accidents (wrong repository or account, destructive command, wrong target of a push or delete).
- In: concurrent sessions or agents of the same user colliding (shared state directories, worktrees, caches, displays, ports).
- In: malformed or unexpected input from external services (GitHub API, package registries, model output): the tool fails loudly, not silently.
- Out: a hostile process of the same OS user.
- Out: other local users and physical access.
- Out: a hostile but legitimate external service (GitHub API or any service a script calls), beyond failing loudly on unexpected answers.

**Critical assets** (most important first; source: maintainer decision 2026-12-17):
1. User secrets and credentials (tokens, keys, `.env` files) never reaching logs, reports, commits or GitHub.
2. User data and repositories (no destructive action outside what the user asked).
3. Correctness of tool output (reports, verdicts, queue scripts).
4. Convenience.

**Accepted risks** (source: maintainer decision 2026-12-17; each applies to the whole repository):
- AR1 Hardening against a hostile process of the same OS user. Reason: outside the maintainer's threat model.
- AR2 Other local users and physical access. Reason: outside the maintainer's threat model.
- AR3 A hostile but legitimate external service (for example the faucet or the GitHub API) beyond failing loudly. Reason: outside the maintainer's threat model.

**Anchors:** none recorded yet.
