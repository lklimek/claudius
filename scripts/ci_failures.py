#!/usr/bin/env python3
"""Failed CI jobs of a PR's head or of one workflow run, with a bounded log excerpt.

    ci_failures.py [--repo owner/name] [--lines N] [--max-jobs N] <pr>
    ci_failures.py [--repo owner/name] [--lines N] [--max-jobs N] --run <run-id>

Prints a count line tied to the head SHA, then per failed job its last ``--lines``
non-blank log lines up to the last ``##[error]`` marker (or before job cleanup),
then pending and cancelled names. Logs come from ``gh run view --log-failed`` and
are stripped of timestamps and control characters. Checks outside GitHub Actions
have no log here. Exit codes: 0 all finished and passed, 1 failed or cancelled
(every shown log complete), 3 still pending, 2 incomplete (fetch error, no checks,
a log unavailable, head moved). Precedence: 2, 1, 3 — a known failure is
actionable while other checks still run.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Optional

from pr_watch import Runner, clean, default_repo, first_line, run_gh

EXIT_GREEN, EXIT_FAILED, EXIT_INCOMPLETE, EXIT_PENDING = 0, 1, 2, 3
JOB_LINK_RE = re.compile(r"/actions/runs/(\d+)/job/(\d+)")
TS_RE = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ?")
LINE_MAX = 300
NAMES_MAX = 10
FAIL_CONCLUSIONS = {"failure", "timed_out", "startup_failure", "action_required"}


def excerpt(log: str, lines: int) -> tuple[list, int]:
    """Last ``lines`` non-blank lines ending at the last error marker; and the cut count."""
    text = []
    for raw in log.split("\n"):
        line = clean(TS_RE.sub("", raw.split("\t", 2)[-1])).rstrip()
        if line.startswith("##[endgroup]"):
            continue
        text.append(line.replace("##[group]", "", 1)[:LINE_MAX])
    errors = [i for i, ln in enumerate(text) if "##[error]" in ln]
    if errors:
        end = errors[-1] + 1
    else:
        end = next(
            (i for i, ln in enumerate(text) if ln.startswith("Post job cleanup")),
            len(text),
        )
    kept = [ln for ln in text[:end] if ln.strip()]
    return kept[-lines:], max(0, len(kept) - lines)


def job_bucket(job: dict) -> str:
    if (job.get("status") or "").lower() != "completed":
        return "pending"
    conclusion = (job.get("conclusion") or "").lower()
    if conclusion in FAIL_CONCLUSIONS:
        return "fail"
    if conclusion == "cancelled":
        return "cancel"
    if conclusion == "success":
        return "pass"
    # gh's mapping: neutral skips; stale and anything unknown stay pending.
    return "skipping" if conclusion in {"skipped", "neutral"} else "pending"


def names(rows: list) -> str:
    shown = [clean(r["name"]) for r in rows[:NAMES_MAX]]
    more = len(rows) - NAMES_MAX
    return ", ".join(shown) + (f" +{more} more" if more > 0 else "")


def pr_checks(a, gh: Runner) -> tuple[Optional[str], Optional[list], list]:
    """(header, checks, problems) for the PR head; checks None when unreadable."""
    cmd = ["pr", "view", str(a.pr), "--repo", a.repo, "--json", "headRefOid"]
    cmd += ["--jq", ".headRefOid"]
    rc, out, err = gh(cmd)
    head = out.strip()
    if rc != 0 or not re.fullmatch(r"[0-9a-f]{40}", head):
        return f"PR{a.pr} head: unknown ({first_line(err)})", None, []
    rc, out, err = gh(
        ["pr", "checks", str(a.pr), "--repo", a.repo]
        + ["--json", "name,bucket,link,workflow"]
    )
    header = f"PR{a.pr} head={head[:7]}"
    try:
        checks = json.loads(out)
    except ValueError:
        if "no checks reported" in err:
            return header, None, ["checks: none reported"]
        return header, None, [f"checks: unknown ({first_line(err)})"]
    rc, again, _ = gh(cmd)
    if rc != 0 or again.strip() != head:
        return header, None, ["head moved during read; rerun"]
    if not checks:
        return header, None, ["checks: none reported"]
    return header, checks, []


def run_checks(a, gh: Runner) -> tuple[str, Optional[list], list, Optional[str]]:
    """(header, jobs, problems, workflow bucket); jobs None when unreadable."""
    fields = "headSha,status,conclusion,workflowName,attempt,jobs"
    rc, out, err = gh(["run", "view", str(a.run), "--repo", a.repo, "--json", fields])
    try:
        run = json.loads(out) if rc == 0 else None
    except ValueError:
        run = None
    if not isinstance(run, dict):
        return f"run {a.run}: unknown ({first_line(err)})", None, [], None
    workflow = clean(run.get("workflowName") or "")
    header = (
        f'run {a.run} "{workflow}" attempt {run.get("attempt")} '
        f"head={(run.get('headSha') or '')[:7]} "
        f"{run.get('status')}/{run.get('conclusion') or '-'}"
    )
    checks = [
        {
            "name": j.get("name") or "",
            "bucket": job_bucket(j),
            "link": j.get("url") or "",
            "workflow": workflow,
        }
        for j in run.get("jobs") or []
    ]
    if not checks:
        return header, None, ["jobs: none reported"], None
    return header, checks, [], job_bucket(run)


def run(a: argparse.Namespace, gh: Runner = run_gh) -> int:
    if a.run:
        header, checks, problems, run_bucket = run_checks(a, gh)
    else:
        (header, checks, problems), run_bucket = pr_checks(a, gh), None
    if checks is None:
        print("\n".join([header, *(f"incomplete: {p}" for p in problems)]))
        return EXIT_INCOMPLETE
    by = {
        b: [c for c in checks if c.get("bucket") == b]
        for b in ("fail", "pending", "cancel")
    }
    passed = sum(c.get("bucket") == "pass" for c in checks)
    print(
        f"{header}: {len(by['fail'])} failed, {len(by['pending'])} pending, "
        f"{len(by['cancel'])} cancelled, {passed} passed"
    )
    unavailable = 0
    for c in by["fail"][: a.max_jobs]:
        label = clean(c.get("name") or "")
        workflow = clean(c.get("workflow") or "")
        m = JOB_LINK_RE.search(c.get("link") or "")
        if not m:
            unavailable += 1
            print(
                f"FAIL {label}: external check, no log ({clean(c.get('link') or '-')})"
            )
            continue
        run_id, job_id = m.groups()
        print(
            f"FAIL {workflow + ' / ' if workflow else ''}{label} (run {run_id} job {job_id})"
        )
        rc, out, err = gh(
            ["run", "view", run_id, "--repo", a.repo, "--job", job_id, "--log-failed"]
        )
        lines, cut = excerpt(out, a.lines) if rc == 0 else ([], 0)
        if not lines:
            unavailable += 1
            reason = first_line(err) if rc != 0 else "empty log"
            print(f"  log unavailable: {clean(reason)}")
            continue
        if cut:
            print(f"  … {cut} earlier lines cut (--lines {a.lines})")
        print("\n".join("  " + ln for ln in lines))
    rest = by["fail"][a.max_jobs :]
    if rest:
        print(f"{len(rest)} more failed jobs without log (--max-jobs): {names(rest)}")
    if by["pending"]:
        print(f"pending: {names(by['pending'])}")
    if by["cancel"]:
        print(f"cancelled: {names(by['cancel'])}")
    if unavailable:
        print(
            f"incomplete: {unavailable} log{'s' if unavailable > 1 else ''} unavailable"
        )
        return EXIT_INCOMPLETE
    if by["fail"] or by["cancel"] or run_bucket in {"fail", "cancel"}:
        return EXIT_FAILED
    return EXIT_PENDING if by["pending"] or run_bucket == "pending" else EXIT_GREEN


def positive(s: str) -> int:
    if not s.isdigit() or int(s) < 1:
        raise argparse.ArgumentTypeError(f"not a positive integer: {s!r}")
    return int(s)


def parse_args(argv: list) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument(
        "--repo", help="owner/name; default: the current checkout's repository"
    )
    p.add_argument("--lines", type=positive, default=25, help="log lines per job (25)")
    p.add_argument("--max-jobs", type=positive, default=3, help="jobs with logs (3)")
    p.add_argument("--run", type=positive, help="workflow run id instead of a PR")
    p.add_argument("pr", nargs="?", type=positive)
    a = p.parse_args(argv)
    if (a.pr is None) == (a.run is None):
        p.error("give exactly one of <pr> or --run <id>")
    return a


def main(argv: Optional[list] = None, gh: Runner = run_gh) -> int:
    a = parse_args(sys.argv[1:] if argv is None else argv)
    a.repo = a.repo or default_repo(gh)
    if "/" not in a.repo:
        print(
            "ci_failures: set --repo owner/name or run inside a checkout",
            file=sys.stderr,
        )
        return EXIT_INCOMPLETE
    return run(a, gh)


if __name__ == "__main__":
    sys.exit(main())
