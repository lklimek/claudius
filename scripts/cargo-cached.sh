#!/usr/bin/env bash
# Verification ledger for cargo. Usage: cargo-cached.sh <cargo args...>
#   e.g. cargo-cached.sh clippy -p my-crate --all-targets -- -D warnings
#
# Identical command + identical tree in the same checkout => REPLAY the recorded
# passing log (the agent gets its output at zero compile cost). Otherwise run the
# real cargo and save the full log; only a pass (exit 0) is appended to the
# ledger, so a failure always re-runs.
# The tree is the working tree's git tree OID (tracked + untracked, not ignored),
# so committing unchanged content keeps the key; records carry tree, dirty, head.
# Git state and isolation follow --manifest-path when given, else $PWD.
#
# Cache infrastructure failures (missing jq, no flock) fail open to plain cargo.
# Outside a git checkout, with a dirty submodule, or when the tree cannot be
# hashed, cargo still runs isolated and capped but unrecorded. Introspection
# subcommands (metadata, tree, ...) bypass the ledger so their stdout stays
# machine-readable. Auto-isolation setup fails closed because a shared target
# dir can make cargo report stale artifacts as fresh under concurrent checkouts.
#
# Ledger location is portable — NEVER hardcoded. A user who wants it elsewhere
# (e.g. a big disk) sets CLAUDIUS_CACHE_DIR; otherwise it follows the XDG cache.
# CLAUDIUS_FORCE=1 skips replay. CLAUDIUS_MAX_PARALLEL_BUILDS (default 4) caps
# cache misses across wrappers sharing the per-user /tmp build lock directory.
# Use the same absolute CLAUDIUS_BUILD_LOCK_DIR in every session to override it.
# If callers request different limits, use the lowest limit among live builds
# and the build seeking admission.
# CLAUDIUS_BUILD_SLOT_WAIT_SECONDS (default 900, 0 for an immediate attempt)
# bounds admission and slot wait. A timeout exits 75 without running Cargo.
# CLAUDIUS_MIN_FREE_GB (default 10, 0 = off): a real build exits 75 without
# running Cargo when the target dir's filesystem has less free space.
# CLAUDIUS_CARGO_TIMEOUT_SECONDS (default 3600, 0 = off) bounds Cargo's own run
# time (slot waits excluded); on expiry the run's processes (Cargo's tree and,
# with /proc, whatever inherited the run's marker, except daemons that left the
# session) get TERM, then KILL, and the wrapper exits 124 without recording.
# Cargo stays in the caller's process group, so the caller's signals reach it as
# without a timer.
set -uo pipefail

# A spawned agent's Bash tool can start with a PATH that omits ~/.cargo/bin
# (rustup's install location) even though the invoking user's interactive
# shell has it — every such agent hits "cargo: command not found" on its
# first wrapped call. Prepend it defensively; a no-op when already present
# or when cargo lives elsewhere (e.g. a system package).
if [[ -n "${HOME:-}" ]]; then
  [[ ":$PATH:" == *":$HOME/.cargo/bin:"* ]] || PATH="$HOME/.cargo/bin:$PATH"
fi

CACHE_ROOT="${CLAUDIUS_CACHE_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/claudius}"
TTL_HOURS=24

# Cargo subcommand = first non-flag token. A value-taking GLOBAL flag consumes
# the NEXT word as its value, so that word must be skipped too — else `-C . test`
# reads "." and `--config X test` reads "X" as the subcommand (false negative),
# while `-C test build` reads "test" (false positive). Joined forms
# (`--color=always`, `-Zfoo`) are single flag tokens needing no skip. List of
# value-taking globals verified against `cargo -h` in this toolchain.
cargo_subcommand() {
  local skip_next=0 arg
  for arg in "$@"; do
    if (( skip_next )); then skip_next=0; continue; fi
    case "$arg" in
      --config|-C|--color|--explain|--target-dir|-Z) skip_next=1 ;;
      -*|+*) ;;
      *) printf '%s' "$arg"; return 0 ;;
    esac
  done
}

subcommand=$(cargo_subcommand "$@")
# Nothing to build or verify: no target dir, ledger or build slot is needed.
case "$subcommand" in ""|help|version) exec cargo "$@" ;; esac

command -v jq >/dev/null 2>&1 || exec cargo "$@"
# sha256sum is GNU coreutils, not universal (e.g. stock macOS ships `shasum`
# instead) — every hash below, INCLUDING the key itself, silently collapses to
# an empty string without it, and an empty key matches every other empty-key
# record in the ledger (cross-command replay poisoning). Fail open instead.
command -v sha256sum >/dev/null 2>&1 || exec cargo "$@"

# Introspection output is machine-read and builds nothing: it bypasses the
# ledger, framing and build slot (see the pass-through below).
introspection=0
case "$subcommand" in
  metadata|locate-project|pkgid|read-manifest|tree|verify-project) introspection=1 ;;
esac

# --manifest-path picks the workspace regardless of $PWD, so git state, the key
# and the isolated target dir must follow the manifest's directory. An explicit
# --target-dir is captured here too; replay identity depends on who chose it.
anchor_dir=$PWD
manifest_path=""
manifest_args=()
cli_target_dir=""
cli_args=("$@")
for ((arg_index = 0; arg_index < ${#cli_args[@]}; arg_index++)); do
  case "${cli_args[arg_index]}" in
    --) break ;;
    --manifest-path) manifest_path="${cli_args[arg_index + 1]:-}" ;;
    --manifest-path=*) manifest_path="${cli_args[arg_index]#--manifest-path=}" ;;
    --target-dir) cli_target_dir="${cli_args[arg_index + 1]:-}" ;;
    --target-dir=*) cli_target_dir="${cli_args[arg_index]#--target-dir=}" ;;
  esac
done
if [[ -n "$manifest_path" ]]; then
  manifest_args=(--manifest-path "$manifest_path")
  manifest_dir=.
  [[ "$manifest_path" == */* ]] && manifest_dir="${manifest_path%/*}"
  anchor_dir=$(cd "${manifest_dir:-/}" 2>/dev/null && pwd -P) || anchor_dir=$PWD
fi

# Cargo's workspace root, for directories outside any git checkout.
workspace_root() {
  local manifest
  command -v timeout >/dev/null 2>&1 || return 1
  manifest=$(timeout 15 cargo locate-project --workspace --message-format plain "${manifest_args[@]}" 2>/dev/null) || return 1
  [[ "$manifest" == /*/* ]] || return 1
  (cd "${manifest%/*}" 2>/dev/null && pwd -P)
}

# Capture and canonicalize the checkout root once. It identifies both the ledger
# key and the isolated target directory. Outside git, the workspace root stands
# in for it and the run is unrecorded.
ledger=1
checkout_root=$(git -C "$anchor_dir" rev-parse --show-toplevel 2>/dev/null)
[[ -n "$checkout_root" ]] && checkout_root=$(cd "$checkout_root" 2>/dev/null && pwd -P)
if [[ -z "$checkout_root" ]]; then
  ledger=0
  checkout_root=$(workspace_root) || checkout_root=$anchor_dir
fi

prepare_ledger() {
  local probe="$LEDGER_DIR/locks/.write-test.$$"
  mkdir -p "$LEDGER_DIR/logs" "$LEDGER_DIR/locks" 2>/dev/null || return 1
  ( umask 077; : > "$probe" ) 2>/dev/null || return 1
  rm -f "$probe" 2>/dev/null || return 1
}

LEDGER_DIR="$CACHE_ROOT/ledger"
RECORDS="$LEDGER_DIR/records.jsonl"
if (( ledger )) && ! prepare_ledger; then
  primary_ledger_dir="$LEDGER_DIR"
  LEDGER_DIR="$checkout_root/.claudius-ledger"
  RECORDS="$LEDGER_DIR/records.jsonl"
  if ! prepare_ledger; then
    echo "claudius: ledger unavailable at $primary_ledger_dir AND workspace-local $LEDGER_DIR (not writable); running cargo directly, WITHOUT replay/dedup/fake-green protection" >&2
    exec cargo "$@"
  fi
  echo "claudius: ledger unavailable at $primary_ledger_dir (not writable); using workspace-local ledger $LEDGER_DIR" >&2
fi

# Capture an explicit CARGO_TARGET_DIR or --target-dir before auto-derivation.
caller_target_dir="${cli_target_dir:-${CARGO_TARGET_DIR:-}}"
auto_isolated=0

# --- Structural per-checkout target-dir isolation ---------------------------
# Two agents building the SAME commit in separate checkouts (git worktrees OR
# independent clones/copies) that share one CARGO_TARGET_DIR silently collide:
# cargo records dep-info source paths RELATIVE to the crate root, so identical
# HEADs yield the identical artifact path under target/debug/deps/. Cargo then
# mtime-checks checkout A's edits against checkout B's freshly-built binary,
# declares A "fresh", and runs B's binary while reporting it as A's own pass/fail
# (rust-lang/cargo#12516, #7740, #14053, #13259 — a documented, longstanding
# cargo limitation). Defuse it structurally: each checkout builds into its OWN
# target dir, derived deterministically from the checkout's absolute path.
# Path-keyed, NOT worktree-topology-keyed (no --git-common-dir vs --git-dir
# check): independent clones of the same repo at the same commit are each their
# own "primary" tree yet collide identically, and hashing the path covers
# worktrees, clones and submodules uniformly. Deterministic — a checkout's own
# repeat builds reuse the same dir and stay warm. An explicit caller-selected
# CARGO_TARGET_DIR or --target-dir is the manual escape hatch.
# NOTE: these default <canonical>/claudius-checkouts/<hash> dirs (or
# CLAUDIUS_TARGET_PREFIX/<hash>) accumulate PERMANENTLY — there is deliberately
# NO automatic GC. Pruning stale ones is the user's/coordinator's responsibility.
resolve_target_root() {
  local timeout_seconds="$1" canonical
  canonical=$(timeout "$timeout_seconds" cargo metadata --format-version 1 --no-deps "${manifest_args[@]}" 2>/dev/null \
    | jq -r '.target_directory // empty' 2>/dev/null) || return 1
  [[ -n "$canonical" ]] || return 1
  target_root="${canonical%/}/claudius-checkouts"
}

isolation_failed() {  # $1=reason
  # Introspection builds nothing: let cargo report its own error (e.g. a broken
  # manifest) instead of this one.
  (( introspection )) && exec cargo "${cli_args[@]}"
  echo "claudius: ERROR: cannot establish per-checkout isolation: $1; refusing to use cargo's shared/default target dir" >&2
  exit 1
}

if [[ -z "$caller_target_dir" ]]; then
  if [[ -n "${CLAUDIUS_TARGET_PREFIX:-}" ]]; then
    target_root="${CLAUDIUS_TARGET_PREFIX%/}"
  elif command -v timeout >/dev/null 2>&1; then
    # Resolve cargo's true default before setting our override. Cargo metadata
    # can block on its internal locks, so retry once with a longer timeout.
    if ! resolve_target_root 3 && ! resolve_target_root 15; then
      isolation_failed "cargo metadata failed after 2 attempts (timeouts: 3s, 15s)"
    fi
  else
    isolation_failed "timeout unavailable"
  fi

  tl_hash=$(printf '%s' "$checkout_root" | sha256sum | cut -c1-16)
  derived="${target_root%/}/$tl_hash"
  mkdir -p "$derived" 2>/dev/null || isolation_failed "could not create $derived"
  export CARGO_TARGET_DIR="$derived"
  auto_isolated=1
fi
effective_target_dir="${cli_target_dir:-${CARGO_TARGET_DIR:-}}"

# The isolated target dir is exported, so metadata reports it.
(( introspection )) && exec cargo "$@"

normalize_cargo_command() {
  local out="cargo"
  while (( $# )); do
    out+=" $1"
    shift
  done
  printf '%s' "$out" | tr -s '[:space:]' ' '
}
cmd_norm=$(normalize_cargo_command "$@")

# --- Cache key: everything that determines the result ----------------------
# Git tree OID of the working tree as the build sees it: the index plus modified,
# deleted and untracked non-ignored files, hashed into a scratch copy of the index
# (the copy keeps stat data and mtime, so only changed files are rehashed and
# racy entries stay racy). Listing and hashing both use the copy, so a concurrent
# `git add` cannot mix two index states. --info-only and --missing-ok store no
# blobs; write-tree adds only small tree objects.
# The workspace-local ledger is generated output and must not invalidate its own
# replay key when the invoking repository does not ignore it.
worktree_tree() {
  local index="$LEDGER_DIR/locks/index.$$" real tree rc
  [[ "$index" == /* ]] || index="$PWD/$index"
  real=$(git -C "$checkout_root" rev-parse --git-path index 2>/dev/null) || return 1
  [[ "$real" == /* ]] || real="$checkout_root/$real"
  if [[ -f "$real" ]]; then
    { cat -- "$real" > "$index" && touch -r "$real" -- "$index"; } 2>/dev/null || { rm -f -- "$index"; return 1; }
  fi
  tree=$(GIT_INDEX_FILE="$index" git -C "$checkout_root" ls-files -z -m -o --exclude-standard --exclude='/.claudius-ledger/' 2>/dev/null \
    | GIT_INDEX_FILE="$index" git -C "$checkout_root" update-index -z --add --remove --info-only --stdin 2>/dev/null \
    && GIT_INDEX_FILE="$index" git -C "$checkout_root" write-tree --missing-ok 2>/dev/null)
  rc=$?
  rm -f -- "$index" "$index.lock"
  (( rc == 0 )) && [[ -n "$tree" ]] || return 1
  printf '%s' "$tree"
}

# Cargo reads .cargo/config{,.toml} from the cwd and each parent (not from the
# --manifest-path dir) plus $CARGO_HOME; files outside the tree are hashed here.
# Cargo walks the physical cwd, so symlinks are resolved first.
cargo_config_hash() {
  local dir f
  dir=$(pwd -P 2>/dev/null) || dir=$PWD
  {
    while :; do
      for f in "$dir/.cargo/config.toml" "$dir/.cargo/config"; do
        [[ -f "$f" ]] && printf '%s\n' "$f" && cat -- "$f"
      done
      [[ "$dir" == / ]] && break
      dir=${dir%/*}; dir=${dir:-/}
    done
    for f in "${CARGO_HOME:-$HOME/.cargo}/config.toml" "${CARGO_HOME:-$HOME/.cargo}/config"; do
      [[ -f "$f" ]] && printf '%s\n' "$f" && cat -- "$f"
    done
  } 2>/dev/null | sha256sum | cut -d' ' -f1
}

compute_key() {
  local head_tree
  tree_oid=$(worktree_tree) || return 1
  head_oid=$(git -C "$checkout_root" rev-parse -q --verify 'HEAD^{commit}' 2>/dev/null) || head_oid=""
  head_tree=$(git -C "$checkout_root" rev-parse -q --verify 'HEAD^{tree}' 2>/dev/null) || head_tree=""
  dirty=true
  [[ -n "$head_tree" && "$head_tree" == "$tree_oid" ]] && dirty=false
  # Build and test-runner settings count (CARGO_*, RUST*, NEXTEST_*); names that
  # look like secrets do not, so a rotated registry token keeps the key.
  # The selected target dir's role in the key depends on who set it:
  #  - Auto-derived (caller left it unset): pure path noise. The checkout root is
  #    keyed independently, so EXCLUDE the wrapper-derived target dir.
  #  - Caller-selected explicitly: a verdict input. The environment spelling is
  #    included here; the CLI spelling remains in cmd_norm below. Two different
  #    explicit dirs must NOT cross-replay.
  local skip_env='^[^=]*(TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|PRIVATE_KEY|API_KEY)[^=]*='
  [[ -n "$caller_target_dir" ]] || skip_env="$skip_env|^CARGO_TARGET_DIR="
  env_hash=$(env | grep -E '^(RUSTFLAGS|RUSTDOCFLAGS|RUSTC_|RUST_|CARGO_|NEXTEST_)' | grep -vE "$skip_env" \
    | sort | sha256sum | cut -d' ' -f1)
  toolchain=$(rustc -V 2>/dev/null || echo unknown)
  # Checkout-relative invocation dir: `cargo test` without `-p` scopes to the
  # cwd's workspace member (or the manifest's dir), so the same command string
  # means something different from a member dir vs the workspace root.
  rel_dir=$(git -C "$anchor_dir" rev-parse --show-prefix 2>/dev/null)
  checkout_id=$(printf '%s' "$checkout_root" | sha256sum | cut -d' ' -f1)
  [[ -n "$checkout_id" ]] || return 1
  config_hash=$(cargo_config_hash)
  key=$(printf '%s' "$tree_oid:$toolchain:$env_hash:$config_hash:$checkout_id:$rel_dir:$cmd_norm" \
        | sha256sum | cut -c1-32)
  # Belt-and-braces: an empty key (e.g. a hashing tool failed silently above)
  # must never be looked up or recorded — it would alias every other empty key.
  [[ -n "$key" ]]
}

# The tree records a submodule's commit, not its working tree. Run unrecorded
# while a submodule has local edits rather than key on partial state.
dirty_submodule() {
  local entry paths=()
  while IFS= read -r -d '' entry; do paths+=("${entry#*$'\t'}"); done \
    < <(git -C "$checkout_root" ls-files -s -z 2>/dev/null | grep -z '^160000 ')
  (( ${#paths[@]} )) || return 1
  git -C "$checkout_root" --literal-pathspecs status --porcelain=v2 --ignore-submodules=none -- "${paths[@]}" 2>/dev/null \
    | grep -qE '^[12] .. S(.M.|..U) '
}

if (( ! ledger )); then
  printf 'claudius: not a git checkout (%s): target dir %s, no ledger replay or record; to verify a commit, use git worktree add --detach\n' \
    "$checkout_root" "${effective_target_dir:-cargo default}" >&2
elif dirty_submodule; then
  ledger=0
  printf 'claudius: a submodule of %s has uncommitted changes the ledger key cannot see; running isolated without ledger replay or record\n' "$checkout_root" >&2
elif ! compute_key; then
  ledger=0
  printf 'claudius: cannot hash the working tree of %s; running isolated without ledger replay or record\n' "$checkout_root" >&2
fi

# Recorded tree provenance, for banners: a dirty tree exists in no commit yet.
tree_label() {  # $1=tree $2=dirty $3=head
  if [[ "$2" == false ]]; then
    printf 'tree %s (clean at %s)' "$1" "$3"
  else
    printf 'tree %s (dirty over %s)' "$1" "${3:-no commit}"
  fi
}

# --- Shared helpers --------------------------------------------------------
# Safely-quoted reconstruction of THIS invocation, for copy-paste re-run hints
# in banners: `printf %q` per arg preserves boundaries so an arg with spaces or
# shell metacharacters (e.g. --exact 'my test; echo x') can't corrupt the hint.
rerun_cmd() {
  local out a q
  printf -v out '%q' "$0"
  for a in "$@"; do printf -v q ' %q' "$a"; out+="$q"; done
  printf '%s' "$out"
}
SELF_CMD=$(rerun_cmd "$@")

# Renders a banner's target-dir isolation-status line(s). $1=auto_isolated
# (1/true if the WRAPPER derived & exported the dir), $2=effective target dir.
# Describes the state of the run being reported — for a REPLAY that is the
# ORIGINAL run's RECORDED state (read from the matched ledger record), never the
# replaying process's own live environment.
isolation_status_line() {
  local iso="$1" tgt="$2"
  if [[ "$iso" == 1 || "$iso" == true ]]; then
    printf '!!! This ran in its own auto-isolated target dir (%s) — a same-HEAD\n!!! cross-checkout collision should not occur here.' "$tgt"
  else
    printf '!!! This ran WITHOUT claudius auto-isolation (target dir: %s). If that dir\n!!! is shared with another same-HEAD checkout, the collision hazard is LIVE.' "${tgt:-cargo default}"
  fi
}

# Plausibility threshold in seconds (0 disables). Base-10 forced so a leading
# zero (CLAUDIUS_MIN_PLAUSIBLE_DUR=08/09 -> arithmetic error that silently
# no-ops the guard; =010 -> misread as octal 8) is parsed as the decimal the
# user meant. The regex rejects non-digits; `10#` reinterprets the digits base-10.
fake_green_min() {
  local min="${CLAUDIUS_MIN_PLAUSIBLE_DUR:-2}"
  [[ "$min" =~ ^[0-9]+$ ]] || min=2
  printf '%s' "$(( 10#$min ))"
}

# What a genuine run shows that a reused pre-existing artifact would not.
fake_green_evidence() {
  if [[ "$subcommand" == clippy ]]; then
    printf "a 'Checking <crate>' line for each crate YOU changed"
  else
    printf 'YOUR new/renamed test names'
  fi
}

# Replay the newest live record for $key, if fresh and unforced. Returns 1 on miss.
replay_if_hit() {
  [[ "${CLAUDIUS_FORCE:-0}" == 1 || ! -f "$RECORDS" ]] && return 1
  local hit ts rc logf rec_epoch now fg dur_rec rec_tgt rec_autoiso
  hit=$(grep -F "\"key\":\"$key\"" "$RECORDS" 2>/dev/null | tail -1) || return 1
  [[ -n "$hit" ]] || return 1
  ts=$(jq -r '.ts // empty' <<<"$hit" 2>/dev/null)
  rc=$(jq -r '.exit // empty' <<<"$hit" 2>/dev/null)
  logf=$(jq -r '.log // empty' <<<"$hit" 2>/dev/null)
  [[ -n "$ts" && "$rc" == 0 && -n "$logf" && -f "$logf" ]] || return 1
  # TTL guards against environment drift (system libs, network deps) the key
  # can't see. `date -d` is a GNU extension BSD/macOS date lacks; the log file's
  # own mtime is portable (GNU `stat -c`, BSD `stat -f`) and free either way.
  rec_epoch=$(stat -c %Y "$logf" 2>/dev/null) || rec_epoch=$(stat -f %m "$logf" 2>/dev/null)
  [[ -n "$rec_epoch" ]] || return 1
  now=$(date +%s)
  (( now - rec_epoch < TTL_HOURS * 3600 )) || return 1
  echo "=== CACHED verification: identical command on identical tree, recorded $ts, exit $rc ==="
  echo "=== $(tree_label "$(jq -r '.tree // empty' <<<"$hit" 2>/dev/null)" \
    "$(jq -r '.dirty | tostring' <<<"$hit" 2>/dev/null)" "$(jq -r '.head // empty' <<<"$hit" 2>/dev/null)") ==="
  echo "=== Full log: $logf | force a real re-run: CLAUDIUS_FORCE=1 $SELF_CMD ==="
  tail -100 "$logf"
  # Re-surface a fake-green suspicion recorded on the ORIGINAL run — otherwise the
  # cache launders it into a clean CACHED line for every later agent/TTL window.
  # rc is never touched (warn-only); a missing field on older records reads false.
  fg=$(jq -r '.fake_green_suspected // false' <<<"$hit" 2>/dev/null)
  dur_rec=$(jq -r '.duration_s // empty' <<<"$hit" 2>/dev/null)
  # The isolation status must reflect the ORIGINAL run (this record), not the
  # replaying process. Old records predating these fields read as not-isolated /
  # unknown dir (jq defaults).
  rec_tgt=$(jq -r '.target_dir // empty' <<<"$hit" 2>/dev/null)
  rec_autoiso=$(jq -r '.auto_isolated // false' <<<"$hit" 2>/dev/null)
  if [[ "$fg" == true ]]; then
    cat <<BANNER
!!! --------------------------------------------------------------------------
!!! WARNING: CACHED FAKE-GREEN SUSPECT — this cached result was flagged as
!!! suspiciously fast (${dur_rec}s) when it originally ran, so cargo may have
!!! compiled little (or nothing) and executed a PRE-EXISTING binary. The cache is replaying
!!! that same run: a clean CACHED line is NOT evidence on its own.
!!! Confirm the log above ($logf) shows $(fake_green_evidence).
$(isolation_status_line "$rec_autoiso" "$rec_tgt")
!!! If it does not, force a genuine re-run:
!!!   CLAUDIUS_FORCE=1 $SELF_CMD
!!! --------------------------------------------------------------------------
BANNER
  fi
  exit "$rc"
}

(( ledger )) && replay_if_hit "$@"

# Serialize concurrent identical runs: a second agent blocks on the first, then
# replays its fresh record (a pass) instead of duplicating the build. flock is
# Linux/util-linux; if absent, skip locking (correctness holds, dedup weakens).
# A bare `exec 9>f 2>/dev/null` makes the stderr mute PERMANENT for the rest of
# the run; the brace group scopes it to the open alone while fd 9 stays open. A
# failed open short-circuits the `&&`, skipping locking (fail-open).
if (( ledger )) && command -v flock >/dev/null 2>&1 && { exec 9>"$LEDGER_DIR/locks/$key.lock"; } 2>/dev/null; then
  if ! flock -n 9 2>/dev/null; then
    echo "=== identical command already running under another agent; waiting for its result ==="
    # -w assumes the CALLER's Bash-tool timeout, not this script's. The Bash
    # tool defaults to 120s (callers may raise it up to 600s); 100s stays under
    # the common default so a timed-out wait still degrades to running instead
    # of the wait itself getting killed mid-flock.
    if flock -w 100 9 2>/dev/null; then replay_if_hit "$@"; fi
  fi
fi

# Opportunistic prune (best-effort, not every run — rewriting records.jsonl is
# O(n); ~1-in-20 misses is enough to keep it bounded without taxing every
# invocation). TTL only ever gated replay; nothing deleted logs/records before.
(( ledger )) && { find "$LEDGER_DIR/logs" -type f -mmin "+$(( TTL_HOURS * 60 ))" -delete 2>/dev/null || true; }
if (( ledger )) && [[ -f "$RECORDS" ]] && (( RANDOM % 20 == 0 )); then
  tmp_records="$RECORDS.tmp.$$"
  : > "$tmp_records" 2>/dev/null
  while IFS= read -r line; do
    rec_log=$(jq -r '.log // empty' <<<"$line" 2>/dev/null)
    [[ -n "$rec_log" && -f "$rec_log" ]] && printf '%s\n' "$line" >> "$tmp_records"
  done < "$RECORDS"
  mv "$tmp_records" "$RECORDS" 2>/dev/null || rm -f "$tmp_records" 2>/dev/null
fi

# --- Cross-checkout build cap ----------------------------------------------
max_parallel_builds() {
  local max="${CLAUDIUS_MAX_PARALLEL_BUILDS:-4}"
  [[ "$max" =~ ^[0-9]+$ ]] || max=4
  max=$(( 10#$max ))
  (( max > 0 )) || max=4
  printf '%s' "$max"
}

build_lock_error() {
  printf 'claudius: ERROR: cannot coordinate Cargo builds at %s\n' "$1" >&2
  printf 'claudius: use the same absolute, user-owned mode-700 CLAUDIUS_BUILD_LOCK_DIR in every session\n' >&2
  exit 1
}

build_wait_clock() {
  local uptime
  # Linux exposes monotonic time at centisecond precision without a subprocess.
  if { read -r uptime _ < /proc/uptime; } 2>/dev/null && [[ "$uptime" =~ ^[0-9]+\.[0-9]{2}$ ]]; then
    printf -v "$1" '%d' "$(( 10#${uptime/./} ))"
  else
    printf -v "$1" '%d' "$(( SECONDS * 100 ))"
  fi
}

build_wait_timeout() {
  local location="$1" seconds="$2" holder
  shift 2
  printf 'claudius: timed out waiting for %s after %ss (CLAUDIUS_BUILD_SLOT_WAIT_SECONDS)\n' \
    "$location" "$seconds" >&2
  for holder; do
    [[ -z "$holder" ]] || printf 'claudius: holder: %s\n' "$holder" >&2
  done
  exit 75
}

build_slot_fd=""
acquire_build_slot() {
  local lock_dir="${CLAUDIUS_BUILD_LOCK_DIR:-/tmp/claudius-build-locks-$EUID}"
  local admission="$lock_dir/admission.lock" wait_seconds="${CLAUDIUS_BUILD_SLOT_WAIT_SECONDS:-900}"
  local max deadline now remaining poll_delay admission_fd context holder holder_limit lock_rc slot free_slot fd mode
  local active allowed slot_count notified=0
  local holders=()

  [[ "$lock_dir" == /* ]] || build_lock_error "$lock_dir (use an absolute path)"
  (umask 077; mkdir -p -- "$lock_dir") 2>/dev/null || build_lock_error "$lock_dir"
  [[ -d "$lock_dir" && ! -L "$lock_dir" && -O "$lock_dir" ]] || build_lock_error "$lock_dir"
  mode=$(stat -c %a -- "$lock_dir" 2>/dev/null || stat -f %Lp "$lock_dir" 2>/dev/null)
  [[ "$mode" == 700 ]] || build_lock_error "$lock_dir"
  [[ ! -L "$admission" && ( ! -e "$admission" || -f "$admission" ) ]] || build_lock_error "$admission"
  { exec {admission_fd}>>"$admission"; } 2>/dev/null || build_lock_error "$admission"

  [[ "$wait_seconds" =~ ^[0-9]{1,9}$ ]] || wait_seconds=900
  wait_seconds=$(( 10#$wait_seconds ))
  printf -v context 'pid=%s checkout=%q cargo=%q' "$$" "$checkout_root" "$cmd_norm"

  # Only the first admitted waiter scans the slots. Later arrivals cannot take
  # a newly freed slot while that waiter holds admission. flock itself is not FIFO.
  build_wait_clock now
  deadline=$(( now + wait_seconds * 100 ))
  # The helper can outlive a wrapper-only TERM, so keep it off the caller's pipes.
  if flock -w "$wait_seconds" -E 75 "$admission_fd" 9>&- >/dev/null 2>&1; then
    printf '%s\n' "$context" > "$admission" || build_lock_error "$admission"
  else
    lock_rc=$?
    (( lock_rc == 75 )) || build_lock_error "$admission"
    IFS= read -r holder < "$admission" || holder=""
    build_wait_timeout "build admission" "$wait_seconds" "$holder"
  fi

  max=$(max_parallel_builds)
  while :; do
    build_wait_clock now
    if (( wait_seconds && now >= deadline )); then
      build_wait_timeout "a build slot" "$wait_seconds" "${holders[@]}"
    fi
    active=0; allowed=$max; slot_count=0; free_slot=""; holders=()
    for slot in "$lock_dir"/build-slot-*.lock; do
      [[ -e "$slot" || -L "$slot" ]] || continue
      [[ -f "$slot" && ! -L "$slot" ]] || build_lock_error "$slot"
      (( ++slot_count ))
      { exec {fd}>>"$slot"; } 2>/dev/null || build_lock_error "$slot"
      if flock -n -E 75 "$fd" 9>&-; then
        if [[ -z "$free_slot" ]]; then
          free_slot=$slot
          build_slot_fd=$fd
          continue
        fi
      else
        lock_rc=$?
        (( lock_rc == 75 )) || build_lock_error "$slot"
        # A holder's limit only matters while its slot is locked.
        if ! read -r holder_limit holder < "$slot" || [[ ! "$holder_limit" =~ ^[1-9][0-9]{0,18}$ ]]; then
          holder_limit=1
          holder="$slot (details unavailable)"
        fi
        (( ++active ))
        (( holder_limit < allowed )) && allowed=$holder_limit
        holders+=("$holder")
      fi
      exec {fd}>&-
    done
    if (( active < allowed )); then
      if [[ -z "$free_slot" ]]; then
        free_slot="$lock_dir/build-slot-$slot_count.lock"
        while [[ -e "$free_slot" ]]; do
          (( ++slot_count ))
          free_slot="$lock_dir/build-slot-$slot_count.lock"
        done
        { exec {build_slot_fd}>>"$free_slot"; } 2>/dev/null || build_lock_error "$free_slot"
        flock -n "$build_slot_fd" 9>&- || build_lock_error "$free_slot"
      fi
      build_wait_clock now
      if (( wait_seconds && now >= deadline )); then
        build_wait_timeout "a build slot" "$wait_seconds" "${holders[@]}"
      fi
      printf '%s %s\n' "$max" "$context" > "$free_slot" || build_lock_error "$free_slot"
      exec {admission_fd}>&-
      return
    fi
    if [[ -n "$free_slot" ]]; then
      exec {build_slot_fd}>&-
      build_slot_fd=""
    fi
    build_wait_clock now
    remaining=$(( deadline - now ))
    if (( remaining <= 0 )); then
      build_wait_timeout "a build slot" "$wait_seconds" "${holders[@]}"
    fi
    if (( ! notified )); then
      printf '=== build slots busy (%s active, limit %s); waiting up to %ss ===\n' "$active" "$allowed" "$wait_seconds" >&2
      printf 'claudius: holder: %s\n' "${holders[@]}" >&2
      notified=1
    fi
    (( remaining <= 20 )) || remaining=20
    printf -v poll_delay '0.%02d' "$remaining"
    sleep "$poll_delay" {admission_fd}>&- 9>&-
  done
}
# --- Low-disk preflight ------------------------------------------------------
# A full disk breaks every session's builds at once (isolated target dirs grow
# without bound), so refuse one build instead. Nothing is cleaned up here.
check_free_space() {
  local min="${CLAUDIUS_MIN_FREE_GB:-10}" dir="${effective_target_dir:-$checkout_root}" avail="" hint
  [[ "$min" =~ ^[0-9]+$ ]] || min=10
  min=$(( 10#$min ))
  (( min > 0 )) || return 0
  [[ "$dir" == /* ]] || dir="$PWD/$dir"
  # The target dir may not exist yet: measure its nearest existing ancestor.
  while [[ ! -d "$dir" ]]; do dir="${dir%/*}"; dir="${dir:-/}"; done
  # POSIX df -P: second line, fourth field = available 1024-byte blocks.
  { read -r _; read -r _ _ _ avail _; } < <(df -Pk -- "$dir" 2>/dev/null)
  [[ "$avail" =~ ^[0-9]+$ ]] || return 0
  (( avail < min * 1048576 )) || return 0
  if (( auto_isolated )); then
    printf -v hint 'prune isolated target dirs under %s (never removed automatically)' "$target_root"
  else
    printf -v hint 'free space in the target dir %s' "$effective_target_dir"
  fi
  printf 'claudius: only %s GiB free for %s (below CLAUDIUS_MIN_FREE_GB=%s); not running Cargo.\n' \
    "$(( avail / 1048576 ))" "$dir" "$min" >&2
  printf 'claudius: %s, or lower CLAUDIUS_MIN_FREE_GB (0 = off).\n' "$hint" >&2
  exit 75
}
check_free_space

# Lock order: per-key, admission, then slot. Replays never enter admission,
# and the fake-green stopwatch only measures Cargo.
if command -v flock >/dev/null 2>&1; then acquire_build_slot; fi

# --- Whole-run timeout --------------------------------------------------------
# A hung test holds a build slot forever, so bound Cargo itself. A watchdog in
# Cargo's own process group (the caller's) does it, so every signal the caller
# sends that group reaches Cargo exactly as without a timer.
cargo_timeout_seconds() {
  local t="${CLAUDIUS_CARGO_TIMEOUT_SECONDS:-3600}"
  [[ "$t" =~ ^[0-9]{1,9}$ ]] || t=3600
  printf '%s' "$(( 10#$t ))"
}
cargo_timeout=$(cargo_timeout_seconds)
# The watchdog needs ps for Cargo's tree and, without /proc, process identity.
command -v ps >/dev/null 2>&1 || cargo_timeout=0
wrapper_pid=$$
proc_root=${CLAUDIUS_PROC_ROOT:-/proc}  # test hook: a missing dir takes the no-/proc path
cargo_kill_grace=10
timer_dir=""
if (( cargo_timeout > 0 )); then
  timer_dir=$(mktemp -d "${TMPDIR:-/tmp}/claudius-timer.XXXXXX" 2>/dev/null) || cargo_timeout=0
fi

# Prints $1 and its descendants, skipping the subtree of $2 (the watchdog).
process_tree() {
  local -A kids=()
  local pid ppid child queue=("$1")
  while read -r pid ppid; do kids[$ppid]+=" $pid"; done < <(ps -A -o pid= -o ppid= 2>/dev/null)
  while (( ${#queue[@]} )); do
    pid=${queue[0]}; queue=("${queue[@]:1}")
    [[ "$pid" == "$2" ]] && continue
    printf '%s\n' "$pid"
    for child in ${kids[$pid]:-}; do queue+=("$child"); done
  done
}

# Sets pi_state, pi_ppid, pi_sid (empty without /proc) and pi_start for PID $1,
# or fails. pi_start tells a reused PID apart. Reads /proc with builtins.
proc_info() {
  local line f=()
  if [[ -r $proc_root/self/stat ]]; then
    { read -r line < "$proc_root/$1/stat"; } 2>/dev/null || return 1
    # Field 2 (comm) may hold spaces and parentheses: split after its last ')'.
    read -ra f <<<"${line##*) }"
    (( ${#f[@]} >= 20 )) || return 1
    pi_state=${f[0]} pi_ppid=${f[1]} pi_sid=${f[3]} pi_start=${f[19]}
  else
    read -r pi_ppid pi_state pi_start < <(ps -o ppid= -o stat= -o lstart= -p "$1" 2>/dev/null) || return 1
    [[ -n "$pi_start" ]] || return 1
    pi_sid=""
  fi
}

# 0: $1's parent is $2; 1: provably another; 2: unknown. Only 1 is evidence, so
# a failed read never ends the timer. A reused PID cannot fake parentage: a
# process's children are reparented the moment it exits.
parent_is() {
  proc_info "$1" || return 2
  [[ "$pi_ppid" == "$2" ]] || return 1
}

# Prints "PID START" for each process of the run except the watchdog ($1):
# carriers of the run marker (with /proc; survives reparenting, never on a
# reused PID) and Cargo's tree while Cargo provably runs. Skips zombies and, with
# /proc, other sessions: daemons such as a shared sccache server call setsid.
# Process groups are not compared, as nextest gives each test its own.
run_members() {
  local pid
  {
    if [[ -r $proc_root/self/environ ]]; then
      grep -lzxF -- "CLAUDIUS_CARGO_RUN=$timer_dir" "$proc_root"/[0-9]*/environ 2>/dev/null | cut -d/ -f3
    fi
    if parent_is "$1" "$cargo_pid"; then process_tree "$cargo_pid" "$1"; fi
  } | sort -u | while read -r pid; do
    proc_info "$pid" || continue
    [[ "$pi_state" == Z* ]] && continue
    [[ -n "$run_sid" && "$pi_sid" != "$run_sid" ]] && continue
    printf '%s %s\n' "$pid" "$pi_start"
  done
}

# Fills targets with the PIDs in seen (PID -> start time) still alive with that
# start time; fails when none is.
live_seen() {
  local pid
  targets=()
  for pid in "${!seen[@]}"; do
    proc_info "$pid" && [[ "$pi_state" != Z* && "$pi_start" == "${seen[$pid]}" ]] && targets+=("$pid")
  done
  (( ${#targets[@]} ))
}

# Exits with Cargo; an orphaned Cargo (wrapper SIGKILLed) is still timed. Past
# the limit: TERM each member once as it appears, then KILL every member seen
# that kept its start time plus new ones until none is left (a fork lands in
# the next scan), and report through $timer_dir/state, or remove it if the
# wrapper is gone.
cargo_watchdog() {
  local self=$BASHPID ticks=0 pid start orphan=0 run_sid="" targets=()
  local -A seen=()
  while (( ticks++ < cargo_timeout )); do
    sleep 1
    parent_is "$self" "$cargo_pid"
    # Without a state file the wrapper needs nothing in $timer_dir.
    if (( $? == 1 )); then rm -rf -- "$timer_dir"; return 0; fi
  done
  if proc_info "$self"; then run_sid=$pi_sid; fi
  parent_is "$cargo_pid" "$wrapper_pid"
  (( $? == 1 )) && orphan=1
  printf 'stopping\n' > "$timer_dir/state"
  for (( ticks = 0; ticks < cargo_kill_grace * 5; ticks++ )); do
    while read -r pid start; do
      [[ -n "${seen[$pid]:-}" ]] && continue
      seen[$pid]=$start
      kill -TERM "$pid" 2>/dev/null
    done < <(run_members "$self")
    live_seen || break
    sleep 0.2
  done
  for (( ticks = 0; ticks < 50; ticks++ )); do
    while read -r pid start; do
      [[ -n "${seen[$pid]:-}" ]] || seen[$pid]=$start
    done < <(run_members "$self")
    live_seen || break
    kill -KILL "${targets[@]}" 2>/dev/null
    sleep 0.1
  done
  if (( orphan )); then rm -rf -- "$timer_dir"; else printf 'stopped\n' > "$timer_dir/state"; fi
}

# Sets rc=124 if the watchdog stopped Cargo, holding the slot until the whole
# tree is gone.
finish_timed_run() {
  local state="" i
  [[ -n "$timer_dir" ]] || return 0
  if [[ -e "$timer_dir/state" ]]; then
    for (( i = 0; i < (cargo_kill_grace + 10) * 10; i++ )); do
      { read -r state < "$timer_dir/state"; } 2>/dev/null
      [[ "$state" == stopped ]] && break
      sleep 0.1
    done
    printf 'claudius: Cargo ran past CLAUDIUS_CARGO_TIMEOUT_SECONDS=%s and was stopped (TERM, then KILL after %ss); raise it, or set 0 to disable.\n' \
      "$cargo_timeout" "$cargo_kill_grace" >&2
    rc=124
  fi
  rm -rf -- "$timer_dir"
}

# Caller signals arrive after Cargo exits (bash defers traps for a foreground
# child), so the slot is held until then. Only a SIGKILL that also takes the
# watchdog can leave $timer_dir.
on_signal() {  # $1=exit status
  [[ -z "$timer_dir" ]] || rm -rf -- "$timer_dir"
  exit "$1"
}

run_cargo() (
  exec 9>&-
  if [[ -n "$build_slot_fd" ]]; then exec {build_slot_fd}>&-; fi
  if [[ -n "$log_fd" ]]; then exec >&"$log_fd" 2>&1 {log_fd}>&-; fi
  # This subshell becomes Cargo; the watchdog keeps no caller stdio open and,
  # started before the marker is set, does not carry it.
  cargo_pid=$BASHPID
  if (( cargo_timeout > 0 )); then
    cargo_watchdog </dev/null >/dev/null 2>&1 &
    export CLAUDIUS_CARGO_RUN="$timer_dir"
  fi
  exec cargo "$@"
)

# --- Miss: run for real, capture full log, record the outcome --------------
# Unrecorded runs (no ledger) keep log_fd empty: output goes straight to the
# caller and the run ends right after Cargo.
log_fd=""
if (( ledger )); then
  # PID suffix avoids two concurrent identical runs in the same second colliding
  # on one log file (interleaved/corrupted output) when flock is unavailable.
  logf="$LEDGER_DIR/logs/$(date +%Y%m%dT%H%M%S)-$key-$$.log"
  live_log="$logf.live"
  # Descendants can keep stdout open after Cargo exits. Appending to a regular
  # file preserves live logs and lets the wrapper finish without waiting for EOF.
  if ! { exec {log_fd}>>"$live_log"; } 2>/dev/null; then
    printf 'claudius: ledger log unavailable at %s; running Cargo without recording a verdict\n' "$live_log" >&2
  fi
fi
start=$(date +%s)
# Bash defers these traps while Cargo runs in the foreground. A group signal
# reaches Cargo too, while a wrapper-only one keeps the slot until Cargo exits.
trap 'on_signal 129' HUP
trap 'on_signal 130' INT
trap 'on_signal 131' QUIT
trap 'on_signal 143' TERM
run_cargo "$@"
rc=$?
finish_timed_run
log_bytes=""
if [[ -n "$log_fd" ]]; then
  log_bytes=$(stat -c %s -- "$live_log" 2>/dev/null || stat -f %z "$live_log" 2>/dev/null)
fi
trap - HUP INT QUIT TERM
if [[ -n "$build_slot_fd" ]]; then exec {build_slot_fd}>&-; fi
[[ -n "$log_fd" ]] || exit "$rc"
exec {log_fd}>&-
dur=$(( $(date +%s) - start ))
# Publish only the measured prefix. A surviving writer keeps its own inode.
snapshot="$logf.tmp"
if ! [[ "$log_bytes" =~ ^[0-9]+$ ]] || ! head -c "$log_bytes" -- "$live_log" > "$snapshot" 9>&- \
   || [[ -d "$logf" ]] || ! mv -f -- "$snapshot" "$logf"; then
  rm -f -- "$snapshot"
  printf 'claudius: cannot publish Cargo log from %s; no verdict recorded\n' "$live_log" >&2
  exit "$rc"
fi
rm -f -- "$live_log"
tail -100 "$logf"

# Keep target-dir provenance in the full ledger log, not only its JSON record.
if [[ "$auto_isolated" == 1 ]]; then
  printf 'claudius: used isolated target dir: %s\n' "$effective_target_dir" | tee -a "$logf"
else
  printf 'claudius: WARNING: wrapper auto-isolation not used; caller-selected target dir: %s\n' \
    "${effective_target_dir:-cargo default}" | tee -a "$logf"
fi

# Fake-green suspicion, decided ONCE here (see the guard's rationale below) and
# persisted, so a later cache replay can re-surface it instead of laundering it.
# A test/clippy/nextest MISS that finished implausibly fast compiled nothing and
# ran a PRE-EXISTING binary — possibly a concurrent agent's build sharing the
# target dir. rc is never touched (warn-only); any parse failure degrades to false.
fg_min=$(fake_green_min)
fake_green_suspected=false
if (( fg_min > 0 )) && [[ "${dur:-}" =~ ^[0-9]+$ ]] && (( dur < fg_min )); then
  case "$subcommand" in
    test|nextest) fake_green_suspected=true ;;
    # In its own target dir, a clippy that finds every crate fresh is a real no-op.
    clippy) [[ "$auto_isolated" == 1 ]] || fake_green_suspected=true ;;
  esac
fi

# duration_s is recorded on purpose: a corrupted cargo fingerprint can make a
# suite falsely report "Finished" in ~0.3s (a false green). Recorded duration
# turns that invisible trap into an auditable anomaly.
# `date -Is` is a GNU extension; BSD/macOS date lacks it and would write an
# empty $ts, permanently un-replayable (replay treats a missing ts as a miss).
# `-u +%Y-%m-%dT%H:%M:%SZ` is identical output on GNU and BSD date, and GNU
# `date -d` (the read side, above) parses it back without trouble.
# target_dir + auto_isolated are recorded so a later replay banner reflects THIS
# run's actual isolation state, not the (possibly different-checkout) replayer's.
if [[ "$auto_isolated" == 1 ]]; then auto_isolated_json=true; else auto_isolated_json=false; fi
ledger_session="${CLAUDE_CODE_SESSION_ID:-${CLAUDE_SESSION_ID:-unknown}}"
# Only passes are cached: a failure may come from state outside the key (disk,
# target dir, flaky tests), so an identical re-run must execute again.
if (( rc == 0 )); then
  record=$(jq -cn --arg ts "$(date -u +%Y-%m-%dT%H:%M:%SZ)" --arg key "$key" --arg cmd "$cmd_norm" \
    --arg head "$head_oid" --arg tree "$tree_oid" --argjson dirty "$dirty" --arg log "$logf" \
    --argjson exit "$rc" --argjson dur "$dur" --arg sid "$ledger_session" \
    --argjson fg "$fake_green_suspected" \
    --arg tgt "$effective_target_dir" --argjson autoiso "$auto_isolated_json" \
    '{ts:$ts,key:$key,cmd:$cmd,tree:$tree,dirty:$dirty,head:$head,exit:$exit,duration_s:$dur,fake_green_suspected:$fg,target_dir:$tgt,auto_isolated:$autoiso,log:$log,session:$sid}')
  if command -v flock >/dev/null 2>&1; then
    printf '%s\n' "$record" | flock "$RECORDS" tee -a "$RECORDS" >/dev/null
  else
    printf '%s\n' "$record" >> "$RECORDS"
  fi
  echo "=== exit $rc | full log: $logf | recorded in verification ledger (key $key, $(tree_label "$tree_oid" "$dirty" "$head_oid")) ==="
else
  echo "=== exit $rc | full log: $logf | not recorded: failed runs are never cached ==="
fi

# --- Fake-green guard: implausibly fast verification ------------------------
# The suspicion was decided above; this only renders the banner. Per-checkout
# target-dir isolation (top of script) normally prevents the same-HEAD collision,
# but this stays as a residual backstop when the caller deliberately selects a
# possibly shared target directory. There an implausibly fast run may have
# executed a CONCURRENT agent's build, green without ever containing this agent's
# tests. The isolation-status
# line reflects THIS run's actual state (live auto_isolated), so it stays honest
# even when the collision hazard is genuinely live. A legitimate no-op re-run
# looks identical from here, so this only WARNS; rc is never touched (fail-open).
fake_green_banner() {
  cat <<BANNER
!!! --------------------------------------------------------------------------
!!! WARNING: POSSIBLE FAKE GREEN — this run finished in ${dur}s (below ${fg_min}s),
!!! so cargo may have compiled little (or nothing) and executed a PRE-EXISTING binary.
$(isolation_status_line "$auto_isolated" "$effective_target_dir")
!!! 1. Before trusting this result, confirm the output above shows
!!!    $(fake_green_evidence) (full log: $logf).
!!! 2. If it does not, this is NOT evidence. Force a genuine re-run:
!!!      CLAUDIUS_FORCE=1 $SELF_CMD
!!! Tune or silence this guard with CLAUDIUS_MIN_PLAUSIBLE_DUR (0 = off).
!!! --------------------------------------------------------------------------
BANNER
}
# tee into the log too: a human/coordinator greps $logf directly, and the cache
# replay re-surfaces the banner from the log tail on every later hit.
if [[ "$fake_green_suspected" == true ]]; then
  fake_green_banner | tee -a "$logf"
fi

exit "$rc"
