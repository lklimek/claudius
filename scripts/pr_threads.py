#!/usr/bin/env python3
"""List a PR's unresolved review threads, or apply per-thread reply/resolve actions.

    pr_threads.py [--repo owner/name] list [--bot LOGIN ...] [--limit N] <pr>
    pr_threads.py [--repo owner/name] apply <pr> <actions.json>

``list`` prints one line per unresolved thread: thread id, first comment id (the
reply target), author, bot/human, path:line, outdated flag and the comment's first
line. Bots are GitHub App accounts plus ``--bot`` logins.

``apply`` reads a JSON list of ``{"thread": "<PRRT_ id or first comment id>",
"action": "reply" | "resolve" | "both", "body": "..."}`` (``body_file`` instead of
``body``: a path relative to the actions file). Bodies are posted verbatim, so they
carry the caller's attribution footer. Every row is checked before any write; then
actions run in order through the gh-post-review-reply.sh and
gh-resolve-review-threads.sh wrappers and stop at the first failure, printing what
was not applied. A reply already posted with the same body, or a thread already
resolved, is skipped, so a rerun does not double-post. Exit 0 all applied or
skipped, 2 rejected or failed. Executes decisions only; it makes none.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable, Optional

from pr_watch import clean, default_repo, first_line, run_gh

SCRIPT_DIR = Path(__file__).resolve().parent
EXIT_OK, EXIT_FAIL = 0, 2
ACTIONS = {"reply": ("reply",), "resolve": ("resolve",), "both": ("reply", "resolve")}
TEXT_MAX = 100

# (script name, args) -> (returncode, stdout, stderr)
ScriptRunner = Callable[[str, list], "tuple[int, str, str]"]


def run_script(script: str, args: list) -> tuple[int, str, str]:
    try:
        p = subprocess.run(
            [str(SCRIPT_DIR / script), *args],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)
    return p.returncode, p.stdout, p.stderr


class Rejected(Exception):
    pass


def norm(body: str) -> str:
    return body.replace("\r\n", "\n").strip()


def first_text(body: str) -> str:
    text = re.sub(r"<!--.*?-->", "", body or "", flags=re.S)
    line = next((ln.strip() for ln in text.split("\n") if ln.strip()), "")
    return clean(line)[:TEXT_MAX]


def fetch_threads(run: ScriptRunner, repo: str, pr: int) -> list:
    rc, out, err = run("gh-list-review-threads.sh", [repo, str(pr)])
    try:
        data = json.loads(out) if rc == 0 else None
        nodes = data["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
    except (ValueError, TypeError, KeyError):
        raise Rejected(f"threads unknown ({first_line(err)})") from None
    return nodes


def first_comment(t: dict) -> dict:
    nodes = (t.get("comments") or {}).get("nodes") or []
    return nodes[0] if nodes else {}


def cmd_list(a, run: ScriptRunner) -> int:
    try:
        threads = fetch_threads(run, a.repo, a.pr)
    except Rejected as e:
        print(f"PR{a.pr}: {e}")
        return EXIT_FAIL
    bots = {b.casefold() for b in a.bot}
    rows, n_bot = [], 0
    for t in threads:
        if t.get("isResolved"):
            continue
        c = first_comment(t)
        author = c.get("author") or {}
        login = author.get("login") or "-"
        bot = (
            author.get("__typename") == "Bot"
            or login.endswith("[bot]")
            or login.casefold() in bots
        )
        n_bot += bot
        line = c.get("line") or c.get("originalLine") or "-"
        outdated = " outdated" if t.get("isOutdated") else ""
        rows.append(
            f"{t.get('id')} {c.get('databaseId')} {clean(login)} "
            f"{'bot' if bot else 'human'} {clean(c.get('path') or '-')}:{line}"
            f"{outdated} — {first_text(c.get('body') or '')}"
        )
    print(
        f"PR{a.pr}: {len(rows)} unresolved of {len(threads)} threads "
        f"({n_bot} bot, {len(rows) - n_bot} human)"
    )
    for r in rows[: a.limit]:
        print(r)
    if len(rows) > a.limit:
        print(f"… {len(rows) - a.limit} more not shown (--limit {a.limit})")
    return EXIT_OK


def load_steps(a, run: ScriptRunner) -> list:
    """Validated (thread, step, body, first comment id, resolved, posted url) rows."""
    path = Path(a.actions)
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Rejected(f"actions file unreadable ({e})") from None
    if not isinstance(rows, list):
        raise Rejected("actions file must be a JSON list")
    threads = fetch_threads(run, a.repo, a.pr)
    by_id = {t.get("id"): t for t in threads}
    by_comment = {str(first_comment(t).get("databaseId")): t for t in threads}
    planned, seen = [], set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("thread"), str):
            raise Rejected("each action needs a string thread")
        key, action = row["thread"], row.get("action")
        if action not in ACTIONS:
            raise Rejected(f"{key}: action must be reply, resolve or both")
        t = by_id.get(key) or by_comment.get(key)
        if t is None:
            raise Rejected(f"{key}: no such thread on PR{a.pr}")
        if t["id"] in seen:
            raise Rejected(f"{key}: thread {t['id']} listed twice")
        seen.add(t["id"])
        body = None
        if "reply" in ACTIONS[action]:
            sources = [k for k in ("body", "body_file") if k in row]
            if len(sources) != 1:
                raise Rejected(f"{key}: reply needs exactly one of body, body_file")
            body = row.get("body")
            if "body_file" in row:
                try:
                    body = (path.parent / str(row["body_file"])).read_text(
                        encoding="utf-8"
                    )
                except OSError as e:
                    raise Rejected(f"{key}: body_file unreadable ({e})") from None
            if not isinstance(body, str) or not norm(body):
                raise Rejected(f"{key}: empty reply body")
        planned.append((key, t, action, body))
    replies: dict = {}
    if any(body is not None for *_, body in planned):
        rc, out, err = run("gh-fetch-review-comments.sh", [a.repo, str(a.pr)])
        try:
            comments = json.loads(out) if rc == 0 else None
            for c in comments:
                replies.setdefault(c.get("in_reply_to_id"), {})[
                    norm(c.get("body") or "")
                ] = c.get("html_url") or "?"
        except (ValueError, TypeError, AttributeError):
            raise Rejected(f"review comments unknown ({first_line(err)})") from None
    steps = []
    for key, t, action, body in planned:
        cid = first_comment(t).get("databaseId")
        posted = replies.get(cid, {}).get(norm(body)) if body is not None else None
        if body is not None and t.get("isResolved") and not posted:
            raise Rejected(f"{key}: thread already resolved; not replying")
        for step in ACTIONS[action]:
            steps.append((t["id"], step, body, cid, t.get("isResolved"), posted))
    return steps


def post_reply(run: ScriptRunner, a, cid: int, body: str) -> tuple[bool, str]:
    fd, name = tempfile.mkstemp(prefix="pr-threads-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
        rc, out, err = run(
            "gh-post-review-reply.sh", [a.repo, str(a.pr), str(cid), name]
        )
    finally:
        os.unlink(name)
    url = out.strip().split("\n")[0] if out.strip() else ""
    if rc != 0 or not url:
        return False, first_line(err) if rc != 0 else "no reply URL returned"
    return True, url


def resolve(run: ScriptRunner, thread: str) -> tuple[bool, str]:
    rc, out, err = run("gh-resolve-review-threads.sh", [thread])
    if rc != 0:
        return False, first_line(err)
    if '"isResolved":true' not in re.sub(r"\s", "", out):
        return False, f"unconfirmed ({first_line(out + err)})"
    return True, ""


def cmd_apply(a, run: ScriptRunner) -> int:
    try:
        steps = load_steps(a, run)
    except Rejected as e:
        print(f"rejected: {e}\nnothing applied")
        return EXIT_FAIL
    applied = skipped = 0
    for i, (thread, step, body, cid, resolved, posted) in enumerate(steps):
        if step == "reply" and posted:
            print(f"skip reply {thread}: already posted {clean(posted)}")
            skipped += 1
            continue
        if step == "resolve" and resolved:
            print(f"skip resolve {thread}: already resolved")
            skipped += 1
            continue
        ok, detail = (
            post_reply(run, a, cid, body) if step == "reply" else resolve(run, thread)
        )
        if not ok:
            rest = ", ".join(f"{t} {s}" for t, s, *_ in steps[i:])
            print(f"FAIL {step} {thread}: {clean(detail)}\nnot applied: {rest}")
            return EXIT_FAIL
        print(f"ok {step} {thread}" + (f" {clean(detail)}" if detail else ""))
        applied += 1
    print(f"applied {applied}, skipped {skipped}")
    return EXIT_OK


def positive(s: str) -> int:
    if not s.isdigit() or int(s) < 1:
        raise argparse.ArgumentTypeError(f"not a positive integer: {s!r}")
    return int(s)


def parse_args(argv: list) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument(
        "--repo", help="owner/name; default: the current checkout's repository"
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list", help="unresolved threads, one line each")
    ls.add_argument(
        "--bot", action="append", default=[], help="login to count as a bot"
    )
    ls.add_argument("--limit", type=positive, default=20, help="lines shown (20)")
    ls.add_argument("pr", type=positive)
    ap = sub.add_parser("apply", help="reply to / resolve threads from a JSON file")
    ap.add_argument("pr", type=positive)
    ap.add_argument("actions", help="JSON list of {thread, action, body|body_file}")
    return p.parse_args(argv)


def main(argv: Optional[list] = None, run: ScriptRunner = run_script) -> int:
    a = parse_args(sys.argv[1:] if argv is None else argv)
    a.repo = a.repo or default_repo(run_gh)
    if not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", a.repo or ""):
        print(
            "pr_threads: set --repo owner/name or run inside a checkout",
            file=sys.stderr,
        )
        return EXIT_FAIL
    return (cmd_list if a.cmd == "list" else cmd_apply)(a, run)


if __name__ == "__main__":
    sys.exit(main())
