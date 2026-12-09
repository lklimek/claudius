# CLAUDE.md

Guidance for Claude Code working in this repository.

## Project Overview

**Claudius** — development workflow skills for Claude Code and Codex at [github.com/lklimek/claudius](https://github.com/lklimek/claudius). GPL-3.0.

## Repository Structure

```
.claude-plugin/
  plugin.json       # Plugin manifest (only `name` required; skills/ auto-discovered)
skills/             # Skill definitions (directories with SKILL.md + optional resources)
agents/             # Thin identities: personality, tools, model and effort fallbacks, role-skill loading
scripts/            # Helper scripts used by skills (Python + shell)
schemas/            # JSON Schema definitions for shared data formats
```

## Roles

Working logic lives in skills. Files in `agents/` contain only identity, personality, host configuration (least-privilege `tools`, `model` and `effort` fallbacks, `color`), and mandatory role-skill loading; never duplicate workflows or policy there. Hosts supporting these identities may use them; other hosts use generic workers with the same skills. List skills in `skills:` as namespaced `claudius:<skill>` (a bare name can resolve to a bundled command), and have each body invoke them via the Skill tool at task start — teammates and `--agent` sessions get no preload, and relative links don't resolve from agent bodies. Dispatchers set model and effort on every spawn; frontmatter is only the Claude fallback.

Ordinary review uses `review-changes` basic mode. Both modes share requirements, execution-path coverage, and the [two-provider gate](skills/review-changes/SKILL.md#two-provider-gate).

## Skills

Directory with `SKILL.md` (YAML frontmatter + instructions) and optional subdirs (`references/`, `scripts/`).

```yaml
---
name: skill-name
description: When and how this skill should be invoked.
---
```

Other fields: `argument-hint`, `disable-model-invocation`, `user-invocable`, `allowed-tools`, `model`, `effort`, `context` (fork), `agent`, `background` (with fork), `hooks`.

Substitutions: `$ARGUMENTS`, `$0`/`$1`/etc., `${CLAUDE_SESSION_ID}`, `` !`command` ``.

### Bundled File References

Claude Code substitutes `${CLAUDE_SKILL_DIR}` and, in plugin skills, `${CLAUDE_PLUGIN_ROOT}` inline in the SKILL.md body and in `allowed-tools` Bash rules ([skills docs](https://code.claude.com/docs/en/skills)). Never in the Bash tool's environment, nor in reference files read via Read — there the caller writes the resolved path.

- **Instructions**: `${CLAUDE_PLUGIN_ROOT}/scripts/foo.py` for plugin-root scripts. Relative paths (`scripts/helper.py`, `[ref](references/ref.md)`) for skill-local files.
- **Other hosts**: resolve skill-relative links against the loaded file. When Claude variables are not substituted, resolve the actual plugin root before executing commands; do not pass unresolved placeholders to a shell.
- **`allowed-tools`**: anchor script rules — `Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/foo.py *)`. Rules match a literal prefix, so every body invocation must use the identical form (`${CLAUDE_SKILL_DIR}/../../scripts/foo.py` is not normalized and won't match). Grants last only for the invoking turn and, as observed on Claude Code 2.1.280 `-p`, don't apply when the model invokes the skill via the Skill tool — headless callers need their own allowlist. Some skills still use legacy path-agnostic `Bash(*foo.py *)` globs with `../..` body paths; convert both together.

## Conventions

- Names: lowercase kebab-case (`security-engineer.md`, `my-skill/`)
- Self-contained: each agent/skill works independently
- Frontmatter `description`: state **when** to use, not just what it does
- Prefer minimal tool sets; read-only agents omit Edit and keep Write only for their own reports
- `allowed-tools` Bash globs must be as specific as possible — anchored exact script names (e.g., `Bash(${CLAUDE_PLUGIN_ROOT}/scripts/gh-resolve-review-threads.sh *)`) not generic patterns (e.g., `Bash(*gh-*.sh *)`); grant only what the skill's own turn runs
- Concise by default — every change (code, docs, descriptions, instructions, commit/PR/changelog text): same value, fewer tokens.
- Frontmatter values: single-line strings, no YAML folded/literal scalars (`>`, `|`). Use long lines instead of wrapping.
- **No redundant content**: never duplicate information that lives in another skill, referenced doc, or well-known spec. If a skill loads `git-and-github`, don't repeat git commands. If it references [Keep a Changelog](https://keepachangelog.com/), don't reproduce the format. Delegate to the source — don't inline it.
- **Self-review before finishing**: scan all modified agents/skills for content that restates what a loaded skill or referenced doc already provides. Remove it.
- **New helper scripts default to Python, not Bash** — better error handling, unit-testability, and no GNU/BSD portability split to work around (see the defensive comments throughout `scripts/cargo-cached.sh` for how much that split already costs). Reserve Bash for trivial one-off glue (a handful of lines, no branching) or where the invocation context is inherently shell (a hook's `command` field). Existing Bash scripts (`scripts/cargo-cached.sh`, `scripts/gh-*.sh`, `hooks/*.sh`) are not required to be rewritten — this governs new scripts going forward.

## Development

```bash
claude --plugin-dir /home/ubuntu/git/claudius   # local testing
claude plugin validate .                         # validate manifest
```

## Versioning

**Every PR that changes plugin content MUST bump `plugin.json`'s version — exactly once per PR, before it merges** to a base branch (main/master/vX.Y-dev). Do it once you know the PR is ready, not on the first commit and not again on every follow-up commit: follow-up commits on a still-open, unmerged PR revise the same unreleased change, so re-bump only if the change's nature grows (e.g. patch → minor) — never skip the bump entirely just because it's "only one commit so far" or "not merged yet." Follow [SemVer 2](https://semver.org/).

- **Major** (x.0.0): breaking changes to agent/skill interfaces, removed components, incompatible frontmatter changes
- **Minor** (0.x.0): new agents/skills, new frontmatter fields, significant behavior changes
- **Patch** (0.0.x): bug fixes, doc corrections, minor wording changes

**Never edit `CHANGELOG.md` in a feature PR** — concurrent PRs all prepend at the same spot and conflict. Put the new version in the PR title (`fix: … (9.0.1)`); the squash commit is the change record. `CHANGELOG.md` is caught up from those commits by `/release` or a changelog-only PR, in [Keep a Changelog](https://keepachangelog.com/) format.

**Backward compatibility applies only to what's already merged to a base branch.** Code in an unmerged PR (yours or another still-open one) isn't released — freely reshape it, including its own prior commits, without preserving compatibility with itself. Compatibility constraints (and the Major/Minor bump distinctions above) only bind once a version has actually merged.

## Required Skills (plugin-dev)

Before modifying plugin components, load the matching `plugin-dev` skill from [claude-plugins-official](https://github.com/anthropics/claude-plugins-official):

- Before modifying a **skill** → load `plugin-dev:skill-development`
- Before modifying an **agent identity** → load `plugin-dev:agent-development`; keep procedures in skills
- Before modifying **hooks** → load `plugin-dev:hook-development`
- Before modifying **plugin structure or plugin.json** → load `plugin-dev:plugin-structure`
- After creating/modifying skills → apply the `plugin-dev:skill-reviewer` rubric
- After modifying plugin components → ALWAYS run `plugin-dev:plugin-validator` to check structure before finishing

When the host does not provide these named reviewers, supply their upstream rubric files to a generic validation worker.

## Safety: Destructive Data Operations

**NEVER** delete databases, wipe Docker volumes, drop tables, or perform any irreversible data loss without explicit user confirmation — even in dev environments. When a data-related error occurs (migration checksum mismatch, schema conflict, corrupt state):

1. **Present the problem** — explain what happened and why
2. **Offer options** — reset DB, revert migration, manual fix, or other recovery paths
3. **Wait for explicit user choice** — never auto-select the destructive option

This applies to all agents. Automated crash-loop recovery must never silently destroy data.

## Temporary Files

Use `tmp/` (gitignored) for eval workspaces and transient artifacts.
