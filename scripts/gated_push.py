#!/usr/bin/env python3
"""Run the mechanical pre-push gates, push the current branch, verify the result.

Usage: gated_push.py [-C PATH] [--remote R] [--pr N | --base BRANCH]
                     [--expect-head SHA] [--lease SHA] [--gate-bot LOGIN]
                     [--body-file FILE] [--dry-run]

Gates, in order: no operation in progress; branch checked out and not a base
branch (main, master, dev, develop, trunk, vX.Y-dev, or the PR/target base);
clean worktree including untracked files; HEAD equals --expect-head (the
reviewed head); with --pr, the PR's head branch is this branch; the base (PR
base, else --base, else the remote's default branch) is fetched and is an
ancestor of HEAD; the live remote tip is known and either equals HEAD (nothing
to push), is an ancestor (fast-forward) or equals --lease (forced with
``--force-with-lease``, never plain ``--force``); with --gate-bot, ``pr_watch.py
gate`` reports no running review. Then pushes the exact SHA, checks it with
``git ls-remote``, and applies --body-file to the PR. --dry-run stops before the
push and prints the plan.

These are the mechanical gates of git-and-github § Before Every Push only: the
review gate, bot reconciliation and force-push approval stay with the caller.
Uses plain git/gh; for elevated access wrap the whole command in ghsudo.

Exit: 0 pushed and verified (or nothing to push); 1 refused, nothing pushed;
2 usage; 3 HOLD, gate bot reviewing; 4 push failed or not verified, check the
remote; 5 pushed and verified, PR body not applied.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional

from origin_freshness import git_env

EXIT_OK, EXIT_REFUSED, EXIT_HOLD, EXIT_PUSH_FAILED, EXIT_BODY_FAILED = 0, 1, 3, 4, 5
GATE_IDLE, GATE_REVIEWING = 0, 3  # pr_watch.py gate exit codes
BASE_BRANCH = re.compile(r"^(main|master|dev|develop|trunk)$|^v\d+(\.\d+)*-dev$")
CONTROL = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f]")
PR_WATCH = Path(__file__).resolve().parent / "pr_watch.py"

Runner = Callable[[list, str], tuple]


class GitError(Exception):
    pass


class Stop(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def clean(text: str) -> str:
    """Strip ANSI and control characters from untrusted text."""
    return CONTROL.sub("", text)


def first_line(text: str) -> str:
    lines = clean(text).strip().splitlines()
    return lines[0] if lines else ""


def git(cwd: str, *args: str, timeout: float = 60) -> str:
    try:
        p = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            env=git_env(os.environ),
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise GitError(f"git {args[0]} timed out after {timeout:g}s") from None
    except OSError as exc:
        raise GitError(str(exc)) from None
    if p.returncode != 0:
        raise GitError(first_line(p.stderr) or f"git {args[0]} exit {p.returncode}")
    return p.stdout.strip()


def try_git(cwd: str, *args: str) -> Optional[str]:
    try:
        return git(cwd, *args)
    except GitError:
        return None


def run_cmd(argv: list, cwd: str) -> tuple[int, str, str]:
    env = dict(os.environ, GH_PROMPT_DISABLED="1", NO_COLOR="1")
    try:
        p = subprocess.run(
            argv,
            cwd=cwd,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=120,
            env=env,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)
    return p.returncode, p.stdout, p.stderr


def run_gh(args: list, cwd: str) -> tuple[int, str, str]:
    return run_cmd(["gh", *args], cwd)


def run_gate(args: list, cwd: str) -> tuple[int, str, str]:
    return run_cmd([sys.executable, str(PR_WATCH), "gate", *args], cwd)


def live_tip(cwd: str, remote: str, ref: str, timeout: float) -> str:
    """Live SHA of ``ref`` on ``remote`` ("" if absent); Stop when unknown."""
    try:
        out = git(cwd, "ls-remote", remote, ref, timeout=timeout)
    except GitError as exc:
        raise Stop(EXIT_REFUSED, f"remote {remote} unknown ({exc})") from None
    for line in out.splitlines():
        sha, _, name = line.partition("\t")
        if name == ref:
            return sha
    return ""


def default_branch(cwd: str, remote: str, timeout: float) -> str:
    try:
        out = git(cwd, "ls-remote", "--symref", remote, "HEAD", timeout=timeout)
    except GitError as exc:
        raise Stop(EXIT_REFUSED, f"remote default branch unknown ({exc})") from None
    m = re.search(r"^ref: refs/heads/(\S+)\tHEAD$", out, re.M)
    if not m:
        raise Stop(EXIT_REFUSED, "remote default branch unknown; pass --base or --pr")
    return m.group(1)


def pr_info(gh: Runner, cwd: str, pr: int) -> dict:
    rc, out, err = gh(
        ["pr", "view", str(pr), "--json", "baseRefName,headRefName,url"], cwd
    )
    try:
        info = json.loads(out)
        info["repo"] = "/".join(info["url"].split("/")[3:5])
        if rc != 0 or not (info["baseRefName"] and info["headRefName"]):
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Stop(
            EXIT_REFUSED, f"PR #{pr} unknown ({first_line(err) or 'bad gh output'})"
        ) from None
    return info


def check(args: argparse.Namespace, gh: Runner, gate: Runner) -> tuple[list, dict]:
    """Run every gate; return (push argv, plan facts) or raise Stop."""
    cwd = args.cwd
    for name, label in (
        ("rebase-merge", "rebase"),
        ("rebase-apply", "rebase"),
        ("MERGE_HEAD", "merge"),
        ("CHERRY_PICK_HEAD", "cherry-pick"),
        ("REVERT_HEAD", "revert"),
    ):
        path = try_git(cwd, "rev-parse", "--git-path", name)
        if path and os.path.exists(os.path.join(cwd, path)):
            raise Stop(EXIT_REFUSED, f"{label} in progress")
    branch = try_git(cwd, "symbolic-ref", "--quiet", "--short", "HEAD")
    if not branch:
        raise Stop(EXIT_REFUSED, "detached HEAD: check out the branch to push")
    info = pr_info(gh, cwd, args.pr) if args.pr else {}
    if info and info["headRefName"] != branch:
        raise Stop(
            EXIT_REFUSED,
            f"PR #{args.pr} head is {clean(info['headRefName'])}, not {branch}",
        )
    base = info.get("baseRefName") or args.base
    if BASE_BRANCH.match(branch) or branch == base:
        raise Stop(EXIT_REFUSED, f"{branch} is a base branch: never push it")
    status = try_git(cwd, "status", "--porcelain", "--untracked-files=normal")
    if status is None or status:
        n = len((status or "?").splitlines())
        raise Stop(EXIT_REFUSED, f"worktree dirty ({n} entries incl. untracked)")
    head = git(cwd, "rev-parse", "HEAD")
    if args.expect_head:
        expected = try_git(cwd, "rev-parse", "--verify", "--quiet", args.expect_head)
        if expected != head:
            raise Stop(
                EXIT_REFUSED, f"HEAD {head[:12]} is not the expected {args.expect_head}"
            )
    base = base or default_branch(cwd, args.remote, args.timeout)
    if branch == base:
        raise Stop(EXIT_REFUSED, f"{branch} is a base branch: never push it")
    tracking = f"refs/remotes/{args.remote}/{base}"
    try:
        git(
            cwd,
            "fetch",
            "--quiet",
            args.remote,
            f"+refs/heads/{base}:{tracking}",
            timeout=args.timeout,
        )
    except GitError as exc:
        raise Stop(EXIT_REFUSED, f"fetch {args.remote}/{base} failed: {exc}") from None
    base_sha = git(cwd, "rev-parse", tracking)
    if try_git(cwd, "merge-base", "--is-ancestor", base_sha, head) is None:
        raise Stop(
            EXIT_REFUSED,
            f"fetched {args.remote}/{base} {base_sha[:12]} is not an ancestor of HEAD: "
            "integrate the base (merge-base skill)",
        )
    ref = f"refs/heads/{branch}"
    tip = live_tip(cwd, args.remote, ref, args.timeout)
    lease = ""
    if args.lease:  # a SHA the caller checked, never a ref that may be stale
        if re.fullmatch(r"[0-9a-f]{7,40}", args.lease):
            lease = try_git(cwd, "rev-parse", "--verify", "--quiet", args.lease) or ""
        if not lease and re.fullmatch(r"[0-9a-f]{40}", args.lease):
            lease = args.lease
        if not lease:
            raise Stop(EXIT_REFUSED, f"--lease {args.lease}: need a commit SHA")
    facts = {"branch": branch, "head": head, "base": f"{args.remote}/{base}"}
    facts.update(base_sha=base_sha, tip=tip, repo=info.get("repo"))
    if tip == head:
        return [], facts
    if lease:
        if tip != lease:
            raise Stop(
                EXIT_REFUSED,
                f"lease {lease[:12]} does not match remote tip {tip[:12] or '(absent)'}",
            )
        push = [f"--force-with-lease={ref}:{lease}"]
    elif not tip or try_git(cwd, "merge-base", "--is-ancestor", tip, head) is not None:
        push = []
    else:
        raise Stop(
            EXIT_REFUSED,
            f"remote tip {tip[:12]} is not an ancestor of HEAD: non-fast-forward; "
            "force only with --lease <checked remote SHA> after approval",
        )
    if args.gate_bot:
        gate_args = ["--gate-bot", args.gate_bot, "--repo", info["repo"], str(args.pr)]
        rc, out, err = gate(gate_args, cwd)
        detail = " | ".join(clean(out).strip().splitlines()[-2:]) or first_line(err)
        if rc == GATE_REVIEWING:
            raise Stop(EXIT_HOLD, f"HOLD: {args.gate_bot} is reviewing ({detail})")
        if rc != GATE_IDLE:
            raise Stop(EXIT_REFUSED, f"bot gate unknown, exit {rc} ({detail})")
        facts["gate"] = detail
    return ["push", *push, args.remote, f"{head}:{ref}"], facts


def apply_body(gh: Runner, cwd: str, pr: int, body_file: str) -> Optional[str]:
    """Edit the PR body and read it back; return an error or None."""
    rc, _, err = gh(["pr", "edit", str(pr), "--body-file", body_file], cwd)
    if rc != 0:
        return f"gh pr edit: {first_line(err) or f'exit {rc}'}"
    rc, out, err = gh(["pr", "view", str(pr), "--json", "body"], cwd)
    try:
        live = json.loads(out)["body"] if rc == 0 else None
    except (ValueError, KeyError, TypeError):
        live = None
    want = Path(body_file).read_text(encoding="utf-8")
    if live is None or live.replace("\r\n", "\n").strip() != want.strip():
        return "PR body differs from the file after the edit"
    return None


def parse_args(argv: list) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("-C", dest="path", default=".", help="worktree (default: cwd)")
    p.add_argument("--remote", default="origin")
    p.add_argument("--pr", type=int, help="PR number: base, head check, gate, body")
    p.add_argument("--base", help="target base branch name when there is no PR")
    p.add_argument("--expect-head", help="reviewed head SHA HEAD must equal")
    p.add_argument("--lease", help="checked remote SHA: force with lease")
    p.add_argument(
        "--gate-bot",
        default=os.environ.get("GATE_BOT"),
        help="run pr_watch.py gate for this bot (env GATE_BOT); needs --pr",
    )
    p.add_argument("--body-file", help="PR body applied after a verified push")
    p.add_argument("--dry-run", action="store_true", help="print the plan only")
    p.add_argument("--timeout", type=float, default=60, help="network timeout (s)")
    args = p.parse_args(argv)
    if args.pr is None and args.body_file:
        p.error("--body-file needs --pr")
    if args.body_file and not os.path.isfile(args.body_file):
        p.error(f"--body-file {args.body_file}: no such file")
    if args.pr is None and any(a.startswith("--gate-bot") for a in argv):
        p.error("--gate-bot needs --pr")
    if args.pr is None:
        args.gate_bot = None  # env GATE_BOT without a PR: nothing to gate
    return args


def main(
    argv: Optional[list] = None, gh: Runner = run_gh, gate: Runner = run_gate
) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        args.cwd = git(args.path, "rev-parse", "--show-toplevel")
        push, facts = check(args, gh, gate)
    except (Stop, GitError) as exc:
        code = getattr(exc, "code", EXIT_REFUSED)
        print(f"{'' if code == EXIT_HOLD else 'REFUSED: '}{exc}")
        return code
    head, tip = facts["head"], facts["tip"]
    print(
        f"{facts['branch']} {head[:12]}: base {facts['base']} {facts['base_sha'][:12]} "
        f"ancestor, remote {tip[:12] or '(absent)'}, clean"
    )
    if "gate" in facts:
        print(f"gate: idle ({facts['gate']})")
    if args.dry_run:
        print(
            "dry-run: " + ("nothing to push" if not push else "git " + " ".join(push))
        )
        if args.body_file:
            print(f"dry-run: then gh pr edit {args.pr} --body-file {args.body_file}")
        return EXIT_OK
    if push:
        try:
            git(args.cwd, *push, timeout=args.timeout)
        except GitError as exc:
            print(f"FAILED: git push: {exc}")
        try:
            now = live_tip(
                args.cwd, args.remote, f"refs/heads/{facts['branch']}", args.timeout
            )
        except Stop as exc:
            now = f"unknown: {exc}"
        if now != head:
            print(f"FAILED: remote is {now[:60] or '(absent)'}, not {head[:12]}")
            return EXIT_PUSH_FAILED
        print(f"pushed {head} verified by ls-remote")
    else:
        print(f"already pushed: remote is {head}")
    if args.body_file:
        error = apply_body(gh, args.cwd, args.pr, args.body_file)
        if error:
            print(f"FAILED: body not applied: {error}")
            return EXIT_BODY_FAILED
        print(f"body: applied to PR #{args.pr} and read back")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
