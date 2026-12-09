# Cargo Verification — Reference

Detail behind `grand-admiral` § Verification Economy and the cargo rules of § Worktree Isolation. Read before briefing or verifying agents that run cargo, when a build lands in the wrong target dir, when locating a wrapper-built artifact, or when pruning build dirs.

## Verification economy

Every cargo build/test/clippy pays a compile-time floor that no cache erases. The cargo-discipline hook (`hooks/cargo-discipline.sh`) and the verification ledger (`scripts/cargo-cached.sh`; `CLAUDIUS_CACHE_DIR`, XDG cache dir by default) make redundant runs visible and replay a recorded pass instead of recompiling; failed runs are never recorded, so they always re-run.

- **Verification is a role, not a step every agent repeats.** Bilby runs the narrowest relevant scope once through the wrapper before committing; Marvin owns adversarial execution; a programme-manager coordinator executes nothing — it verifies by reading ledger records and logs.
- **Targeted scope throughout — CI is the full-suite backstop.** Never mandate a full local suite run, including at the merge gate (`coding-best-practices` § Code Quality Tool Timing).
- **A ledger record IS the verification.** `{command, tree, exit 0, log path}` whose `tree` is the CURRENT tree means that command passed on exactly this code. `tree` is the working tree's git tree OID (tracked plus untracked non-ignored files): compare it with `git rev-parse <commit>^{tree}`. `dirty: true` means the content was uncommitted at run time and `head` is only its parent. The replay key derives from `tree`, not HEAD, so committing unchanged content replays. It also covers the toolchain, build and test-runner env (`CARGO_*`, `RUST*`, `NEXTEST_*`; secret-looking names excluded), the Cargo configs Cargo reads from the cwd and `$CARGO_HOME`, the checkout, the invocation dir and the command; a `build.rs` that embeds the git HEAD (vergen, `git describe`) can change output under the same key, so force a re-run when that matters.
- **Post-merge re-verification is cheap.** A merged tree is a new `tree`; re-running each contributing agent's own scope costs only the per-command floor — no forced full workspace run.
- **Feature matrices are per-tree, not per-agent.** Never brief two agents to run the same feature-combination sweep.
- **Stale diagnostics**: check the ledger for the current `tree` first; a fresh build is warranted only when no record exists (`CLAUDIUS_FORCE=1` only to re-test a suspected flaky pass or corrupted fingerprint; failures re-run anyway).

## Provenance check

A green exit and an aggregate pass count are not proof — `cargo test <filter-matching-nothing>` exits 0 and prints "test result: ok". Every verification report must grep the ledger log for the specific new/changed test names and confirm `passed + filtered == expected total`. A green whose log doesn't name your tests is not a green. This also catches residual target-dir collisions where auto-derivation didn't apply.

## Same-HEAD hazard (confirmed silent corruption)

N worktree agents forked from the SAME commit sharing a target dir (an unwrapped `cargo build`, or auto-derivation failing, e.g. `cargo metadata` resolution failed) produce identical artifact paths; cargo mtime-checks A's edits against B's binary, declares A "fresh", and runs B's binary — reporting B's result as A's. A sub-few-second "fresh" `cargo test`/`clippy` result during a same-commit wave is not trustworthy on its face; `cargo-cached.sh` warns on implausibly fast real runs (`CLAUDIUS_MIN_PLAUSIBLE_DUR`) — treat that as a hard re-verify signal.

## Target-dir isolation

- A raw `cargo build` NOT routed through `scripts/cargo-cached.sh` uses the machine's shared target dir and sccache from `~/.cargo/config.toml` — never override `CARGO_TARGET_DIR` for those builds (the hook denies it).
- ANY invocation routed THROUGH `cargo-cached.sh` auto-derives a per-checkout target dir from the checkout's absolute path (worktree, independent clone, submodule alike) — no coordinator action, no per-agent env var. The hook forces `test`/`clippy`/`nextest` through the wrapper; a routed `build` isolates too.
- Bare `cargo metadata` OUTSIDE the wrapper reports the shared dir, NOT the isolated one — don't locate a wrapper-built artifact with it.
- Lock-wait contention across agents building DIFFERENT commits in the shared dir is rare, and queueing beats a cold cache — distinct from the same-HEAD hazard above.

Knobs: `CLAUDIUS_TARGET_PREFIX` places the path-hashed dirs under a chosen root (e.g. `/data/target/<hash>`); unset keeps `<canonical>/claudius-checkouts/<hash>`. An explicit `CARGO_TARGET_DIR` via `CLAUDIUS_ISOLATE_TARGET=1` takes precedence — a manual escape hatch, never routine. `CLAUDIUS_MIN_FREE_GB` (default 10, `0` = off): a real build exits 75 without running cargo when the target dir's filesystem has less free space; the message names the dir to prune. Replays and introspection commands are unaffected. `CLAUDIUS_CARGO_TIMEOUT_SECONDS` (default 3600, `0` = off) bounds cargo's own run time, excluding build-slot waits: on expiry the run's processes (Cargo's tree and, with `/proc`, everything that inherited the run's marker, except daemons that left the session, such as a shared sccache server) get TERM, then KILL after 10 s, and the wrapper exits 124 without a ledger record. Cargo stays in the caller's process group, so the caller's signals reach it unchanged.

Caveats:

1. Derived dirs accumulate PERMANENTLY with no automatic GC (deleting build dirs is destructive) — periodic manual pruning is the coordinator's/user's job.
2. The key cannot see inside submodules: while one has local changes, runs are unrecorded. Gitignored build inputs and files outside the checkout other than Cargo configs are not keyed.
3. SIGKILL to the wrapper process alone (not its process group) frees its build slot while Cargo keeps running outside the cap until it exits or the run timer stops it. Without `/proc` (e.g. macOS) the timer finds only processes below Cargo while Cargo runs: one that leaves Cargo's tree before the stop escapes it.
