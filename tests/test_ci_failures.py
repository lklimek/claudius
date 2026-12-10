"""Tests for scripts/ci_failures.py on fake gh responses (no network)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import ci_failures as cf  # noqa: E402

REPO = "lklimek/claudius"
HEAD = "2c22508fce5c2a32ca115156fd56085f4484ea0a"
LINK = "https://github.com/lklimek/claudius/actions/runs/{run}/job/{job}"


def log_line(text, ts="2026-12-01T14:27:47.7977049Z"):
    return f"test\tUNKNOWN STEP\t{ts} {text}"


FAILED_LOG = "\n".join(
    [log_line("##[group]Run python3 -m pytest tests/ -q")]
    + [log_line(f"progress {i}") for i in range(40)]
    + [
        log_line("E       AssertionError: lost sentence"),
        log_line(""),
        log_line("\x1b[31m1 failed\x1b[0m, 2347 passed"),
        log_line("##[error]Process completed with exit code 1."),
        log_line("Post job cleanup."),
        log_line("Cleaning up orphan processes"),
    ]
)


class FakeGh:
    """Answers by command shape; values are (rc, out, err) or lists of them."""

    def __init__(self, **resp):
        self.resp, self.calls = resp, []

    def __call__(self, args):
        self.calls.append(args)
        if args[:2] == ["pr", "view"]:
            key = "head"
        elif args[:2] == ["pr", "checks"]:
            key = "checks"
        elif args[:2] == ["run", "view"] and "--log-failed" in args:
            key = "log:" + args[args.index("--job") + 1]
        elif args[:2] == ["run", "view"]:
            key = "run"
        else:
            raise AssertionError(f"unexpected gh call {args}")
        r = self.resp[key]
        return r.pop(0) if isinstance(r, list) else r


def checks(*rows):
    return (8 if any(r["bucket"] == "fail" for r in rows) else 0, json.dumps(rows), "")


def check(name, bucket, run=None, job=None, workflow="Tests", link=None):
    if link is None:
        link = LINK.format(run=run, job=job) if run else ""
    return {"name": name, "bucket": bucket, "link": link, "workflow": workflow}


def pr_args(*extra):
    return cf.parse_args(["--repo", REPO, *extra, "12"])


def test_excerpt_ends_at_last_error_and_strips_noise():
    lines, cut = cf.excerpt(FAILED_LOG, 4)
    assert lines == [
        "progress 39",
        "E       AssertionError: lost sentence",
        "1 failed, 2347 passed",
        "##[error]Process completed with exit code 1.",
    ]
    assert cut == 40  # 44 non-blank lines up to the error marker


def test_excerpt_without_error_marker_stops_before_cleanup():
    log = "\n".join([log_line("a"), log_line("b"), log_line("Post job cleanup.")])
    assert cf.excerpt(log, 10) == (["a", "b"], 0)


def test_pr_failures_with_logs_exit_1(capsys):
    gh = FakeGh(
        head=(0, HEAD + "\n", ""),
        checks=checks(
            check("test", "fail", 1, 11),
            check("lint", "pass", 1, 12),
            check("docs", "skipping", 1, 13),
        ),
        **{"log:11": (0, FAILED_LOG, "")},
    )
    rc = cf.run(pr_args("--lines", "3"), gh)
    out = capsys.readouterr().out.splitlines()
    assert rc == cf.EXIT_FAILED
    assert out[0] == f"PR12 head={HEAD[:7]}: 1 failed, 0 pending, 0 cancelled, 1 passed"
    assert out[1] == "FAIL Tests / test (run 1 job 11)"
    assert out[2].strip().startswith("… 41 earlier lines cut")
    assert out[-1].strip() == "##[error]Process completed with exit code 1."


def test_pending_without_failures_is_not_green(capsys):
    gh = FakeGh(
        head=(0, HEAD, ""),
        checks=checks(check("test", "pending", 1, 11), check("lint", "pass", 1, 12)),
    )
    rc = cf.run(pr_args(), gh)
    out = capsys.readouterr().out.splitlines()
    assert rc == cf.EXIT_PENDING
    assert out[0].endswith("0 failed, 1 pending, 0 cancelled, 1 passed")
    assert out[1] == "pending: test"


def test_all_green_exit_0(capsys):
    gh = FakeGh(head=(0, HEAD, ""), checks=checks(check("lint", "pass", 1, 12)))
    assert cf.run(pr_args(), gh) == 0


def test_cancelled_is_not_green(capsys):
    gh = FakeGh(head=(0, HEAD, ""), checks=checks(check("e2e", "cancel", 1, 12)))
    assert cf.run(pr_args(), gh) == cf.EXIT_FAILED
    assert "cancelled: e2e" in capsys.readouterr().out


def test_unavailable_log_is_incomplete(capsys):
    gh = FakeGh(
        head=(0, HEAD, ""),
        checks=checks(check("test", "fail", 1, 11)),
        **{"log:11": (1, "", "job 11 is still in progress; logs later")},
    )
    rc = cf.run(pr_args(), gh)
    out = capsys.readouterr().out
    assert rc == cf.EXIT_INCOMPLETE
    assert "log unavailable: job 11 is still in progress" in out
    assert out.splitlines()[-1] == "incomplete: 1 log unavailable"


def test_external_check_has_no_log_and_is_incomplete(capsys):
    link = "https://ci.example.com/build/7"
    gh = FakeGh(head=(0, HEAD, ""), checks=checks(check("ext", "fail", link=link)))
    assert cf.run(pr_args(), gh) == cf.EXIT_INCOMPLETE
    assert f"FAIL ext: external check, no log ({link})" in capsys.readouterr().out


def test_no_checks_reported_is_incomplete(capsys):
    gh = FakeGh(head=(0, HEAD, ""), checks=(1, "", "no checks reported on 'x'"))
    assert cf.run(pr_args(), gh) == cf.EXIT_INCOMPLETE
    assert "checks: none reported" in capsys.readouterr().out


def test_checks_fetch_error_is_incomplete(capsys):
    gh = FakeGh(head=(0, HEAD, ""), checks=(1, "", "HTTP 502"))
    assert cf.run(pr_args(), gh) == cf.EXIT_INCOMPLETE
    assert "checks: unknown (HTTP 502)" in capsys.readouterr().out


def test_head_moved_during_read_is_incomplete(capsys):
    gh = FakeGh(
        head=[(0, HEAD, ""), (0, "f" * 40, "")],
        checks=checks(check("lint", "pass", 1, 12)),
    )
    assert cf.run(pr_args(), gh) == cf.EXIT_INCOMPLETE
    assert "head moved during read" in capsys.readouterr().out


def test_max_jobs_cut_is_named(capsys):
    rows = [check(f"t{i}", "fail", 1, 20 + i) for i in range(3)]
    gh = FakeGh(
        head=(0, HEAD, ""),
        checks=checks(*rows),
        **{f"log:{20 + i}": (0, FAILED_LOG, "") for i in range(3)},
    )
    rc = cf.run(pr_args("--max-jobs", "1"), gh)
    out = capsys.readouterr().out
    assert rc == cf.EXIT_FAILED
    assert "2 more failed jobs without log (--max-jobs): t1, t2" in out
    assert sum("--log-failed" in c for c in gh.calls) == 1


def test_run_mode_uses_job_list(capsys):
    run = {
        "headSha": HEAD,
        "status": "completed",
        "conclusion": "failure",
        "workflowName": "Report Pipeline Tests",
        "attempt": 2,
        "jobs": [
            {
                "databaseId": 11,
                "name": "test",
                "status": "completed",
                "conclusion": "failure",
                "url": LINK.format(run=5, job=11),
            },
            {
                "databaseId": 12,
                "name": "lint",
                "status": "completed",
                "conclusion": "success",
                "url": LINK.format(run=5, job=12),
            },
        ],
    }
    gh = FakeGh(run=(0, json.dumps(run), ""), **{"log:11": (0, FAILED_LOG, "")})
    rc = cf.run(cf.parse_args(["--repo", REPO, "--run", "5"]), gh)
    out = capsys.readouterr().out.splitlines()
    assert rc == cf.EXIT_FAILED
    assert out[0] == (
        f'run 5 "Report Pipeline Tests" attempt 2 head={HEAD[:7]} completed/failure:'
        " 1 failed, 0 pending, 0 cancelled, 1 passed"
    )
    assert out[1] == "FAIL Report Pipeline Tests / test (run 5 job 11)"


def test_run_mode_in_progress_job_is_pending(capsys):
    run = {
        "headSha": HEAD,
        "status": "in_progress",
        "conclusion": "",
        "workflowName": "W",
        "attempt": 1,
        "jobs": [
            {
                "databaseId": 11,
                "name": "t",
                "status": "in_progress",
                "conclusion": "",
                "url": "",
            }
        ],
    }
    gh = FakeGh(run=(0, json.dumps(run), ""))
    assert cf.run(cf.parse_args(["--repo", REPO, "--run", "5"]), gh) == (
        cf.EXIT_PENDING
    )


def test_run_fetch_error_is_incomplete(capsys):
    gh = FakeGh(run=(1, "", "HTTP 404: Not Found"))
    assert cf.run(cf.parse_args(["--repo", REPO, "--run", "5"]), gh) == (
        cf.EXIT_INCOMPLETE
    )
    assert "run 5: unknown (HTTP 404: Not Found)" in capsys.readouterr().out


def test_pr_and_run_are_exclusive():
    with pytest.raises(SystemExit):
        cf.parse_args(["--repo", REPO, "--run", "5", "12"])
    with pytest.raises(SystemExit):
        cf.parse_args(["--repo", REPO])


def test_known_failure_outranks_pending(capsys):
    gh = FakeGh(
        head=(0, HEAD, ""),
        checks=checks(check("test", "fail", 1, 11), check("hygiene", "pending", 1, 12)),
        **{"log:11": (0, FAILED_LOG, "")},
    )
    assert cf.run(pr_args(), gh) == cf.EXIT_FAILED
    assert "pending: hygiene" in capsys.readouterr().out


def test_cancelled_outranks_pending(capsys):
    gh = FakeGh(
        head=(0, HEAD, ""),
        checks=checks(
            check("e2e", "cancel", 1, 11), check("hygiene", "pending", 1, 12)
        ),
    )
    assert cf.run(pr_args(), gh) == cf.EXIT_FAILED


def test_unavailable_log_still_outranks_failure_and_pending(capsys):
    gh = FakeGh(
        head=(0, HEAD, ""),
        checks=checks(check("test", "fail", 1, 11), check("hygiene", "pending", 1, 12)),
        **{"log:11": (1, "", "job 11 is still in progress")},
    )
    assert cf.run(pr_args(), gh) == cf.EXIT_INCOMPLETE


def run_view(status, conclusion, *jobs):
    """A ``gh run view`` answer; jobs are (name, status, conclusion)."""
    rows = [
        {"name": n, "status": s, "conclusion": c, "url": LINK.format(run=5, job=i)}
        for i, (n, s, c) in enumerate(jobs, 11)
    ]
    run = {
        "headSha": HEAD,
        "status": status,
        "conclusion": conclusion,
        "workflowName": "W",
        "attempt": 1,
        "jobs": rows,
    }
    return FakeGh(run=(0, json.dumps(run), ""))


def run_args():
    return cf.parse_args(["--repo", REPO, "--run", "5"])


@pytest.mark.parametrize(
    "conclusion,bucket",
    [
        ("success", "pass"),
        ("stale", "pending"),
        ("neutral", "skipping"),
        ("skipped", "skipping"),
        ("", "pending"),
    ],
)
def test_job_bucket_passes_only_explicit_success(conclusion, bucket):
    job = {"status": "completed", "conclusion": conclusion}
    assert cf.job_bucket(job) == bucket


def test_run_mode_stale_job_is_not_green(capsys):
    gh = run_view("completed", "success", ("t", "completed", "stale"))
    assert cf.run(run_args(), gh) == cf.EXIT_PENDING
    assert ": 0 failed, 1 pending, 0 cancelled, 0 passed" in capsys.readouterr().out


def test_run_mode_in_progress_workflow_with_green_jobs_is_pending(capsys):
    gh = run_view("in_progress", "", ("build", "completed", "success"))
    assert cf.run(run_args(), gh) == cf.EXIT_PENDING
    out = capsys.readouterr().out
    assert "in_progress/-: 0 failed, 0 pending, 0 cancelled, 1 passed" in out


@pytest.mark.parametrize("conclusion", ["cancelled", "failure"])
def test_run_mode_failed_workflow_with_green_jobs_is_not_green(capsys, conclusion):
    gh = run_view("completed", conclusion, ("build", "completed", "success"))
    assert cf.run(run_args(), gh) == cf.EXIT_FAILED
    out = capsys.readouterr().out
    assert f"completed/{conclusion}: 0 failed, 0 pending, 0 cancelled, 1 passed" in out


def test_run_mode_workflow_failure_outranks_pending_job(capsys):
    gh = run_view(
        "completed", "cancelled", ("a", "completed", "success"), ("b", "queued", "")
    )
    assert cf.run(run_args(), gh) == cf.EXIT_FAILED
