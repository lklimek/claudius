# Models

Single source of the model policy: which model does which work, at what effort, and what happens when it is unavailable. Everything else links here (`delegate` § Models) and never restates it. Which tasks are tier S, I, R or M lives in `delegate` § Tiers.

## Catalog

Honor any explicit user model choice and the user's current usage-limit instructions. Otherwise choose among providers available on the host and allowed by project and review rules.

| Provider | Model | Select | Allowed uses | Effort | If unavailable | Use when |
|---|---|---|---|---|---|---|
| Claude | `opus` | Agent `model: opus` | code, review, auxiliary | `high`; `xhigh` when expected to exceed 30 min (multi-hour fix loop, whole-PR review over 2000 lines) | another eligible provider at the tier | tier S; most identities; large-context (1M) reading such as Adams' cross-repository pass |
| Claude | `sonnet` | `model: sonnet` | code, auxiliary | tier I `high` (`medium` when the brief names the exact files and expected change); tier R `medium` | another eligible provider at the tier | tiers I and R |
| Claude | `haiku` | `model: haiku` | auxiliary | `medium`; `low` only for a single known-path read or one-field answer | any eligible worker | tier M; built-in `Explore` searches (it runs on Opus unless the call sets a model) |
| Claude | `fable` | `model: fable` | auxiliary: read-only consultant | `high`; `xhigh` only when the user names it | none; park the task for the user | Deep Thought (`delegate` § Consultant) |
| Codex | Astra | [resolver](../../../scripts/codex_model.py) `astra` | code, review | `high` or higher; `xhigh` for large (many files or several hundred changed code lines) or risky code | eligible Claude model of the same tier, or stop; never Sol or Daybreak | all Codex code, plus every Codex code review |
| Codex | Sol | resolver `sol` | auxiliary non-code only; never code | `medium` | eligible Claude model of the same tier | tier R: docs and documentation review, translation, summaries, PR/issue text, CI-log triage |
| Codex | Luna | resolver `luna` | auxiliary | `medium` | eligible Claude model of the same tier | tier M |
| Codex | Daybreak | latest listed Daybreak alias supporting `high` in `$CODEX_HOME/models_cache.json` (default `~/.codex/models_cache.json`; e.g. `gpt-daybreak-blue-latest`), else the newest listed Daybreak supporting `high` | only the same brief after a safety refusal | `high` | stop and report to the user; never try other models | Sol or Astra declined on safety or security policy grounds (not a technical failure), once per brief |
| Gemini (`agy`) | Neon `gemini-4-neon-high` | `--model`; verify `agy models` lists it | code, review, auxiliary | part of the ID (`high`) | tell the user; leave the pass incomplete or use another eligible provider | any independent review (basic or full, and as the second provider of the two-provider gate), no opt-in needed; code and other work when the user opts in or the dispatch rules select her. Other Gemini models are auxiliary only |

Resolve the family at dispatch time. Resolver: `python3 <plugin-root>/scripts/codex_model.py <family>`. Check stderr even on exit 0: a missing or unsuitable catalog, a pinned-fallback warning or an account access denial makes that model unavailable; report the reason (Astra: including Trusted Access restrictions) and apply the table's fallback.

## Tier mapping

Tier definitions: `delegate` § Tiers.

| Tier | Claude | Codex | Gemini |
|---|---|---|---|
| S | `opus` `high` (`xhigh` per the catalog) | Astra `high`; code `xhigh` when large or risky | Neon `high`, reviews |
| I | `sonnet` `high` (`medium` per the catalog) | Astra `high` | none |
| R | `sonnet` `medium` | Sol `medium` | none |
| M | `haiku` `medium` | Luna `medium` | none |

Codex code is always Astra, whatever the tier; every Codex code review is Astra `high` or higher; documentation review passes follow tier R.

## Dispatch settings

1. Set model and effort explicitly on every dispatch: Agent `model` and `effort` parameters (Claude Code ≥ 2.1.292; ≥ 2.1.329 for named teammates), Codex `--model` and `--effort` or the native equivalents, Gemini effort in the model ID. An omitted effort can fall to defaults below the table: Opus `medium`, Codex Sol and Astra `low`.
2. A user-set `CLAUDE_CODE_EFFORT_LEVEL` overrides every per-agent effort; claudius never sets it.
3. Identity fallbacks: `opus` `high` for Claudius, Bilby, Nagatha, Diziet, Adams, Smythe and Marvin; `sonnet` `medium` for Trillian; `fable` `high` for Deep Thought. Claude only, used when the dispatcher sets none.

## Escalation

1. **Review rounds** (trigger and count: `delegate` § Review-Round Escalation; applies first): the task goes up one tier, M→R, R→I, I→S; S stays S at `xhigh` (Claude `opus`). Codex code goes to Astra `xhigh`; other Codex steps follow the target tier.
2. **Codex fix rounds**: code at Astra `high` rises to `xhigh` on a reported or visible blocker, or after 2 fix rounds (self-fix, test, CI, or review), continuing from the existing diff and logs, not from scratch (models under-report blockers). After a failed `high` then `xhigh` attempt, consult (`delegate` § Consultant), then park the task for the user if still blocked.
3. **Safety refusal**: Daybreak, once, per the catalog. A Daybreak decline or failure, or any other safety decline, ends the brief across providers, models and phrasings: stop and report to the user.
