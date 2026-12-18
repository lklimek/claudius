# Claudius Setup Guide

The detailed manual for [Claudius the Magnificent](README.md). Everything you need to configure, customize, and get the most out of the plugin. I trust you can follow instructions -- let's find out.

## Prerequisites

### Host Tools

Install Base on every host, then install the subsections for the workflows and project stacks you use. Commands below target Debian/Ubuntu; use the equivalent packages on other systems.

#### Base

Every installation needs Git, Python 3, and the complete dependency set imported by the report scripts:

```bash
sudo apt-get update
sudo apt-get install -y \
  git python3 python3-pip \
  python3-markdown python3-bs4 python3-jinja2 python3-markupsafe \
  python3-matplotlib python3-reportlab python3-jsonschema python3-yaml
python3 -m pip install --break-system-packages 'nh3>=0.3.6'
```

The apt packages provide `markdown`, `beautifulsoup4`, `jinja2`, `markupsafe`, `matplotlib`, `reportlab`, `jsonschema`, and `PyYAML` to the same system Python that runs the scripts. `nh3>=0.3.6` has no sufficiently current package across supported Debian/Ubuntu releases, so its narrowly scoped `--break-system-packages` command is the explicit PEP 668 escape hatch. Some renderers import format-specific packages lazily and PDF text has a raw-text fallback, but consolidation and schema validation require `jsonschema`; install the full set for supported output.

#### GitHub PR and issue workflows

Install these for GitHub PR, issue, review, and Actions workflows. If `pipx` is not already present, install it with `sudo apt-get install -y pipx` as shown:

```bash
sudo apt-get install -y gh jq pipx
pipx install ghsudo
```

- `gh` handles all GitHub API access (see [GitHub CLI Authentication](#github-cli-authentication)); `ghsudo` handles approved retries after 403/404 failures.
- `jq` is optional for the cargo/session hooks, which fail open without it.

#### Rust projects

Install these if you work on Rust projects or use the cargo-discipline hook:

```bash
sudo apt-get install -y cargo rustc
cargo install cargo-nextest --locked
cargo install sccache --locked
cargo install tree-sitter-cli --locked
cargo install cargo-audit --locked
cargo install cargo-deny --locked
cargo install cargo-vet --locked
```

- `cargo` and `rustc` have no fallback for Rust projects or the cargo-discipline hook.
- `cargo-nextest` falls back to `cargo test`.
- Tree-sitter is also the third fallback in caller lookup.

#### Go projects

Install these if you work on Go projects and want formatting, linting, secret scanning, and vulnerability checks:

```bash
sudo apt-get install -y golang-go
go install golang.org/x/tools/cmd/goimports@latest
go install github.com/golangci/golangci-lint/cmd/golangci-lint@latest
go install github.com/zricethezav/gitleaks/v8@latest
go install golang.org/x/vuln/cmd/govulncheck@latest
```

`gofmt` ships with Go.

#### Frontend projects

Install these if you work on frontend JavaScript or TypeScript projects:

```bash
npm install --global eslint prettier pnpm
```

`npm audit` ships with npm.

#### Python projects

Install these for Python projects (formatting, linting, security scanning). Each application gets its own isolated `pipx` environment; install `pipx` first if needed:

```bash
sudo apt-get install -y pipx
pipx install black
pipx install ruff
pipx install mypy
pipx install bandit
pipx install pylint
pipx install semgrep
pipx install pip-audit
```

#### Container and image scanning

Install [Trivy](https://www.trivy.dev/docs/latest/getting-started/installation/) and [Grype](https://github.com/anchore/grype#installation) with their official installers if you scan container images:

```bash
curl -sfL https://raw.githubusercontent.com/aquasecurity/trivy/main/contrib/install.sh | sudo sh -s -- -b /usr/local/bin
curl -sSfL https://get.anchore.io/grype | sudo sh -s -- -b /usr/local/bin
```

#### Cargo cache and session hooks

Install these to enable the cargo cache wrapper and its preferred safety paths:

```bash
sudo apt-get install -y coreutils findutils util-linux procps
```

`sha256sum`, `timeout`, and `mktemp` come from `coreutils`; `find` from `findutils`; `flock` from `util-linux`; and `ps` from `procps`. The cargo cache wrapper uses all of them; it falls back to plain Cargo when cache helpers are unavailable, except that target-directory isolation fails closed when it cannot be established safely. Without `mktemp` or `ps`, Cargo runs have no time limit.

#### Caller lookup

Install these for the caller-lookup workflow:

```bash
sudo apt-get install -y universal-ctags global ripgrep
```

Caller lookup falls through Universal Ctags, GNU Global, Tree-sitter, then `ripgrep`. Install `tree-sitter-cli` from the Rust projects subsection to enable that fallback.

#### PDF reports

Install these fonts for Unicode PDF output:

```bash
sudo apt-get install -y fonts-dejavu-core fonts-noto-core
```

PDF output searches DejaVu/Noto fonts or `$CLAUDIUS_PDF_FONT`; without a Unicode font it uses ReportLab's Latin-1 core fonts.

#### Optional external Codex launcher

For the optional `codex-companion.mjs` bridge documented under `delegate`, install Node.js, npm, the [OpenAI Codex CLI](https://developers.openai.com/codex/cli), and the separate `openai-codex` plugin:

```bash
sudo apt-get install -y nodejs npm
sudo npm install --global @openai/codex
```

Configure the Codex CLI in `~/.codex/config.toml` before using that bridge. Native Codex workers do not require the bridge.

#### Optional Antigravity reviewer

Install and sign in to [Google Antigravity's CLI](https://antigravity.google/docs/cli) (`agy`); Aga then becomes an eligible independent reviewer in basic and full review (`delegate` § External Antigravity launcher). Headless runs use your `agy` permission settings and stop at the first action they would ask about, so allow without asking: reading outside the working directory (`allowNonWorkspaceAccess`), writing her output files, and the commands her brief runs (`git`, `gh`, `python3`). Blanket `toolPermission: always-proceed` also lets prompt injection in a reviewed third-party PR run any command; prefer specific allow rules there.

#### Built-in stall watchdog

Install `tmux` to use the built-in stall watchdog:

```bash
sudo apt-get install -y tmux
```

The watchdog has no fallback when `tmux` is unavailable.

#### `triage-findings`

Install `fuser` from `psmisc` for stuck-port recovery in `triage-findings`:

```bash
sudo apt-get install -y psmisc
```

Stuck-port recovery has no fallback when `fuser` is unavailable.

#### `memcan`

Install Docker Compose if you use the separate `memcan` plugin:

```bash
sudo apt-get install -y docker-compose-plugin
```

#### Poetry-based releases

Install Poetry if you use the release skill on Poetry-based projects. `pipx` keeps this standalone CLI out of the externally managed system Python:

```bash
sudo apt-get install -y pipx
pipx install poetry
```

### GitHub CLI Authentication

All GitHub access (issues, PRs, reviews, Actions, code search) goes through the `gh` CLI. Authenticate it once:

```bash
gh auth login      # GitHub.com -> HTTPS
gh auth setup-git  # git credential helper for HTTPS remotes
```

For full autonomy, use a [fine-grained PAT](https://github.com/settings/personal-access-tokens/new?name=Claudius&actions=write&contents=write&issues=write&metadata=read&pull_requests=write) with these **repository permissions**:

| Permission | Access | Used for |
|---|---|---|
| **Actions** | Read and write | View workflow runs and logs, trigger workflows |
| **Contents** | Read and write | Read code, push to branches |
| **Issues** | Read and write | Create issues, add comments |
| **Metadata** | Read-only | Basic repository metadata (always required) |
| **Pull requests** | Read and write | Create PRs, review, comment, resolve threads |

For a read-only default token with approved write escalation, see [ghsudo](#ghsudo----elevated-github-access-optional).

Verify with `gh auth status`.

### Docker Compose for memcan

The `memcan` plugin requires Docker Compose for Qdrant (vector DB) and optionally Neo4j. See the [memcan README](https://github.com/lklimek/memcan) for setup instructions. Install from the `lklimek/agents` marketplace:

```
/plugin marketplace add lklimek/agents
/plugin install memcan@lklimek
```

## Roles as Skills

| Name | Skill |
|------|-------|
| Claudius | `grand-admiral` — coordination |
| Nagatha | `architecture` |
| Adams | `review-changes` — global-optimum and reuse pass |
| Bilby | `coding-best-practices` — implementation |
| Marvin | `review-changes` — requirements, correctness, and consistency pass |
| Smythe | `security-best-practices` — security audit pass |
| Trillian | `technical-writing` |
| Diziet | `product-design` |
| Deep Thought | `delegate` — consultant: read-only advice |

Version 10 moves agent logic into skills. In Claude Code, the nine `agents/` identities (`claudius:<identity>`) add personality, model and effort fallbacks (see each file's frontmatter), a least-privilege tool list (except the unrestricted coordinator), and preloaded namespaced skills (`claudius:<skill>`); each body also invokes those skills through the Skill tool, because teammates and `--agent` sessions get no preload. Dispatchers still set model and effort per spawn (`delegate` § Models). In Codex, native workers load the same skills directly. The external Codex launcher instructions are references under `delegate`, loaded conditionally when Codex is available and external delegation is relevant. Without it, delegation continues with available native workers.

### Review modes

- **Basic**: `/review-changes` or `/review-changes basic` — one strong independent reviewer by default checks requirements and all execution paths.
- **Full**: `/review-changes full` (or ask for a "grumpy review") — independent security, global-optimum/reuse, and correctness passes, including for tiny diffs.

`review-pr <PR>` defaults to basic. Add `full` for the specialist audit. Both modes apply the [two-provider gate](skills/review-changes/SKILL.md#two-provider-gate) and require complete coverage.

### Visual comparisons

Invoke `visual-diff` with OLD, NEW and OUTPUT (`/visual-diff` in Claude, `$visual-diff` in Codex) to compare web pages, generated reports, desktop apps or supplied screenshots. It produces spotlight annotations and an offline gallery, with old/new sliders when paired captures exist. It requires Python 3, Pillow and NumPy; capture uses the host's browser or desktop tooling. Outputs stay outside the repository.

### Headless GUI testing

Invoke `headless-gui` to launch, read and drive a desktop GUI app on a machine without a display. It starts its own virtual display (Xvfb, Openbox) and accessibility bus, so it never touches another desktop. It needs `xvfb openbox dbus-daemon libglib2.0-bin xdotool scrot xclip at-spi2-core python3-pyatspi` (`session.py check` lists what is missing; installing needs root).

### Optional Plugin Dependencies

Some workflows use external plugins for specialized capabilities. These plugins are optional.

| Role | External Skill | Plugin | Benefit |
|-------|---------------|--------|---------|
| Bilby | `frontend-design` | [`claude-plugins-official`](https://github.com/anthropics/claude-plugins-official) | Design quality guidance for high-fidelity UI work |
| Bilby | `rust-analyzer-lsp` | [`claude-plugins-official`](https://github.com/anthropics/claude-plugins-official) | LSP diagnostics, go-to-definition, type inference for `.rs` files |
| `claudius` (all workflows) | `lessons-learned` | [`memcan`](https://github.com/lklimek/memcan) | Persistent lessons-learned memory across sessions |

> **Note:** `plugin.json` does not yet support a `dependencies` field. Until then, install optional dependencies manually.

## ghsudo -- Elevated GitHub Access (Optional)

**What this does:** ghsudo adds a **two-token model** for GitHub access: your default `gh` token is read-only, and write operations require explicit human approval via a GUI dialog. This is **optional** -- by default, Claudius uses your `gh` token directly for all operations. Install ghsudo only if you want an extra approval gate on write operations.

**How it works:**

1. Claude operates day-to-day with a **read-only** GitHub token (clone, fetch, view PRs, read issues).
2. When a command needs write access (push, merge, create PR), GitHub returns 403 Forbidden.
3. Claude re-runs the failed command through `ghsudo <command>`.
4. ghsudo detects the target org, shows a GUI dialog (or terminal prompt) with the exact command, and waits for human approval.
5. If approved, ghsudo decrypts that org's **read-write** token and re-executes with `GH_TOKEN` set. The write token exists in memory only for the duration of that single command.

Supports **per-organization tokens** -- each GitHub org/owner gets its own encrypted read-write token. The target org is auto-detected from `-R owner/repo` flags or git remotes.

**Prerequisites:**

- `pipx install ghsudo` (`sudo apt-get install -y pipx` first if needed)
- `gh auth setup-git` -- configures git's credential helper so HTTPS remotes work with `gh`
- Git remotes must use HTTPS (`https://github.com/...`), not SSH -- update with:
  `git remote set-url origin https://github.com/OWNER/REPO.git`

**Step 1 -- Log in to `gh` with a read-only token:**

```bash
gh auth login
```

When prompted, select **GitHub.com -> HTTPS -> Paste an authentication token**. Use a [fine-grained PAT](https://github.com/settings/personal-access-tokens/new) with **read-only** repository permissions (Contents: Read, Metadata: Read). This becomes Claude's default token -- it can browse code and PRs but cannot modify anything.

Then configure git to use this token for HTTPS operations:

```bash
gh auth setup-git
```

**Step 2 -- Generate a read-write token and store it with ghsudo:**

Create a second [fine-grained PAT](https://github.com/settings/personal-access-tokens/new) scoped to the target organization with **read-write** permissions:

- **Contents:** Read and write (push, create branches)
- **Pull requests:** Read and write (create, merge, comment)
- **Issues:** Read and write (create, comment, label)
- **Workflows:** Read and write (if CI is needed)
- Add other permissions as needed for your workflow.

Then store it with ghsudo (per org, per machine):

```bash
ghsudo --setup dashpay    # store write token for dashpay org
ghsudo --setup lklimek    # store write token for lklimek org
ghsudo --list             # see stored orgs
```

| Option | Description |
|--------|-------------|
| `<command...>` | Default: show approval dialog -> decrypt -> execute with elevated token |
| `--org ORG` | Specify target org (auto-detected from `-R` flag or git remote if omitted) |
| `--no-gui` | Skip GUI dialog, use terminal prompt only |
| `--setup <org>` | Prompt for PAT, validate, encrypt, store for org |
| `--verify [org]` | Verify specific org's token, or all if omitted |
| `--revoke [org]` | Revoke specific org's token, or all if omitted |
| `--list` | List orgs with stored tokens |

See [ghsudo on GitHub](https://github.com/lklimek/ghsudo) for full documentation and security details.

## Recommended Permissions

The autonomous skills (`review-dependency`, `review-pr`, `check-pr-comments`, `review-changes`) issue git and GitHub CLI commands. Without pre-approved permissions, Claude Code will prompt you to confirm each command interactively -- which defeats the purpose of autonomous operation.

Copy [`settings.example.json`](settings.example.json) into your project's `.claude/settings.json` to auto-approve the commands these skills need. The example includes a deny list that blocks destructive operations (force push, hard reset, branch force-delete) regardless of what is allowed.

> **Note:** The maintainer typically runs Claude Code with `--dangerously-skip-permissions` in an isolated environment, so the permission list in `settings.example.json` may be incomplete or outdated. PRs improving it are welcome.

## Skill Catalog

| Name | Description |
|------|-------------|
| `bug-investigation` | Investigate reported bugs, reproduce symptoms, and establish root cause |
| `bye` | End-of-session teardown -- shut down agents, remove worktrees, reconcile work |
| `check-pr-comments` | Verify that PR review comments are addressed in code, then reply to or resolve threads; optional triage-compatible report |
| `architecture` | System boundaries, design trade-offs, dependency evaluation, implementation plans |
| `coding-best-practices` | Universal rules for TDD, self-review, quality-tool timing, comments, logging and review output, plus the Rust policy (typed errors, cargo wrapper discipline) |
| `delegate` | Choose whether, how, and at what model and effort level to delegate work; review-round escalation; the read-only Deep Thought consultant; agent prompt requirements, the single-agent plan/TDD/implement/self-review loop (≤1000 LOC), and durable tracking of delegated work |
| `dependabot-merge` | Bulk-process dependabot PRs -- audit, comment, merge safe ones, rebase failures |
| `git-and-github` | All git/gh commands, GitHub interactions, the commit-push-PR workflow, and access-denied issues |
| `grand-admiral` | Multi-agent orchestration -- spawning, isolation, coordination, recovery |
| `headless-gui` | Drive and verify desktop GUI apps on a headless machine: private display and accessibility bus, accessibility-tree-first reading, state-based waits |
| `lessons-learned` | Extract and save reusable learnings from the session |
| `merge-base` | Careful merge of remote base branch into current feature branch |
| `pr-fleet` | Drive PRs through the push, bot-review, and fix loop: whole-PR review per push, push batching, round close, merge question |
| `product-design` | Requirements, domain analysis, user flows, accessibility, developer experience |
| `release` | Bump version (SemVer), update changelog, commit, push, and create GitHub release |
| `report-format` | Unified review report format for all finding-producing agents |
| `review-changes` | Independent basic or full specialist review, with consolidated findings and opt-in validation |
| `review-dependency` | Security-focused dependency update review |
| `review-pr` | Audit and review pull requests |
| `security-best-practices` | Router to language-specific security pitfall references (Rust, Go, Python, TypeScript) beyond general OWASP knowledge; fixes the citation vocabulary for security findings |
| `severity` | Consistent severity classification (CRITICAL-INFO) for review findings |
| `technical-writing` | Documentation authoring and review, verified examples, migration guides |
| `triage` | Reproduce and root-cause GitHub issues, assess severity, and post status |
| `triage-findings` | Interactive finding triage -- classify in browser, decisions feed back to Claude |

## License

This project is licensed under the [GPL-3.0 License](https://www.gnu.org/licenses/gpl-3.0.en.html).
