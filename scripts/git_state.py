#!/usr/bin/env python3
"""Compact git state of one or more worktrees, two lines each.

Usage: git_state.py [PATH ...] [--base REF] [--fetch] [--limit N] [--timeout S]

PATH defaults to every worktree of the repository containing the current
directory. Per worktree: branch, HEAD, ahead/behind its upstream and the base
(default: the remote's default branch), dirty count, an in-progress
rebase/merge/cherry-pick/revert/bisect or a pick/revert sequence, and the live
remote head (one ``git ls-remote`` per repository and remote) compared with HEAD.

Read-only: no fetch unless ``--fetch`` (plain ``git fetch <remote>`` for each
branch's remote and the base's remote, plus an explicit refspec for the base:
``remote.<name>.fetch`` may exclude it), and git runs with
``GIT_OPTIONAL_LOCKS=0`` so ``status`` never writes the index.

Exit: 0 every field known; 1 some field unknown (remote unreachable, base
unresolved or not fetchable, fetch failed, worktree directory missing) or the
listing cut by --limit;
2 usage error or not a repository.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Optional

from origin_freshness import git_env

EXIT_OK, EXIT_UNKNOWN, EXIT_USAGE = 0, 1, 2
BASE_CANDIDATES = ("main", "master")
IN_PROGRESS = (  # (git-path, label), first match wins
    ("rebase-merge", "REBASE"),
    ("rebase-apply", "REBASE"),
    ("MERGE_HEAD", "MERGE"),
    ("CHERRY_PICK_HEAD", "CHERRY-PICK"),
    ("REVERT_HEAD", "REVERT"),
    ("sequencer", "SEQUENCER"),  # multi-commit pick/revert between commits
    ("BISECT_LOG", "BISECT"),
)


class GitError(Exception):
    """A git command failed; the message is git's first stderr line."""


def git(cwd: str, *args: str, timeout: float = 30) -> str:
    """Run git in ``cwd``; return stdout or raise GitError."""
    env = git_env(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise GitError(f"git {args[0]} timed out after {timeout:g}s") from None
    except OSError as exc:
        raise GitError(str(exc)) from None
    if proc.returncode != 0:
        lines = proc.stderr.strip().splitlines()
        raise GitError(lines[0] if lines else f"git {args[0]} exit {proc.returncode}")
    return proc.stdout


def try_git(cwd: str, *args: str) -> Optional[str]:
    """Stripped stdout, or None when git fails."""
    try:
        return git(cwd, *args).strip()
    except GitError:
        return None


def is_ancestor(cwd: str, a: str, b: str) -> bool:
    return try_git(cwd, "merge-base", "--is-ancestor", a, b) is not None


def branch_remote(cwd: str, branch: str) -> tuple[str, str]:
    """(remote, ref) the branch publishes to: same name on its upstream remote.

    The upstream's ref is ignored: ``git switch -c x origin/main`` tracks main,
    but x is still published as x.
    """
    remote = try_git(cwd, "config", f"branch.{branch}.remote")
    return (remote if remote and remote != "." else "origin"), f"refs/heads/{branch}"


def default_base(cwd: str, remote: str) -> Optional[str]:
    """``<remote>/<default branch>`` from local refs only, or None."""
    head = try_git(
        cwd, "symbolic-ref", "--quiet", "--short", f"refs/remotes/{remote}/HEAD"
    )
    if head:
        return head
    for name in BASE_CANDIDATES:
        if try_git(
            cwd, "rev-parse", "--verify", "--quiet", f"refs/remotes/{remote}/{name}"
        ):
            return f"{remote}/{name}"
    return None


def ls_remote(cwd: str, remote: str, refs: list[str], timeout: float) -> dict[str, str]:
    """Live ``{ref: sha}`` for the exact refs; absent refs are missing keys."""
    out = git(cwd, "ls-remote", remote, *refs, timeout=timeout)
    wanted = set(refs)
    result = {}
    for line in out.splitlines():
        sha, _, ref = line.partition("\t")
        if ref in wanted:
            result[ref] = sha
    return result


def in_progress(cwd: str) -> Optional[str]:
    for name, label in IN_PROGRESS:
        path = try_git(cwd, "rev-parse", "--git-path", name)
        if path and os.path.exists(os.path.join(cwd, path)):
            return label
    return None


def counts(cwd: str, ref: str) -> Optional[str]:
    """``+ahead -behind`` of HEAD versus ``ref``, or None."""
    out = try_git(cwd, "rev-list", "--left-right", "--count", f"HEAD...{ref}")
    if not out:
        return None
    ahead, behind = out.split()
    return f"+{ahead} -{behind}"


def compare_remote(cwd: str, sha: str, head: str) -> str:
    if sha == head:
        return "= local"
    if try_git(cwd, "cat-file", "-e", f"{sha}^{{commit}}") is None:
        return "not fetched"
    if is_ancestor(cwd, sha, head):
        return "local ahead"
    if is_ancestor(cwd, head, sha):
        return "remote ahead"
    return "diverged"


@dataclass
class Tree:
    path: str
    branch: Optional[str] = None  # None = detached
    head: str = ""
    missing: bool = False
    fields: list = field(default_factory=list)
    remote: tuple = ("", "")
    unknown: bool = False
    repo: str = ""  # absolute git common dir: remotes are per repository


def repo_key(path: str) -> str:
    common = "rev-parse --path-format=absolute --git-common-dir".split()
    return try_git(path, *common) or os.path.abspath(path)


def worktree_paths(cwd: str) -> list[str]:
    paths = []
    for block in git(cwd, "worktree", "list", "--porcelain").split("\n\n"):
        lines = block.splitlines()
        if lines and lines[0].startswith("worktree ") and "bare" not in lines:
            paths.append(lines[0][len("worktree ") :])
    return paths


def remote_of(cwd: str, ref: str) -> Optional[str]:
    """Remote owning a remote-tracking ref, or None."""
    full = try_git(cwd, "rev-parse", "--symbolic-full-name", ref) or ""
    remotes = (try_git(cwd, "remote") or "").split()
    return next((r for r in remotes if full.startswith(f"refs/remotes/{r}/")), None)


def tracking_refspec(cwd: str, ref: str) -> Optional[tuple[str, str]]:
    """(remote, explicit refspec refreshing remote-tracking ``ref``), or None.

    Assumes the default ``refs/heads/X`` -> ``refs/remotes/<remote>/X`` mapping.
    """
    remote = remote_of(cwd, ref)
    if not remote:
        return None
    full = git(cwd, "rev-parse", "--symbolic-full-name", ref).strip()
    return remote, f"+refs/heads/{full.removeprefix(f'refs/remotes/{remote}/')}:{full}"


def fetch(cwd: str, remote: str, refspecs: set, timeout: float) -> None:
    """Plain fetch, then ``refspecs`` explicitly: the configured ones may skip them."""
    git(cwd, "fetch", "--quiet", remote, timeout=timeout)
    if refspecs:
        git(cwd, "fetch", "--quiet", remote, *sorted(refspecs), timeout=timeout)


def inspect(path: str, base: Optional[str], unfetched_base: bool = False) -> Tree:
    tree = Tree(path)
    if not os.path.isdir(path):
        tree.missing = True
        return tree
    tree.repo = repo_key(path)
    tree.head = try_git(path, "rev-parse", "HEAD") or ""
    tree.branch = try_git(path, "symbolic-ref", "--quiet", "--short", "HEAD")
    if tree.branch:
        upstream = try_git(path, "rev-parse", "--abbrev-ref", "@{upstream}")
        configured = try_git(path, "config", f"branch.{tree.branch}.merge")
        if upstream:
            up_counts = counts(path, upstream)
            tree.unknown |= up_counts is None
            tree.fields.append(f"up {upstream} {up_counts or 'unknown'}")
        else:
            tree.fields.append("up gone" if configured else "up none")
        tree.remote = branch_remote(path, tree.branch)
    base_ref = base or default_base(path, tree.remote[0] or "origin")
    base_counts = counts(path, base_ref) if base_ref else None
    if base_counts and unfetched_base:
        tree.fields.append(f"base {base_ref} {base_counts} (not fetched)")
        tree.unknown = True
    elif base_counts:
        tree.fields.append(f"base {base_ref} {base_counts}")
    else:
        tree.fields.append(f"base {base_ref or '?'} unknown")
        tree.unknown = True
    status = try_git(path, "status", "--porcelain", "--untracked-files=normal")
    if status is None:
        tree.fields.append("dirty unknown")
        tree.unknown = True
    else:
        lines = status.splitlines()
        untracked = sum(1 for line in lines if line.startswith("??"))
        tree.fields.append(
            f"dirty {len(lines)} ({untracked} untracked)" if lines else "clean"
        )
    op = in_progress(path)
    if op:
        tree.fields.append(f"{op} in progress")
    return tree


def remote_field(tree: Tree, live: dict, errors: dict) -> str:
    if tree.branch is None:
        return "remote n/a"
    remote, ref = tree.remote
    if (tree.repo, remote) in errors:
        tree.unknown = True
        return f"remote unknown ({errors[tree.repo, remote]})"
    sha = live.get((tree.repo, remote, ref))
    if sha is None:
        return "remote absent"
    text = f"remote {sha[:7]} {compare_remote(tree.path, sha, tree.head)}"
    tracking = f"refs/remotes/{remote}/{ref.removeprefix('refs/heads/')}"
    if try_git(tree.path, "rev-parse", "--verify", "--quiet", tracking) not in (
        None,
        sha,
    ):
        text += ", tracking stale"
    return text


def parse_args(argv: list) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("paths", nargs="*", metavar="PATH", help="worktrees (default: all)")
    p.add_argument(
        "--base", help="base ref for every worktree (default: <remote>/HEAD)"
    )
    p.add_argument("--fetch", action="store_true", help="git fetch each remote first")
    p.add_argument("--limit", type=int, default=10, help="max worktrees, 0 = all")
    p.add_argument("--timeout", type=float, default=15, help="network timeout (s)")
    return p.parse_args(argv)


def main(argv: Optional[list] = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        paths = args.paths or worktree_paths(os.getcwd())
        for path in args.paths:
            git(path, "rev-parse", "--git-dir")
    except (GitError, OSError) as exc:
        print(f"git_state: {exc}", file=sys.stderr)
        return EXIT_USAGE
    cut = len(paths) - args.limit if 0 < args.limit < len(paths) else 0
    if cut:
        paths = paths[: args.limit]
    notes, errors, unfetched = [], {}, set()
    lookups: dict[tuple, tuple[str, set]] = {}  # (repo, remote) -> (cwd, refs)
    fetches: dict[tuple, tuple[str, set]] = {}  # (repo, remote) -> (cwd, refspecs)
    for path in filter(os.path.isdir, paths):
        repo = repo_key(path)
        branch = try_git(path, "symbolic-ref", "--quiet", "--short", "HEAD")
        remote = branch_remote(path, branch)[0] if branch else "origin"
        if branch:
            lookups.setdefault((repo, remote), (path, set()))[1].add(
                f"refs/heads/{branch}"
            )
            fetches.setdefault((repo, remote), (path, set()))
        base_ref = args.base or default_base(path, remote)
        spec = tracking_refspec(path, base_ref) if base_ref else None
        if spec:
            fetches.setdefault((repo, spec[0]), (path, set()))[1].add(spec[1])
        elif not args.base:
            fetches.setdefault((repo, remote), (path, set()))
        elif args.fetch:
            unfetched.add(path)
    if args.fetch:
        for (_, remote), (cwd, refspecs) in fetches.items():
            try:
                fetch(cwd, remote, refspecs, args.timeout)
            except GitError as exc:
                notes.append(f"fetch {remote} in {cwd} failed: {exc}")
    trees = [inspect(path, args.base, path in unfetched) for path in paths]
    live = {}
    for (repo, remote), (cwd, refs) in lookups.items():
        try:
            found = ls_remote(cwd, remote, sorted(refs), args.timeout)
        except GitError as exc:
            errors[repo, remote] = str(exc)
            continue
        live.update({(repo, remote, ref): sha for ref, sha in found.items()})
    unknown = bool(notes or cut)
    for tree in trees:
        if tree.missing:
            print(f"{tree.path} MISSING (prunable)\n  -")
            unknown = True
            continue
        label = tree.branch or "detached"
        print(f"{tree.path} [{label}] {tree.head[:7] or '?'}")
        print("  " + " | ".join(tree.fields + [remote_field(tree, live, errors)]))
        unknown |= tree.unknown
    for note in notes:
        print(note)
    if cut:
        print(f"{cut} more worktrees not shown (--limit 0 shows all)")
    return EXIT_UNKNOWN if unknown else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
