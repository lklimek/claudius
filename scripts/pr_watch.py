#!/usr/bin/env python3
"""Wait for new PR events; optionally check whether a review bot is working.

    pr_watch.py watch [options] <pr> [<pr> ...]
    pr_watch.py gate  [options] <pr>
    pr_watch.py snapshot [options] <pr> [<pr> ...]

``watch`` uses GitHub Event Streams to trigger full readings when available and
keeps polling for missed and uncovered changes. It prints one line per PR with
a new head, unresolved thread, submitted verdict or review body, failed check
attempt, or current-head gate verdict. Items
already observed in this run and removals do not emit. The first successful
reading prints unless ``--quiet-init`` is set. Lines show the current PR state,
review decision, draft flag, unresolved threads, checks and configured adapters.
``--oneshot`` exits 0 after the first printing pass, or 2 once
``ONESHOT_FAILED_READS`` full readings in a row failed for every PR.
Every ``--probe-interval`` seconds in between, conditional REST requests on the
PR's issue record, its last-read head's check runs and statuses, and (with a
gate bot) the first comment page cost no rate limit on a 304. A changed endpoint
triggers an early full reading. Polling uses ``--interval`` and
``--probe-interval`` as usual unless a listener is attached, when both cadences
are doubled. ``--no-events`` uses polling alone.

``gate`` prints ``feed: ...`` and ``gate: <updated_at> <status line>`` and exits
3 for observed running work, 0 for known non-running work, 2 for unknown evidence
or a fetch/usage error. These are observations, never push or merge permissions.

``snapshot`` prints one block per PR: state, draft, head vs the local branch,
base, title, merge state, review decision, stack, failed/pending/cancelled
checks, unresolved threads by author, Hygiene and (with a gate bot) the gate. It
exits 0 when every field is known, 2 when any is unknown or failed (named on
the block's last line). GitHub text is stripped of control characters.

Adapters, both off unless their input exists:

* Hygiene: a ``<!-- pr-hygiene:start -->`` ... ``<!-- pr-hygiene:end -->``
  block in the PR body (heading ``# PR Hygiene · `<sha>```` and ``- [ ]`` items).
* Gate bot (``--gate-bot`` / ``GATE_BOT``): the bot's status comment, found by
  ``--gate-marker`` (default ``<bot>-gate``) and edited in place, so the newest
  ``updated_at`` wins, never creation order. Logins and repo names ignore case.
* Review feed (``--gate-feed-url`` / ``GATE_FEED_URL``): optional Reviewsys v1
  snapshot. ``watch`` enriches emitted events only, sharing one fetch per batch;
  feed-only changes do not wake it. Evidence matches repo/PR/head and includes
  freshness/health; absence is unknown. See git-and-github/references/reviewsys.md.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional

from pr_watch_events import EventStreams
from review_feed import (
    Observation,
    SnapshotClient,
    combined_state,
    comment_commit,
    comment_observation,
    feed_observation,
    parse_ts,
)

EXIT_IDLE, EXIT_FAIL, EXIT_REVIEWING = 0, 2, 3
ONESHOT_FAILED_READS = 5
DEFAULT_BUSY = "Review in progress"
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

HYGIENE_RE = re.compile(r"pr-hygiene:start(.*?)pr-hygiene:end", re.S)
HYGIENE_SHA_RE = re.compile(r"^# PR Hygiene · `([0-9a-f]+)`")
THREADS_QUERY = (
    "query($o:String!,$r:String!,$n:Int!,$c:String){repository(owner:$o,name:$r){"
    "pullRequest(number:$n){url body headRefOid isDraft state reviewDecision "
    "reviews(last:100){nodes{id state body}} "
    "reviewThreads(first:100,after:$c){pageInfo{hasNextPage endCursor} "
    "nodes{id isResolved path line comments(first:1){nodes{author{login}}}}}}}}"
)
MAX_THREAD_PAGES = 20
SNAPSHOT_FIELDS = (
    "title headRefName baseRefName mergeStateStatus mergeable isCrossRepository "
    "baseRepository{defaultBranchRef{name}} "
)
STACK_FIELDS = "stack{number size} stackEntry{position} "
SNAPSHOT_QUERY = THREADS_QUERY.replace("url body ", "url body " + SNAPSHOT_FIELDS)
SNAPSHOT_QUERY_STACK = SNAPSHOT_QUERY.replace("url body ", "url body " + STACK_FIELDS)
SNAPSHOT_LIST_MAX = 6
CONTROL_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"
    r"|[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060\u2066-\u2069\ufeff]"
)

# (returncode, stdout, stderr)
Runner = Callable[[list], "tuple[int, str, str]"]
Fetcher = Callable[[str], Optional[str]]


def run_gh(args: list) -> tuple[int, str, str]:
    try:
        p = subprocess.run(
            ["gh", *args], capture_output=True, text=True, timeout=60, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)
    return p.returncode, p.stdout, p.stderr


def run_git(args: list) -> tuple[int, str, str]:
    try:
        p = subprocess.run(
            ["git", *args], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)
    return p.returncode, p.stdout, p.stderr


fetch_url = SnapshotClient()


def clean(text: str) -> str:
    """Untrusted GitHub text on one line: no ANSI, control, bidi, separator or zero-width."""
    text = CONTROL_RE.sub("", text.replace("\t", " ").replace("\n", " "))
    return text.replace("\r", "")


def first_line(err: str) -> str:
    return (err.strip().splitlines() or ["no output"])[0][:200]


def seconds(s: str) -> float:
    try:
        v = float(s)
    except ValueError:
        v = -1.0
    if not v >= 0:
        raise argparse.ArgumentTypeError(f"not a number of seconds: {s!r}")
    return v


def positive_seconds(s: str) -> float:
    v = seconds(s)
    if v == 0:
        raise argparse.ArgumentTypeError("must be more than 0 seconds")
    return v


def parse_http(out: str) -> tuple[int, str, str]:
    """Split ``gh api -i`` output into (status code, ETag, body); code 0 if unparseable."""
    head, _, body = out.replace("\r\n", "\n").partition("\n\n")
    lines = head.split("\n")
    m = re.match(r"HTTP/\S+ (\d{3})", lines[0])
    etag = next(
        (
            ln.split(":", 1)[1].strip()
            for ln in lines[1:]
            if ln.lower().startswith("etag:")
        ),
        "",
    )
    return (int(m.group(1)) if m else 0), etag, body


def regex(s: str) -> str:
    try:
        re.compile(s)
    except re.error as e:
        raise argparse.ArgumentTypeError(f"bad regex {s!r}: {e}") from None
    return s


# --- pure parsers -------------------------------------------------------------


def parse_hygiene(
    body: str, limit: Optional[int] = 420
) -> tuple[Optional[str], Optional[str]]:
    """Return (summary cut to ``limit``, head sha it describes); (None, None) without a block."""
    m = HYGIENE_RE.search(body.replace("\r", ""))
    if not m:
        return None, None
    lines = [
        ln
        for ln in m.group(1).split("\n")
        if ln.startswith("# PR Hygiene") or re.match(r"^ *- \[", ln)
    ]
    sha = None
    if lines and (s := HYGIENE_SHA_RE.match(lines[0])):
        sha = s.group(1)
    text = ";".join(lines) + ";"
    text = re.sub(r" — `/skip-bots`[^;]*", "", text)
    text = re.sub(r"files with no dedicated owner \([^)]*\)", "owner-less files", text)
    return text[:limit], sha


def summarize_pr(pr: dict) -> tuple[str, str]:
    """Return (head sha, 'state=... unresolved=[...]') from the GraphQL PR node."""
    unresolved = []
    for t in pr["reviewThreads"]["nodes"]:
        if t["isResolved"]:
            continue
        nodes = t["comments"]["nodes"]
        login = ((nodes[0].get("author") or {}).get("login") if nodes else None) or "-"
        path = (t.get("path") or "").rsplit("/", 1)[-1]
        unresolved.append(f"{login}@{path}:{t.get('line')}")
    text = (
        f"state={pr['state']} decision={pr.get('reviewDecision') or '-'} "
        f"draft={str(pr['isDraft']).lower()} unresolved=[{','.join(unresolved)}]"
    )
    return pr["headRefOid"], text


def summarize_checks(checks: list, ignore_pending: bool = False) -> str:
    """Non-passing relevant checks; 'green' only once one passed and none is pending."""
    out, seen, passed, ignored = [], set(), False, False
    for c in checks:
        name, bucket = c.get("name") or "", c.get("bucket") or ""
        if not name:
            continue
        if bucket in ("pass", "skipping"):
            passed = passed or bucket == "pass"
            continue
        if ignore_pending and bucket == "pending":
            ignored = True
            continue
        key = f"{name}={bucket}"
        if key not in seen:
            seen.add(key)
            out.append(key)
    if out:
        return " ".join(out)
    return "pending ignored" if ignored else "green" if passed else "none"


def capped(names: list) -> str:
    more = len(names) - SNAPSHOT_LIST_MAX
    shown = ",".join(clean(n) for n in names[:SNAPSHOT_LIST_MAX])
    return f"[{shown}{f' +{more} more' if more > 0 else ''}]"


def snapshot_checks(checks: list) -> str:
    """Failed, pending and cancelled check names plus the passed count."""
    groups: dict[str, list] = {"fail": [], "pending": [], "cancel": []}
    passed = 0
    for c in checks:
        name, bucket = c.get("name") or "", c.get("bucket") or ""
        if bucket == "pass":
            passed += 1
        elif bucket in groups and name and name not in groups[bucket]:
            groups[bucket].append(name)
    parts = [
        f"{label}={capped(groups[b])}"
        for b, label in (
            ("fail", "failed"),
            ("pending", "pending"),
            ("cancel", "cancelled"),
        )
        if groups[b]
    ]
    return "ci: " + " ".join(parts + [f"passed={passed}"])


def snapshot_hygiene(body: str, head: str) -> Optional[str]:
    text, sha = parse_hygiene(body, limit=None)
    if text is None:
        return None
    if sha and not head.startswith(sha):
        return f"hygiene: stale (describes {sha})"
    items = [i.strip() for i in text.split(";") if re.match(r"^ *- \[", i)]
    open_items = [i[6:][:40] for i in items if i.startswith("- [ ]")]
    done = len(items) - len(open_items)
    more = len(open_items) - SNAPSHOT_LIST_MAX
    tail = (
        f"; open: {clean(', '.join(open_items[:SNAPSHOT_LIST_MAX]))}"
        if open_items
        else ""
    )
    tail += f" +{more} more" if more > 0 else ""
    return f"hygiene: {done}/{len(items)} done{tail}"


def snapshot_stack(pr: dict, supported: bool) -> str:
    if not supported:
        return "unknown"
    stack, entry = pr.get("stack"), pr.get("stackEntry") or {}
    if stack:
        return (
            f"native#{stack.get('number')} {entry.get('position')}/{stack.get('size')}"
        )
    default = ((pr.get("baseRepository") or {}).get("defaultBranchRef") or {}).get(
        "name"
    )
    base = pr.get("baseRefName")
    if default and base and base != default:
        return f"manual?(base {clean(base)})"
    return "none"


def local_state(git: Runner, repo: str, branch: str, head: str) -> str:
    """The local branch named like the PR head vs that head; n/a outside the repo."""
    rc, out, _ = git(["remote", "-v"])
    url = re.compile(rf"[:/]{re.escape(repo)}(?:\.git)?/?$", re.I)
    if rc != 0 or not any(
        len(f := ln.split()) > 1 and url.search(f[1]) for ln in out.splitlines()
    ):
        return "n/a"
    rc, out, _ = git(["rev-parse", "--verify", "-q", f"refs/heads/{branch}^{{commit}}"])
    sha = out.strip()
    if rc != 0 or not sha:
        return "none"
    if sha == head:
        return "same"
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        return f"differs({sha[:7]})"
    ahead = git(["merge-base", "--is-ancestor", head, sha])[0]
    behind = git(["merge-base", "--is-ancestor", sha, head])[0]
    rel = (
        "ahead"
        if ahead == 0
        else "behind"
        if behind == 0
        else "diverged"
        if ahead == behind == 1
        else "differs"
    )
    return f"{rel}({sha[:7]})"


def default_repo(run: Runner) -> str:
    """owner/name of the current checkout's GitHub repository; "" when unknown."""
    rc, out, _ = run(
        ["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"]
    )
    return out.strip() if rc == 0 else ""


def same_name(value, name: str) -> bool:
    """GitHub logins and owner/repo names are case-insensitive."""
    return isinstance(value, str) and value.casefold() == name.casefold()


def gate_comment(
    comments: list, bot: str, marker: Optional[str] = None
) -> Optional[tuple[str, str]]:
    """Return (updated_at, first non-blank line) of the bot's newest-edited gate comment.

    Without ``marker`` the default ``<bot>-gate`` matches in any case, like the login.
    """
    best = None
    for c in comments:
        body = c.get("body") or ""
        if marker is None:
            found = f"{bot}-gate".casefold() in body.casefold()
        else:
            found = marker in body
        if not same_name(c.get("login"), bot) or not found:
            continue
        text = re.sub(r"<!--.*?-->", "", body, flags=re.S).replace("\r", "")
        line = next((ln.strip() for ln in text.split("\n") if ln.strip()), "")
        commit = comment_commit(text)
        if commit and comment_commit(line) != commit:
            line += f" (commit {commit})"
        ts = c.get("updated_at") or ""
        if best is None or (parse_ts(ts) or EPOCH) > (parse_ts(best[0]) or EPOCH):
            best = (ts, line)
    return best


# --- GitHub-backed reader -----------------------------------------------------


@dataclass(frozen=True)
class Reading:
    head: str
    text: str
    items: set[tuple[str, ...]]
    resolved_threads: frozenset[str] = frozenset()


class Watcher:
    def __init__(
        self, args: argparse.Namespace, run: Runner = run_gh, fetch: Fetcher = fetch_url
    ) -> None:
        self.a, self.run, self.fetch = args, run, fetch
        self.owner, self.name = args.repo.split("/", 1)
        self.warned: dict = {}
        self.failed: set = set()
        self.etags: dict = {}  # pr -> {endpoint: etag}; "" = endpoint failed
        self.heads: dict = {}
        self.urls: dict[int, str] = {}
        self.gates: dict = {}
        self.gate_updates: dict[int, datetime] = {}
        self.gate_runs: dict[tuple[int, str], str] = {}
        self.gate_states: dict[int, str] = {}

    def warn(self, n: int, msg: str) -> None:
        """Report a failed fetch on stderr, once per PR per outage and error."""
        self.failed.add(n)
        if self.warned.get(n) != msg:
            self.warned[n] = msg
            print(f"pr_watch: PR{n}: {msg}", file=sys.stderr, flush=True)

    def probe(self, n: int) -> bool:
        """Conditional GETs (304 is free); True when an endpoint seen before changed.

        ``issues/{n}``, not ``pulls/{n}``: the latter embeds the repository's
        ``pushed_at``, so a push to any branch would look like a PR change. The
        head comes from the last full reading. A failing endpoint is skipped until
        the PR's next good full reading, so a token without access costs one
        request per full reading, not one per probe.
        """
        base = f"repos/{self.a.repo}"
        eps = [f"{base}/issues/{n}"]
        if n in self.heads:
            eps += [f"{base}/commits/{self.heads[n]}/check-runs?per_page=100"]
            eps += [f"{base}/commits/{self.heads[n]}/status"]
        if self.a.gate_bot:
            eps += [f"{base}/issues/{n}/comments?per_page=100"]
        changed = False
        for ep in eps:
            changed = self._conditional(n, ep) or changed
        return changed

    def _conditional(self, n: int, ep: str) -> bool:
        """True when ``ep`` answers 200 with an ETag other than the one seen last."""
        seen = self.etags.setdefault(n, {})
        if seen.get(ep) == "":
            return False
        cmd = ["api", "-i", ep]
        if seen.get(ep):
            cmd[2:2] = ["-H", f"If-None-Match: {seen[ep]}"]
        code, etag, _ = parse_http(self.run(cmd)[1])
        if code == 304:
            return False
        if code != 200 or not etag:
            seen[ep] = ""
            return False
        changed = ep in seen and seen[ep] != etag
        seen[ep] = etag
        return changed

    def retry_probes(self, n: int) -> None:
        """Forget failed endpoints so the next probe tries them again."""
        seen = self.etags.get(n, {})
        for ep in [ep for ep, etag in seen.items() if etag == ""]:
            del seen[ep]

    def gate(
        self, n: int, feed: bool = True, head: Optional[str] = None
    ) -> Optional[tuple[str, str, Optional[bool]]]:
        """Return source evidence and running/known non-running/unknown; no policy.

        ``head`` skips re-reading the pull request when the caller has it.
        """
        a = self.a
        feed_url = feed and getattr(a, "gate_feed_url", None)
        rc, out, err = self.run(
            [
                "api",
                f"repos/{a.repo}/issues/{n}/comments",
                "--paginate",
                "--jq",
                ".[] | {login: .user.login, updated_at, body}",
            ]
        )
        try:
            comments = [json.loads(ln) for ln in out.split("\n") if ln.strip()]
        except ValueError:
            rc, err = 1, "unparseable comments response"
        if rc != 0:
            self.warn(n, "comments: " + first_line(err))
            return None
        g = gate_comment(comments, a.gate_bot, a.gate_marker or None)
        self.gates[n] = g
        gate_line = f"{g[0]} {g[1]}" if g else "none"
        busy = getattr(a, "gate_busy", DEFAULT_BUSY)
        if not feed:
            return "off", gate_line, None
        if head is None:
            pr = self.pull_request(n)
            if pr is None:
                return None
            head = pr["headRefOid"]
        observation = (
            self.feed_evidence(n, head, self.fetch(feed_url))
            if feed_url
            else Observation("unknown", "off")
        )
        state = combined_state(observation, comment_observation(g, head, busy))
        self.gate_states[n] = state
        running = (
            True
            if state == "running"
            else False
            if state in {"queued", "complete", "failed"}
            else None
        )
        return observation.text() if feed_url else "off", gate_line, running

    def feed_evidence(self, n: int, head: str, raw: Optional[str]) -> Observation:
        return feed_observation(raw, self.a.repo, n, head, max_age=self.a.feed_max_age)

    def enrich(self, n: int, reading: str, raw: Optional[str]) -> str:
        head = self.heads.get(n, "")
        if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head):
            head = ""
        observed = self.feed_evidence(n, head, raw)
        comment = comment_observation(self.gates.get(n), head, DEFAULT_BUSY)
        detail = observed.text()
        if self.gates.get(n) and comment.state in {"unknown", "obsolete-head"}:
            detail += f" comment={comment.state}"
        if (
            observed.state in {"running", "queued"}
            and comment.state in {"running", "queued", "complete", "failed"}
            and observed.state != comment.state
        ):
            detail += f" conflict=comment-{comment.state} combined=unknown"
        return f"{reading} || review-feed: {detail} head={head or 'unknown'}"

    def pull_request(self, n: int, query: str = THREADS_QUERY) -> Optional[dict]:
        """GraphQL PR node with every review-thread page merged; None on failure."""
        pr, threads, cursor = None, [], None
        for _ in range(MAX_THREAD_PAGES):
            cmd = ["api", "graphql", "-f", f"query={query}"]
            cmd += ["-f", f"o={self.owner}", "-f", f"r={self.name}", "-F", f"n={n}"]
            if cursor:
                cmd += ["-f", f"c={cursor}"]
            rc, out, err = self.run(cmd + ["--jq", ".data.repository.pullRequest"])
            try:
                page = json.loads(out) if rc == 0 else None
            except ValueError:
                page = None
            if not isinstance(page, dict):
                self.warn(n, "pull request: " + first_line(err))
                return None
            pr = pr or page
            conn = page.get("reviewThreads") or {}
            threads += conn.get("nodes") or []
            info = conn.get("pageInfo") or {}
            cursor = info.get("endCursor")
            if not (info.get("hasNextPage") and cursor):
                pr["reviewThreads"] = {"nodes": threads}
                return pr
        self.warn(n, f"pull request: over {MAX_THREAD_PAGES * 100} review threads")
        return None

    def reading(self, n: int) -> Optional[Reading]:
        a = self.a
        pr = self.pull_request(n)
        if pr is None:
            return None
        head, state = summarize_pr(pr)
        if isinstance(pr.get("url"), str):
            self.urls[n] = pr["url"]
        self.heads[n] = head
        hygiene, hsha = parse_hygiene(pr.get("body") or "")
        # The body can still describe the previous head right after a push.
        if hsha and not head.startswith(hsha):
            hygiene = None
        # gh exits non-zero for failing or pending checks too: judge by the output.
        rc, out, err = self.run(
            [
                "pr",
                "checks",
                str(n),
                "--repo",
                a.repo,
                "--json",
                "name,bucket,workflow,link,startedAt",
            ]
        )
        try:
            checks = json.loads(out)
        except ValueError:
            if "no checks reported" not in err:
                self.warn(n, "checks: " + first_line(err))
                return None
            checks = []
        if a.checks:
            checks = [c for c in checks if re.search(a.checks, c.get("name") or "")]
        parts = [state, "ci: " + summarize_checks(checks, a.ignore_pending)]
        items = {
            ("thread", t["id"])
            for t in pr["reviewThreads"]["nodes"]
            if not t["isResolved"] and t.get("id")
        }
        items.update(
            ("review", r["id"])
            for r in (pr.get("reviews") or {}).get("nodes", [])
            if r["state"] in {"APPROVED", "CHANGES_REQUESTED"}
            # GitHub represents standalone thread replies as empty-body reviews.
            or (r["state"] == "COMMENTED" and (r.get("body") or "").strip())
        )
        items.update(
            (
                "check",
                head,
                c["name"],
                c.get("workflow") or "",
                c.get("link") or "",
                c.get("startedAt") or "",
            )
            for c in checks
            if c.get("name") and c.get("bucket") == "fail"
        )
        if hygiene:
            if a.ignore_pending:
                hygiene = re.sub(
                    r"^# PR Hygiene · `[0-9a-f]+`;", "# PR Hygiene;", hygiene
                )
                hygiene = re.sub(
                    r" *- \[[ x]\] Build (running|green)[^;]*;", "", hygiene
                )
            parts.append("hygiene: " + hygiene)
        if a.gate_bot:
            g = self.gate(n, feed=False)
            if g is None:
                return None
            line = g[1].split(" ", 1)[1] if " " in g[1] else g[1]
            line = line.split(" (commit")[0].split(" · ")[0]
            gate = self.gates[n]
            updated = parse_ts(gate[0]) if gate else None
            # Deleting the latest status comment can expose an older verdict.
            if updated and updated >= self.gate_updates.get(n, EPOCH):
                self.gate_updates[n] = updated
                gate_state = comment_observation(gate, head, DEFAULT_BUSY).state
                run_key = (n, head)
                if gate_state in {"queued", "running"}:
                    self.gate_runs[run_key] = updated.isoformat()
                elif gate_state in {"complete", "failed"}:
                    items.add(("gate", head, self.gate_runs.get(run_key, ""), line))
            line = line[:70]
            if a.ignore_pending and re.search(a.gate_pending, line):
                line = "review pending"
            parts.append("gate: " + line)
        resolved_threads = frozenset(
            t["id"]
            for t in pr["reviewThreads"]["nodes"]
            if t["isResolved"] and t.get("id")
        )
        return Reading(head, " || ".join(parts), items, resolved_threads)

    def snapshot(self, n: int, git: Optional[Runner] = None) -> tuple[list, bool]:
        """One-shot state of PR ``n`` as lines, and whether every field is known."""
        unknown = []
        pr = self.pull_request(n, SNAPSHOT_QUERY_STACK)
        stack_ok = pr is not None
        if pr is None and "'stack'" in self.warned.get(n, ""):
            pr = self.pull_request(n, SNAPSHOT_QUERY)
        if pr is None:
            return [
                f"PR{n} unknown: {self.warned.get(n, 'pull request failed')}"
            ], False
        head = pr["headRefOid"]
        local = (
            "n/a(fork)"
            if pr.get("isCrossRepository")
            else local_state(
                git or run_git, self.a.repo, pr.get("headRefName") or "", head
            )
        )
        draft = " draft" if pr.get("isDraft") else ""
        title = clean(pr.get("title") or "")[:70]
        base = clean(pr.get("baseRefName") or "-")
        lines = [
            f"PR{n} {pr['state']}{draft} head={head[:7]} local={local} base={base} "
            f'"{title}"'
        ]
        merge = pr.get("mergeStateStatus") or "UNKNOWN"
        if pr["state"] != "OPEN":
            merge = "-"
        elif merge == "UNKNOWN":
            unknown.append("merge")
        conflicts = " conflicts" if pr.get("mergeable") == "CONFLICTING" else ""
        stack = snapshot_stack(pr, stack_ok)
        if stack == "unknown":
            unknown.append("stack")
        lines.append(
            f"merge={merge}{conflicts} decision={pr.get('reviewDecision') or '-'} "
            f"stack={stack}"
        )
        # gh exits non-zero for failing or pending checks too: judge by the output.
        rc, out, err = self.run(
            ["pr", "checks", str(n), "--repo", self.a.repo, "--json", "name,bucket"]
        )
        try:
            checks = json.loads(out)
        except ValueError:
            checks = None
        if checks:
            lines.append(snapshot_checks(checks))
        else:
            unknown.append("ci")
            none = checks == [] or "no checks reported" in err
            lines.append(
                "ci: none reported" if none else f"ci: unknown ({first_line(err)})"
            )
        authors: dict[str, int] = {}
        for t in pr["reviewThreads"]["nodes"]:
            if not t["isResolved"]:
                nodes = t["comments"]["nodes"]
                login = (nodes[0].get("author") or {}).get("login") if nodes else None
                authors[login or "-"] = authors.get(login or "-", 0) + 1
        by = ", ".join(f"{clean(k)} {v}" for k, v in authors.items())
        lines.append(
            f"threads: {sum(authors.values())} unresolved" + (f" ({by})" if by else "")
        )
        hygiene = snapshot_hygiene(pr.get("body") or "", head)
        if hygiene:
            lines.append(hygiene)
        if self.a.gate_bot:
            g = self.gate(n, head=head)
            if g is None:
                unknown.append("gate")
                lines.append(f"gate: unknown ({self.warned.get(n, 'fetch failed')})")
            else:
                feed, line, running = g
                state = self.gate_states.get(n, "unknown")
                if running is None:
                    unknown.append("gate")
                text = f"gate: {state} — {clean(line)[:90]}"
                lines.append(
                    text + (f" || feed: {clean(feed)}" if feed != "off" else "")
                )
        # Checks follow the live head: a push since the GraphQL read mixes two heads.
        rc, out, err = self.run(
            ["pr", "view", str(n), "--repo", self.a.repo, "--json", "headRefOid"]
            + ["--jq", ".headRefOid"]
        )
        if rc != 0 or not re.fullmatch(r"[0-9a-f]{40}", out.strip()):
            unknown.append("head")
            lines.append(f"head: unknown ({first_line(err)})")
        elif out.strip() != head:
            unknown.append("head")
            lines.append(f"head: moved to {out.strip()[:7]} during read; rerun")
        if unknown:
            lines.append("unknown: " + ", ".join(unknown))
        return lines, not unknown


def watch(
    w: Watcher,
    prs: list,
    out=sys.stdout,
    sleep: Callable[[float], None] = time.sleep,
    max_passes: int = 0,
    streams: EventStreams | None = None,
) -> int:
    """Read on stream wakeups and on a polling schedule independent of them."""
    interval, step = w.a.interval, w.a.probe_interval
    if not 0 < step < interval:
        step = interval
    per_full = max(1, int(interval // step)) if step else 1
    last_head: dict[int, str] = {}
    seen: dict[int, set[tuple[str, ...]]] = {}
    prs = list(dict.fromkeys(prs))
    last_poll: dict[int, int] = {}
    tick = 0
    poll_at = 0.0
    pending: set[int] = set()
    ready: set[int] = set()
    fails = dict.fromkeys(prs, 0)
    passes = 0
    while True:
        polling = streams is None or time.monotonic() >= poll_at
        changed = False
        feed_read, feed_raw = False, None
        for n in prs:
            due = False
            if polling:
                scale = 2 if n in ready else 1
                due = n not in last_poll or tick - last_poll[n] >= per_full * scale
                if step < interval and (due or tick % scale == 0):
                    due = w.probe(n) or due  # refresh the baseline before a due read
                if due:
                    last_poll[n] = tick
            if not due and n not in pending:
                continue
            w.failed.discard(n)
            try:
                cur = w.reading(n)
            except Exception as e:  # malformed response: a failed reading
                w.warn(n, f"{type(e).__name__}: {e}")
                cur = None
            if n in w.failed:
                fails[n] += 1
            else:
                fails[n] = 0
                w.warned.pop(n, None)
                w.retry_probes(n)
            if cur is None:
                continue
            first = n not in last_head
            observed = seen.setdefault(n, set())
            new = cur.head != last_head.get(n) or bool(cur.items - observed)
            last_head[n] = cur.head
            observed.update(cur.items)
            observed.update(("thread", thread_id) for thread_id in cur.resolved_threads)
            if new and (not first or not w.a.quiet_init):
                event = cur.text
                if w.a.gate_feed_url:
                    try:
                        if not feed_read:
                            feed_read = True
                            feed_raw = w.fetch(w.a.gate_feed_url)
                        event = w.enrich(n, event, feed_raw)
                    except Exception as error:
                        event += f" || review-feed: unknown enrichment-{type(error).__name__}"
                print(f"PR{n} {event}", file=out, flush=True)
                changed = True
        passes += 1
        if w.a.oneshot and min(fails.values()) >= ONESHOT_FAILED_READS:
            print(
                f"pr_watch: every fetch failed {ONESHOT_FAILED_READS} times in a row; giving up",
                file=sys.stderr,
                flush=True,
            )
            return EXIT_FAIL
        if (w.a.oneshot and changed) or (max_passes and passes >= max_passes):
            return 0
        if streams is not None:
            for n in prs:
                if n in w.urls:
                    streams.start(n, w.urls[n])
        if polling:
            tick += 1
            poll_at = time.monotonic() + step
        if streams is None:
            sleep(step)
        else:
            pending, ready = streams.wait(max(0, poll_at - time.monotonic()))


def parse_args(argv: list) -> argparse.Namespace:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--repo",
        default=os.environ.get("REPO"),
        help="owner/name; default: the current checkout's repository",
    )
    common.add_argument(
        "--gate-bot",
        default=os.environ.get("GATE_BOT"),
        help="login of the bot whose gate comment to read; unset: no gate",
    )
    common.add_argument(
        "--gate-marker",
        default=os.environ.get("GATE_MARKER"),
        help="text identifying the gate comment; default: <bot>-gate",
    )
    common.add_argument(
        "--gate-feed-url",
        default=os.environ.get("GATE_FEED_URL"),
        help="optional Reviewsys snapshot URL; watch reads it only for emitted events",
    )
    common.add_argument(
        "--feed-max-age",
        type=positive_seconds,
        default=900,
        help="maximum snapshot/ingest age in seconds (default 900)",
    )
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("watch", parents=[common], help="print new PR events")
    w.add_argument("prs", nargs="+", type=int)
    w.add_argument(
        "--checks", type=regex, help="regex of check names to watch; default: all"
    )
    w.add_argument(
        "--ignore-pending",
        action="store_true",
        help="omit pending checks and build progress, and group pending reviews in output",
    )
    w.add_argument(
        "--gate-pending",
        type=regex,
        default=r"Review (not started|in progress)",
        help="regex: gate line that --ignore-pending reads as pending",
    )
    w.add_argument(
        "--quiet-init",
        action="store_true",
        help="record the first reading without printing it",
    )
    w.add_argument(
        "--oneshot",
        action="store_true",
        help="exit after the first pass that printed an event",
    )
    w.add_argument(
        "--interval",
        type=positive_seconds,
        default=os.environ.get("PR_WATCH_INTERVAL", "120"),
        help="seconds between full readings (env PR_WATCH_INTERVAL; default 120)",
    )
    w.add_argument(
        "--probe-interval",
        type=seconds,
        default=os.environ.get("PR_WATCH_PROBE_INTERVAL", "30"),
        help="seconds between free conditional probes; 0 or >= --interval disables "
        "them (env PR_WATCH_PROBE_INTERVAL; default 30)",
    )
    w.add_argument(
        "--no-events",
        action="store_true",
        help="use polling alone, without GitHub Event Streams",
    )
    s = sub.add_parser("snapshot", parents=[common], help="print current PR state once")
    s.add_argument("prs", nargs="+", type=int)
    g = sub.add_parser("gate", parents=[common], help="is the gate bot reviewing now")
    g.add_argument("pr", type=int)
    g.add_argument(
        "--gate-busy",
        type=regex,
        default=DEFAULT_BUSY,
        help="regex: gate line meaning a review is running",
    )
    return p.parse_args(argv)


def main(
    argv: Optional[list] = None, run: Runner = run_gh, fetch: Fetcher = fetch_url
) -> int:
    a = parse_args(sys.argv[1:] if argv is None else argv)
    a.repo = a.repo or default_repo(run)
    if "/" not in a.repo:
        print(
            "pr_watch: set --repo owner/name or run inside a checkout", file=sys.stderr
        )
        return EXIT_FAIL
    w = Watcher(a, run, fetch)
    if a.cmd == "watch":
        if a.no_events:
            return watch(w, a.prs)
        streams = EventStreams(a.repo)
        previous = signal.signal(signal.SIGTERM, streams.on_sigterm)
        try:
            return watch(w, a.prs, streams=streams)
        finally:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            try:
                streams.close()
            finally:
                signal.signal(signal.SIGTERM, previous)
    if a.cmd == "snapshot":
        complete = True
        for n in dict.fromkeys(a.prs):
            try:
                lines, ok = w.snapshot(n)
            except Exception as e:  # malformed response: never a silent pass
                lines, ok = [f"PR{n} unknown: {type(e).__name__}: {e}"], False
            complete = complete and ok
            print("\n".join(lines), flush=True)
        return 0 if complete else EXIT_FAIL
    if not a.gate_bot:
        print("pr_watch: gate needs --gate-bot or GATE_BOT", file=sys.stderr)
        return EXIT_FAIL
    try:
        g = w.gate(a.pr)
    except Exception as e:  # malformed response: never an implicit "not reviewing"
        print(f"pr_watch: {type(e).__name__}: {e}", file=sys.stderr)
        return EXIT_FAIL
    if g is None:
        return EXIT_FAIL
    print(f"feed: {g[0]}\ngate: {g[1]}")
    if g[2] is None:
        print("state: unknown")
        return EXIT_FAIL
    return EXIT_REVIEWING if g[2] else EXIT_IDLE


if __name__ == "__main__":
    sys.exit(main())
