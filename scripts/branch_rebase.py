#!/usr/bin/env python3
"""Rebase an ordinary feature branch and verify the result in one call.

Usage: branch_rebase.py ONTO [--old-base REF] [-C PATH] [--fetch]
                        [--test CMD] [--assume-not-stacked] [--timeout S]
                        [--verify BACKUP]

Runs ``git rebase ONTO`` (or ``git rebase --onto ONTO OLD_BASE``) on the branch
checked out at PATH after saving a backup ref, then prints old/new HEAD, a
range-diff summary, whether the net patch is unchanged, the live remote SHA to
use as the push lease, and the optional test command's result. Never pushes;
force-push approval rules are unchanged (git-and-github Safety Rule 2).
When HEAD already contains ONTO (no OLD_BASE) it only says "nothing to
rebase", naming the newest backup not contained in HEAD. After a conflict is
resolved and continued, ``--verify BACKUP`` (printed on conflict; a
``refs/backup/<branch>/`` ref other than HEAD) reports HEAD against the backup
without rebasing.

Refuses before touching history: base branches, detached HEAD, an operation in
progress, tracked changes, an OLD_BASE that is not a strict ancestor of HEAD,
a remote tip not contained in HEAD, an unreachable remote, and native gh stack layers (they follow git-and-github
references/stacked-prs.md). Unknown stack membership also refuses unless
``--assume-not-stacked``.

Exit: 0 done; 1 refused or failed (history untouched); 2 usage; 3 conflict
(rebase stopped, state kept); 4 rebased but the test command failed; 5
verification failed (including HEAD not on ONTO).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from typing import Callable, Optional

from git_state import (
    GitError,
    branch_remote,
    fetch,
    git,
    in_progress,
    is_ancestor,
    ls_remote,
    tracking_refspec,
    try_git,
)
from origin_freshness import git_env

EXIT_OK, EXIT_REFUSED, EXIT_CONFLICT, EXIT_TEST_FAILED, EXIT_UNVERIFIED = 0, 1, 3, 4, 5
BASE_BRANCH = re.compile(r"^(main|master|dev|develop|trunk)$|^v\d+(\.\d+)*-dev$")
RANGE_LINE = re.compile(r"^\s*(\d+|-):\s+(\S+)\s+([=!<>])\s+(\d+|-):\s+(\S+)\s?(.*)$")
CONTROL = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f]")
MAX_DETAIL = 8
DIFF_ARGS = (  # independent of user diff config
    "--no-color", "--no-ext-diff", "--no-textconv", "--submodule=short",
    "--ignore-submodules=none", "--no-renames", "--binary", "--src-prefix=a/",
    "--dst-prefix=b/",
)  # fmt: skip
STACK_QUERY = (
    "query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r)"
    "{pullRequest(number:$n){stack{number}}}}"
)

Gh = Callable[[list, str], tuple]


class Refused(Exception):
    pass


def clean(text: str) -> str:
    """Strip ANSI and control characters from untrusted text."""
    return CONTROL.sub("", text)


def run_gh(args: list, cwd: str) -> tuple[int, str, str]:
    env = dict(os.environ, GH_PROMPT_DISABLED="1", NO_COLOR="1")
    try:
        p = subprocess.run(
            ["gh", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=30,
            env=env,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)
    return p.returncode, p.stdout, p.stderr


def first_line(text: str) -> str:
    lines = clean(text).strip().splitlines()
    return lines[0] if lines else ""


def stack_membership(cwd: str, branch: str, gh: Gh) -> tuple[str, str]:
    """("native" | "no" | "unknown", reason) from local gh stack and GitHub."""
    rc, out, err = gh(["stack", "view", "--json"], cwd)
    if rc == 0:  # exit 0 without JSON: a first call only auto-installs gh-stack
        try:
            json.loads(out)
        except ValueError:
            rc = -1
    if rc == 0:
        return "native", "branch is in a local gh stack"
    local = "" if rc == 2 else f"gh stack view: {first_line(err) or f'exit {rc}'}"
    rc, out, err = gh(["pr", "view", branch, "--json", "number,url"], cwd)
    if rc != 0:
        if "no pull requests found" not in err:
            return "unknown", f"gh pr view: {first_line(err) or f'exit {rc}'}"
    else:
        try:
            pr = json.loads(out)
            owner, repo = pr["url"].split("/")[3:5]
            number = int(pr["number"])
        except (ValueError, KeyError, TypeError, IndexError):
            return "unknown", "gh pr view: unparseable output"
        rc, out, err = gh(
            ["api", "graphql", "-f", f"query={STACK_QUERY}", "-F", f"o={owner}",
             "-F", f"r={repo}", "-F", f"n={number}", "--jq", ".data.repository.pullRequest"],
            cwd,
        )  # fmt: skip
        try:
            stack = json.loads(out)["stack"] if rc == 0 else None
        except (ValueError, KeyError, TypeError):
            rc = 1
        if rc != 0:
            return (
                "unknown",
                f"stack lookup for PR #{number}: {first_line(err) or 'failed'}",
            )
        if stack:
            return "native", f"PR #{number} is in native stack #{stack.get('number')}"
    return ("unknown", local) if local else ("no", "")


def check_preconditions(args: argparse.Namespace, cwd: str, gh: Gh) -> str:
    """Return the branch name, or raise Refused."""
    op = in_progress(cwd)
    if op:
        raise Refused(f"{op} in progress: finish or abort it first")
    branch = try_git(cwd, "symbolic-ref", "--quiet", "--short", "HEAD")
    if not branch:
        raise Refused("detached HEAD: check out the feature branch")
    remote, _ = branch_remote(cwd, branch)
    default = try_git(
        cwd, "symbolic-ref", "--quiet", "--short", f"refs/remotes/{remote}/HEAD"
    )
    if BASE_BRANCH.match(branch) or (default and default == f"{remote}/{branch}"):
        raise Refused(f"{branch} is a base branch: never rebase it")
    dirty = try_git(cwd, "status", "--porcelain", "--untracked-files=no")
    if dirty is None or dirty:
        raise Refused(
            f"worktree dirty ({len((dirty or '?').splitlines())} tracked changes)"
        )
    kind, reason = stack_membership(cwd, branch, gh)
    if kind == "native":
        raise Refused(
            f"native stack ({reason}): follow git-and-github references/stacked-prs.md"
        )
    if kind == "unknown" and not args.assume_not_stacked:
        raise Refused(
            f"native-stack membership unknown ({reason}); verify per stacked-prs.md, "
            "then pass --assume-not-stacked"
        )
    return branch


def fetch_onto(cwd: str, onto: str, timeout: float) -> None:
    spec = tracking_refspec(cwd, onto)
    if not spec:
        raise Refused(f"--fetch needs a remote-tracking ONTO, got {onto}")
    remote = spec[0]
    try:
        fetch(cwd, remote, {spec[1]}, timeout)
    except GitError as exc:
        raise Refused(f"fetch {remote} failed: {exc}") from None


def backups(cwd: str, branch: str) -> list[str]:
    """This branch's backup refs, newest first."""
    fmt = ["--sort=-refname", "--format=%(refname)", f"refs/backup/{branch}/"]
    return (try_git(cwd, "for-each-ref", *fmt) or "").split()


def remote_lease(cwd: str, branch: str, heads: tuple, timeout: float) -> str:
    """Live remote tip ("" if absent); refuse when unknown or in none of ``heads``."""
    remote, ref = branch_remote(cwd, branch)
    try:
        sha = ls_remote(cwd, remote, [ref], timeout).get(ref, "")
    except GitError as exc:
        raise Refused(f"remote head unknown ({exc})") from None
    if sha and not any(is_ancestor(cwd, sha, h) for h in heads):
        found = next(
            (b for b in backups(cwd, branch) if is_ancestor(cwd, sha, b)), None
        )
        hint = (
            f"; already rebased? verify with --verify {shlex.quote(found)}"
            if found
            else ": integrate it first"
        )
        raise Refused(
            f"remote tip {sha[:12]} ({remote} {ref}) not in local history{hint}"
        )
    return sha


def backup(cwd: str, branch: str, head: str) -> str:
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    for n in range(100):
        ref = f"refs/backup/{branch}/{stamp}" + (f"-{n}" if n else "")
        if try_git(cwd, "update-ref", ref, head, "") is not None:
            return ref
    raise Refused("could not create a backup ref")


def range_diff(cwd: str, old: str, new: str) -> tuple[dict, list]:
    counts = {"=": 0, "!": 0, "<": 0, ">": 0}
    details = []
    sides = [git(cwd, "log", "--format=%h %s", r).splitlines() for r in (old, new)]
    if not all(sides):  # range-diff rejects an empty range
        for mark, side in zip("<>", sides):
            counts[mark] = len(side)
            details += [f"  {mark} {clean(line)[:88]}" for line in side]
        return counts, details
    # range-diff's inner log ignores --ignore-submodules: override via config
    regexp = r"^submodule\..*\.ignore$"
    keys = try_git(
        cwd, "config", "-f", ".gitmodules", "--name-only", "--get-regexp", regexp
    )
    unignore = [a for k in (keys or "").splitlines() for a in ("-c", f"{k}=none")]
    out = git(
        cwd, "-c", "diff.ignoreSubmodules=none", *unignore,
        "range-diff", "--no-color", old, new,
    )  # fmt: skip
    for line in out.splitlines():
        m = RANGE_LINE.match(line)
        if not m:
            continue
        mark = m.group(3)
        counts[mark] += 1
        if mark != "=":
            sha = m.group(5) if mark != "<" else m.group(2)
            details.append(f"  {mark} {sha[:7]} {clean(m.group(6))[:80]}")
    return counts, details


def file_patches(cwd: str, a: str, b: str) -> dict[str, str]:
    """Per-file diff text without blob ids or hunk line numbers."""
    out = git(cwd, "diff", *DIFF_ARGS, a, b)
    files: dict[str, list] = {}
    current = None
    for line in out.splitlines():
        if line.startswith("diff --git "):
            current = files.setdefault(line, [])
        elif current is None or line.startswith("index "):
            continue
        elif line.startswith("@@"):
            current.append("@@" + line.split("@@", 2)[-1])
        else:
            current.append(line)
    return {k.split(" b/", 1)[-1]: "\n".join(v) for k, v in files.items()}


def replay_changed(cwd: str, base_point: str, old: str, onto: str, new: str) -> list:
    """Files where ``new`` differs from the old patch replayed onto ``onto``.

    Catches what position-free patch text cannot: the same edit moved to another
    occurrence of repeated text. Raises GitError when the replay fails.
    """
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(git_env(os.environ), GIT_INDEX_FILE=os.path.join(tmp, "index"))

        def run(*args: str, stdin: bytes = b"") -> bytes:
            p = subprocess.run(
                ["git", *args],
                cwd=cwd,
                input=stdin,
                capture_output=True,
                env=env,
                check=False,
            )
            if p.returncode:
                err = first_line(p.stderr.decode(errors="replace"))
                raise GitError(f"replaying the old patch onto ONTO: {err}")
            return p.stdout

        patch = run("diff", *DIFF_ARGS, base_point, old)
        run("read-tree", onto)
        if patch:
            run("apply", "--cached", "--whitespace=nowarn", stdin=patch)
        tree = run("write-tree").decode().strip()
        out = run("diff-tree", "-r", "--name-only", "--no-renames", tree, new)
    return out.decode(errors="replace").splitlines()


def run_test(cwd: str, cmd: str) -> tuple[bool, list]:
    log_dir = os.environ.get("TMPDIR") or (
        "/data/tmp" if os.path.isdir("/data/tmp") else None
    )
    fd, log = tempfile.mkstemp(prefix="branch-rebase-test-", suffix=".log", dir=log_dir)
    start = time.monotonic()
    with os.fdopen(fd, "w") as fh:
        rc = subprocess.run(
            ["bash", "-c", cmd],
            cwd=cwd,
            stdout=fh,
            stderr=subprocess.STDOUT,
            check=False,
        ).returncode
    took = f"{time.monotonic() - start:.0f}s"
    if rc == 0:
        return True, [f"test: PASS ({took}) log {log}"]
    with open(log, errors="replace") as fh:
        tail = [f"  {clean(line.rstrip())[:160]}" for line in fh.readlines()[-10:]]
    return False, [f"test: FAIL exit {rc} ({took}) log {log}", *tail]


def report_conflict(cwd: str, verify: str) -> None:
    files = (try_git(cwd, "diff", "--name-only", "--diff-filter=U") or "").splitlines()
    stopped = try_git(cwd, "log", "-1", "--format=%h %s", "REBASE_HEAD") or "?"
    print(f"CONFLICT at {clean(stopped)[:90]}")
    for f in files[:MAX_DETAIL]:
        print(f"  U {f}")
    if len(files) > MAX_DETAIL:
        print(f"  ... {len(files) - MAX_DETAIL} more")
    q = shlex.quote(cwd)
    print(f"continue: resolve, git -C {q} add <files>, git -C {q} rebase --continue")
    print(f"abort:    git -C {q} rebase --abort  (restores the old HEAD)")
    print(f"verify after --continue: {verify}")


def parse_args(argv: list) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("onto", metavar="ONTO", help="new base, e.g. origin/main")
    p.add_argument(
        "--old-base", help="old base commit: git rebase --onto ONTO OLD_BASE"
    )
    p.add_argument("-C", dest="path", default=".", help="worktree (default: cwd)")
    p.add_argument("--fetch", action="store_true", help="fetch ONTO's remote first")
    p.add_argument("--test", help="shell command run in the worktree after rebasing")
    p.add_argument(
        "--verify",
        metavar="BACKUP",
        help="no rebase: report HEAD against BACKUP (a refs/backup/<branch>/ ref)",
    )
    p.add_argument(
        "--assume-not-stacked",
        action="store_true",
        help="proceed when native-stack membership cannot be determined",
    )
    p.add_argument("--timeout", type=float, default=30, help="network timeout (s)")
    return p.parse_args(argv)


def resolve(cwd: str, ref: str) -> str:
    sha = try_git(cwd, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    if not sha:
        raise Refused(f"unknown ref: {ref}")
    return sha


def report(cwd: str, onto: str, old_base: Optional[str], old: str, lease: str) -> int:
    """Range-diff, patch and lease of HEAD against the pre-rebase ``old``."""
    new = git(cwd, "rev-parse", "HEAD").strip()
    print(f"onto {onto[:12]}: old {old[:12]} new {new[:12]}")
    try:
        if not is_ancestor(cwd, onto, new):
            raise GitError(f"HEAD is not on {onto[:12]}")
        base_point = old_base or git(cwd, "merge-base", onto, old).strip()
        counts, details = range_diff(cwd, f"{base_point}..{old}", f"{onto}..{new}")
        before = file_patches(cwd, base_point, old)
        after = file_patches(cwd, onto, new)
        changed = sorted(
            f for f in before.keys() | after.keys() if before.get(f) != after.get(f)
        )
        if not changed:
            changed = replay_changed(cwd, base_point, old, onto, new)
    except GitError as exc:
        print(f"UNVERIFIED: {exc}")
        return EXIT_UNVERIFIED
    print(
        f"range-diff: {counts['=']} identical, {counts['!']} changed, "
        f"{counts['<']} dropped, {counts['>']} added"
    )
    for line in details[:MAX_DETAIL]:
        print(line)
    if len(details) > MAX_DETAIL:
        print(f"  ... {len(details) - MAX_DETAIL} more")
    more = f" (+{len(changed) - MAX_DETAIL} more)" if len(changed) > MAX_DETAIL else ""
    print(
        "patch: unchanged"
        if not changed
        else f"patch: CHANGED {', '.join(changed[:MAX_DETAIL])}{more}"
    )
    print(lease_line(lease))
    return EXIT_OK


def lease_line(lease: str) -> str:
    if not lease:
        return "lease: none (branch not on remote)"
    return f"lease: {lease} (remote tip before rebase; force-push approval rules unchanged)"


def nothing_to_rebase(cwd: str, branch: str, onto: str, head: str) -> int:
    """HEAD already contains ONTO: no backup, no rebase, no self-comparison."""
    earlier = next(
        (b for b in backups(cwd, branch) if not is_ancestor(cwd, b, head)), None
    )
    hint = (
        f"; verify an earlier rebase with --verify {shlex.quote(earlier)}"
        if earlier
        else ""
    )
    print(f"nothing to rebase: HEAD {head[:12]} already contains {onto}{hint}")
    return EXIT_OK


def main(argv: Optional[list] = None, gh: Gh = run_gh) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        cwd = git(args.path, "rev-parse", "--show-toplevel").strip()
        if args.verify:
            if in_progress(cwd):
                raise Refused("operation in progress: finish it first")
            branch = try_git(cwd, "symbolic-ref", "--quiet", "--short", "HEAD")
            if not branch:
                raise Refused("detached HEAD: check out the feature branch")
            full = try_git(cwd, "rev-parse", "--symbolic-full-name", args.verify) or ""
            if not full.startswith(f"refs/backup/{branch}/"):
                raise Refused(
                    f"--verify needs a refs/backup/{branch}/ ref, got {args.verify}"
                )
            old = resolve(cwd, args.verify)
            if old == git(cwd, "rev-parse", "HEAD").strip():
                raise Refused(f"{args.verify} equals HEAD: nothing to verify")
        else:
            branch = check_preconditions(args, cwd, gh)
            old = git(cwd, "rev-parse", "HEAD").strip()
        if args.fetch:
            fetch_onto(cwd, args.onto, args.timeout)
        onto = resolve(cwd, args.onto)
        old_base = args.old_base and resolve(cwd, args.old_base)
        if old_base and (old_base == old or not is_ancestor(cwd, old_base, old)):
            raise Refused(
                f"--old-base {args.old_base} must be a strict ancestor of {old[:12]}"
            )
        new = git(cwd, "rev-parse", "HEAD").strip()
        lease = remote_lease(cwd, branch, (old, new), args.timeout)
        if args.verify:
            return report(cwd, onto, old_base, old, lease)
        if not old_base and is_ancestor(cwd, onto, old):
            return nothing_to_rebase(cwd, branch, args.onto, old)
        ref = backup(cwd, branch, old)
    except (Refused, GitError) as exc:
        print(f"REFUSED: {exc}")
        return EXIT_REFUSED

    cmd = ["git", "rebase", "--no-autostash", "--no-autosquash", "--no-update-refs"]
    cmd += ["--no-rebase-merges"]
    cmd += ["--onto", onto, old_base] if old_base else [onto]
    env = dict(git_env(os.environ), GIT_EDITOR="true")
    p = subprocess.run(
        cmd, cwd=cwd, capture_output=True, text=True, env=env, check=False
    )
    print(f"backup: {ref} (old {old[:12]})")
    if p.returncode != 0:
        if in_progress(cwd) == "REBASE":
            print(lease_line(lease))
            verify = ["python3", os.path.abspath(__file__), "-C", cwd, onto]
            verify += ["--old-base", old_base] if old_base else []
            report_conflict(cwd, shlex.join([*verify, "--verify", ref]))
            return EXIT_CONFLICT
        print(
            f"FAILED: git rebase: {first_line(p.stderr) or p.returncode}; HEAD {old[:12]}"
        )
        return EXIT_REFUSED
    print(f"rebased {branch} onto {args.onto}")
    code = report(cwd, onto, old_base, old, lease)
    if code == EXIT_OK and args.test:
        ok, lines = run_test(cwd, args.test)
        print("\n".join(lines))
        if not ok:
            return EXIT_TEST_FAILED
    return code


if __name__ == "__main__":
    sys.exit(main())
