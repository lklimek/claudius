#!/usr/bin/env python3
"""Count a GitHub PR's review rounds (`delegate` § Review-Round Escalation).

A round is one distinct `commit_id` among submitted reviews by anyone but the PR
author that are CHANGES_REQUESTED, or COMMENTED with a non-blank body or an inline
comment that is not a thread reply. Prints the tracking line
`review_rounds: <N> @ <head sha>`. Read-only.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Iterable

from pr_watch import Runner, run_gh


def count_rounds(author: str, reviews: Iterable[dict], inline_ids: set) -> int:
    heads = set()
    for r in reviews:
        if r.get("login") == author:
            continue
        state = r.get("state")
        qualifies = state == "CHANGES_REQUESTED" or (
            state == "COMMENTED"
            and (bool((r.get("body") or "").strip()) or r.get("id") in inline_ids)
        )
        if qualifies:
            # GitHub nulls `commit_id` once the commit is gone; keep such rounds apart.
            heads.add(r.get("commit_id") or ("review", r.get("id")))
    return len(heads)


class GhError(Exception):
    pass


def _api(gh: Runner, path: str, jq: str, paginate: bool) -> list:
    args = ["api", path, *(["--paginate"] if paginate else []), "--jq", jq]
    rc, out, err = gh(args)
    if rc != 0:
        raise GhError(f"gh api {path}: {(err.strip() or 'no output').splitlines()[0]}")
    try:
        # gh writes one JSON value per "\n"; str.splitlines() would also split U+0085.
        return [json.loads(ln) for ln in out.split("\n") if ln.strip()]
    except ValueError as e:
        raise GhError(f"gh api {path}: unparseable output ({e})") from e


def main(argv: list | None = None, gh: Runner = run_gh) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("repo", help="owner/repo")
    parser.add_argument("pr", help="pull request number")
    a = parser.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", a.repo):
        parser.error("repo must be owner/repo")
    if not re.fullmatch(r"[1-9][0-9]*", a.pr):
        parser.error("pr must be a positive integer")
    base = f"repos/{a.repo}/pulls/{a.pr}"
    try:
        (pr,) = _api(gh, base, "{author: .user.login, head: .head.sha}", False)
        reviews = _api(
            gh,
            f"{base}/reviews",
            ".[] | {id, login: .user.login, state, commit_id, body}",
            True,
        )
        inline = set(
            _api(
                gh,
                f"{base}/comments",
                ".[] | select(.in_reply_to_id == null) | .pull_request_review_id",
                True,
            )
        )
        line = f"review_rounds: {count_rounds(pr['author'], reviews, inline)} @ {pr['head']}"
    except GhError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        print(f"error: unexpected GitHub data: {e!r}", file=sys.stderr)
        return 1
    print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
