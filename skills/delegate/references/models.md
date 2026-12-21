# Models

Single source of the model policy: levels, models, effort, fallbacks and escalation. Everything else links here (`delegate` § Models) and never restates it. The coordinator picks the level for each task; guidance is below.

## Levels

Models of one level are equivalent across providers.

| Level | Claude | Codex | Gemini (`agy`) | Default effort |
|---|---|---|---|---|
| TOP | `opus` | Astra | Neon `gemini-4-neon-*` | `high` |
| MID | `sonnet` | Sol | Hydrogen `gemini-4-hydrogen-*` | `high` for code, `medium` otherwise |
| LOW | `haiku` | Luna | Flash (current one in `agy models`) | `medium`; Claude `low` only for a single known-path read or one-field answer |

- **TOP**: security, consensus, funds, concurrency, architecture and planning, unreproduced bugs, cross-cutting doctrine, risky or large code. `xhigh` when work is expected to exceed 30 min (multi-hour fix loop, whole-PR review over 2000 lines) or is large (many files, several hundred changed code lines).
- **MID**: well-specified changes, tests, refactors, docs, translation (a TOP pass reviews fidelity-critical text), PR/issue text, summaries.
- **LOW**: simple tasks: lookups, searches, field extraction, small known edits, summaries. Never reviews.
- **Every review runs on a TOP model**, documentation review included. The reviewer's provider differs from the author's (`delegate` § Independent Verification); the two-provider gate is `review-changes` § Two-provider gate.

## Catalog

| Provider | Model | Select | Level | Allowed uses | If unavailable |
|---|---|---|---|---|---|
| Claude | `opus` | Agent `model: opus` | TOP | code, review, auxiliary; large-context (1M) reading such as Adams' cross-repository pass | another TOP model; never silently MID; none eligible: stop and report |
| Claude | `sonnet` | `model: sonnet` | MID | code, auxiliary; no reviews | another MID, else TOP |
| Claude | `haiku` | `model: haiku` | LOW | simple tasks; built-in `Explore` runs on Opus unless the call sets a model | any eligible worker |
| Claude | `fable` | `model: fable` | none | read-only consultant (Deep Thought, `delegate` § Consultant): `high`, `xhigh` only when the user names it | none; park the task for the user |
| Codex | Astra | [resolver](../../../scripts/codex_model.py) `astra` | TOP | code, review, auxiliary | another TOP model; never Sol, Daybreak or silently MID |
| Codex | Sol | resolver `sol` | MID | code, auxiliary; no reviews | another MID, else TOP |
| Codex | Luna | resolver `luna` | LOW | simple tasks | any eligible worker |
| Codex | Daybreak | pinned `gpt-6.1-sol` (Sol 6.2 lacks Daybreak; the `gpt-daybreak-*-latest` aliases were retired 2026-12-18, never use them) with `--cyber-access-program daybreak_blue` (`codex exec`); not resolver-selected | none | only the same brief after a safety refusal, effort `high` | stop and report to the user; never try other models |
| Gemini (`agy`) | Neon | `--model <id>`; verify with `agy models` | TOP | code, review (any independent review, no opt-in needed), auxiliary | another TOP model; none eligible: tell the user, leave the pass incomplete |
| Gemini (`agy`) | Hydrogen | `--model <id>`; verify with `agy models` | MID | code (opt-in or selected by the coordinator), auxiliary; no reviews | another MID, else TOP |
| Gemini (`agy`) | Flash | `--model <id>`; verify with `agy models` | LOW | simple tasks | any eligible worker |

Gemini effort is part of the model ID; pick the variant from `agy models`. Resolve the Codex family at dispatch time with `python3 <plugin-root>/scripts/codex_model.py <family>`. Check stderr even on exit 0: a missing or unsuitable catalog, a pinned-fallback warning or an account access denial makes that model unavailable; report the reason (Astra: including Trusted Access restrictions) and apply the fallback. Honor an explicit user model choice and the user's current usage-limit instructions.

## Dispatch settings

1. Set model and effort explicitly on every dispatch: Agent `model` and `effort` parameters (Claude Code ≥ 2.1.292; ≥ 2.1.329 for named teammates), Codex `--model` and `--effort` or the native equivalents, Gemini effort in the model ID. An omitted effort can fall to defaults below the table: Opus `medium`, Codex Sol and Astra `low`.
2. A user-set `CLAUDE_CODE_EFFORT_LEVEL` overrides every per-agent effort; claudius never sets it.
3. Identity fallbacks: `opus` `high` for Claudius, Bilby, Nagatha, Diziet, Adams, Smythe and Marvin; `sonnet` `medium` for Trillian; `fable` `high` for Deep Thought. Claude only, used when the dispatcher sets none.

## Escalation

1. **Review rounds** (trigger and count: `delegate` § Review-Round Escalation): after the 3rd review round of a PR that still has blockers, raise the model one level: LOW→MID, MID→TOP, TOP `high`→`xhigh` (Gemini: the next Neon effort variant if listed, else no further step). Later rounds step again; TOP `xhigh` is the ceiling.
2. After a failed TOP attempt at its highest available effort (`xhigh`, or `high` where no higher variant is listed), consult (`delegate` § Consultant), then park the task for the user if still blocked.
3. **Safety refusal**: when a Codex model declines on safety or security policy grounds (not a technical failure), reroute the same brief to Daybreak, once, with `--effort high`; verify the flag reaches the job, else report. A Daybreak decline or failure, or any other safety decline, ends the brief across providers, models and phrasings: stop and report to the user.
