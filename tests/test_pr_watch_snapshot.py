"""Tests for ``pr_watch.py snapshot`` on recorded gh responses and temp git repos.

No network: gh is injected; local-checkout checks run against throwaway repos.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
FIX = REPO_ROOT / "tests" / "fixtures" / "pr-watch"
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import pr_watch as pw  # noqa: E402

from test_pr_watch import COMMENTS, FakeGh, no_network  # noqa: E402

BODY = (FIX / "body-hygiene.md").read_text(encoding="utf-8")
PR = json.loads((FIX / "graphql-1167.json").read_text(encoding="utf-8"))
REPO = "dashpay/dash-evo-tool"
HEAD = PR["headRefOid"]


@pytest.fixture(autouse=True)
def _no_env_defaults(monkeypatch):
    for var in ("REPO", "GATE_BOT", "GATE_MARKER", "GATE_FEED_URL"):
        monkeypatch.delenv(var, raising=False)


def snap_pr(**over):
    pr = json.loads(json.dumps(PR))
    pr["reviewThreads"]["nodes"][0].update(isResolved=False, line=42)
    pr.update(
        body=BODY,
        title="fix: send screen",
        headRefName="fix/send",
        baseRefName="main",
        mergeStateStatus="CLEAN",
        mergeable="MERGEABLE",
        isCrossRepository=False,
        baseRepository={"defaultBranchRef": {"name": "main"}},
        stack=None,
        stackEntry=None,
    )
    pr.update(over)
    return pr


CHECKS = [
    {"name": "test", "bucket": "pass"},
    {"name": "clippy", "bucket": "pass"},
    {"name": "lint", "bucket": "fail"},
    {"name": "lint", "bucket": "fail"},
    {"name": "build", "bucket": "pending"},
    {"name": "docs", "bucket": "skipping"},
    {"name": "e2e", "bucket": "cancel"},
]


def fake(
    pr=None,
    checks=(0, json.dumps(CHECKS), ""),
    comments=(0, COMMENTS, ""),
    head=(0, HEAD + "\n", ""),
):
    gql = pr if isinstance(pr, list) else (0, json.dumps(pr or snap_pr()), "")
    return FakeGh(graphql=gql, checks=checks, comments=comments, view=head)


def watcher(*extra, gh=None):
    a = pw.parse_args(["snapshot", "--repo", REPO, *extra, "1167"])
    return pw.Watcher(a, gh or fake(), no_network)


def no_git(args):
    return 128, "", "not a git repository"


def test_snapshot_reports_every_field_in_one_block():
    lines, complete = watcher().snapshot(1167, no_git)
    assert complete
    assert lines[0] == (
        f'PR1167 OPEN head={HEAD[:7]} local=n/a base=main "fix: send screen"'
    )
    assert lines[1] == "merge=CLEAN decision=- stack=none"
    assert lines[2] == "ci: failed=[lint] pending=[build] cancelled=[e2e] passed=2"
    assert lines[3] == "threads: 1 unresolved (thepastaclaw 1)"
    assert lines[4].startswith("hygiene: 2/4 done; open: Self-review")
    assert "owner-less files" in lines[4]
    assert len(lines) == 5  # no gate line without --gate-bot


def test_snapshot_draft_and_conflicts():
    pr = snap_pr(isDraft=True, mergeStateStatus="DIRTY", mergeable="CONFLICTING")
    lines, complete = watcher(gh=fake(pr)).snapshot(1167, no_git)
    assert complete
    assert lines[0].startswith("PR1167 OPEN draft ")
    assert lines[1].startswith("merge=DIRTY conflicts ")


def test_snapshot_closed_pr_ignores_merge_state():
    pr = snap_pr(state="MERGED", mergeStateStatus="UNKNOWN")
    lines, complete = watcher(gh=fake(pr)).snapshot(1167, no_git)
    assert complete and lines[1].startswith("merge=- ")


def test_snapshot_gate_queued_state_named():
    rows = [
        {
            "login": "thepastaclaw",
            "updated_at": "2026-11-05T15:05:50Z",
            "body": "<!-- thepastaclaw-gate v1 -->\n🕓 Queued for automated review"
            f" (commit {HEAD[:8]})",
        }
    ]
    gh = fake(comments=(0, "".join(json.dumps(r) + "\n" for r in rows), ""))
    lines, complete = watcher("--gate-bot", "thepastaclaw", gh=gh).snapshot(
        1167, no_git
    )
    assert complete and lines[-1].startswith("gate: queued — ")


def test_snapshot_merge_state_unknown_is_incomplete():
    pr = snap_pr(mergeStateStatus="UNKNOWN", mergeable="UNKNOWN")
    lines, complete = watcher(gh=fake(pr)).snapshot(1167, no_git)
    assert not complete
    assert lines[1].startswith("merge=UNKNOWN ")
    assert lines[-1] == "unknown: merge"


def test_snapshot_checks_failure_is_unknown_never_green():
    gh = fake(checks=(1, "", "HTTP 502: Bad Gateway"))
    lines, complete = watcher(gh=gh).snapshot(1167, no_git)
    assert not complete
    assert lines[2] == "ci: unknown (HTTP 502: Bad Gateway)"
    assert lines[-1] == "unknown: ci"


def test_snapshot_no_checks_reported_is_unknown():
    gh = fake(checks=(1, "", "no checks reported on the 'fix/send' branch"))
    lines, complete = watcher(gh=gh).snapshot(1167, no_git)
    assert not complete
    assert lines[2] == "ci: none reported"


def test_snapshot_empty_check_list_is_unknown():
    lines, complete = watcher(gh=fake(checks=(0, "[]", ""))).snapshot(1167, no_git)
    assert not complete
    assert lines[2] == "ci: none reported"
    assert lines[-1] == "unknown: ci"


def test_snapshot_head_moved_during_read_is_incomplete():
    gh = fake(head=(0, "f" * 40 + "\n", ""))
    lines, complete = watcher(gh=gh).snapshot(1167, no_git)
    assert not complete
    assert lines[-2] == f"head: moved to {'f' * 7} during read; rerun"
    assert lines[-1] == "unknown: head"


def test_snapshot_head_recheck_failure_is_incomplete():
    gh = fake(head=(1, "", "HTTP 502: Bad Gateway"))
    lines, complete = watcher(gh=gh).snapshot(1167, no_git)
    assert not complete
    assert lines[-2] == "head: unknown (HTTP 502: Bad Gateway)"
    assert lines[-1] == "unknown: head"


def test_snapshot_head_is_rechecked_after_checks():
    gh = fake()
    watcher(gh=gh).snapshot(1167, no_git)
    kinds = [c[1] for c in gh.calls if c[0] == "pr"]
    assert kinds == ["checks", "view"]


def test_snapshot_failing_checks_nonzero_exit_still_read():
    gh = fake(checks=(8, json.dumps([{"name": "lint", "bucket": "fail"}]), ""))
    lines, complete = watcher(gh=gh).snapshot(1167, no_git)
    assert complete and lines[2] == "ci: failed=[lint] passed=0"


def test_snapshot_caps_long_check_lists():
    checks = [{"name": f"job-{i}", "bucket": "fail"} for i in range(9)]
    gh = fake(checks=(0, json.dumps(checks), ""))
    lines, _ = watcher(gh=gh).snapshot(1167, no_git)
    assert lines[2] == (
        "ci: failed=[job-0,job-1,job-2,job-3,job-4,job-5 +3 more] passed=0"
    )


def test_snapshot_stack_native_and_manual():
    pr = snap_pr(stack={"number": 7, "size": 3}, stackEntry={"position": 2})
    lines, _ = watcher(gh=fake(pr)).snapshot(1167, no_git)
    assert lines[1].endswith("stack=native#7 2/3")
    pr = snap_pr(baseRefName="feat/parent")
    lines, complete = watcher(gh=fake(pr)).snapshot(1167, no_git)
    assert complete and lines[1].endswith("stack=manual?(base feat/parent)")


def test_snapshot_retries_without_unsupported_stack_field():
    err = (1, "", "Field 'stack' doesn't exist on type 'PullRequest'")
    gh = fake([err, (0, json.dumps(snap_pr()), "")])
    lines, complete = watcher(gh=gh).snapshot(1167, no_git)
    queries = [c for c in gh.calls if c[:2] == ["api", "graphql"]]
    assert "stack{" in queries[0][3] and "stack{" not in queries[1][3]
    assert lines[1].endswith("stack=unknown")
    assert not complete and lines[-1] == "unknown: stack"


def test_snapshot_pull_request_failure():
    gh = fake([(1, "", "HTTP 502: Bad Gateway")])
    lines, complete = watcher(gh=gh).snapshot(1167, no_git)
    assert not complete
    assert lines == ["PR1167 unknown: pull request: HTTP 502: Bad Gateway"]


def test_snapshot_stale_hygiene_is_named():
    sha = "aaaaaaa" + "0" * 33
    lines, complete = watcher(
        gh=fake(snap_pr(headRefOid=sha), head=(0, sha, ""))
    ).snapshot(1167, no_git)
    assert complete and lines[4] == "hygiene: stale (describes beee9f6)"


def test_snapshot_without_hygiene_block_omits_line():
    lines, _ = watcher(gh=fake(snap_pr(body="plain"))).snapshot(1167, no_git)
    assert not any(ln.startswith("hygiene:") for ln in lines)


def test_snapshot_gate_reuses_the_pull_request_reading():
    gh = fake()
    lines, complete = watcher("--gate-bot", "thepastaclaw", gh=gh).snapshot(
        1167, no_git
    )
    assert sum(c[:2] == ["api", "graphql"] for c in gh.calls) == 1
    assert lines[-1].startswith("gate: complete — ")
    assert "Final review complete" in lines[-1]
    assert complete


def test_snapshot_gate_unknown_is_incomplete():
    gh = fake(comments=(0, "", ""))
    lines, complete = watcher("--gate-bot", "thepastaclaw", gh=gh).snapshot(
        1167, no_git
    )
    assert lines[-2] == "gate: unknown — none"
    assert not complete and lines[-1] == "unknown: gate"


def test_snapshot_gate_fetch_failure_is_incomplete():
    gh = fake(comments=(1, "", "HTTP 500"))
    lines, complete = watcher("--gate-bot", "thepastaclaw", gh=gh).snapshot(
        1167, no_git
    )
    assert lines[-2] == "gate: unknown (comments: HTTP 500)"
    assert not complete


def test_snapshot_strips_control_and_ansi_from_github_text():
    pr = snap_pr(title="evil\x1b[31mred\x1b[0m\x07‮title\nnext")
    lines, _ = watcher(gh=fake(pr)).snapshot(1167, no_git)
    assert lines[0].endswith('"evilredtitle next"')


def test_snapshot_cross_repository_skips_local_check():
    pr = snap_pr(isCrossRepository=True)
    lines, _ = watcher(gh=fake(pr)).snapshot(1167, no_git)
    assert " local=n/a(fork) " in lines[0]


# --- local checkout state against temp git repos ----------------------------------


def git(cwd, *args):
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        env={
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
            "PATH": "/usr/bin:/bin",
        },
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "remote", "add", "origin", f"git@github.com:{REPO}.git")
    git(tmp_path, "commit", "-q", "--allow-empty", "-m", "one")
    first = git(tmp_path, "rev-parse", "HEAD")
    git(tmp_path, "commit", "-q", "--allow-empty", "-m", "two")
    second = git(tmp_path, "rev-parse", "HEAD")
    return tmp_path, first, second


def runner(cwd):
    def run(args):
        p = subprocess.run(
            ["git", "-C", str(cwd), *args], capture_output=True, text=True
        )
        return p.returncode, p.stdout, p.stderr

    return run


def test_local_state_same_ahead_behind_none(repo):
    path, first, second = repo
    git(path, "branch", "fix/send", second)
    run = runner(path)
    assert pw.local_state(run, REPO, "fix/send", second) == "same"
    assert pw.local_state(run, REPO, "fix/send", first) == f"ahead({second[:7]})"
    git(path, "branch", "-f", "fix/send", first)
    assert pw.local_state(run, REPO, "fix/send", second) == f"behind({first[:7]})"
    assert pw.local_state(run, REPO, "other", second) == "none"


def test_local_state_diverged_and_missing_object(repo):
    path, first, second = repo
    git(path, "checkout", "-q", "-b", "fix/send", first)
    git(path, "commit", "-q", "--allow-empty", "-m", "side")
    side = git(path, "rev-parse", "HEAD")
    run = runner(path)
    assert pw.local_state(run, REPO, "fix/send", second) == f"diverged({side[:7]})"
    assert pw.local_state(run, REPO, "fix/send", "f" * 40) == f"differs({side[:7]})"


def test_local_state_other_repository_is_not_applicable(repo):
    path, _, second = repo
    git(path, "branch", "fix/send", second)
    assert pw.local_state(runner(path), "lklimek/claudius", "fix/send", second) == (
        "n/a"
    )


def test_snapshot_main_exit_codes(capsys, monkeypatch):
    monkeypatch.setattr(pw, "run_git", no_git)
    gh = fake()
    rc = pw.main(["snapshot", "--repo", REPO, "1167"], gh, no_network)
    assert rc == 0
    out = capsys.readouterr().out
    assert out.startswith("PR1167 OPEN ")
    pr = snap_pr(mergeStateStatus="UNKNOWN")
    rc = pw.main(["snapshot", "--repo", REPO, "1167"], fake(pr), no_network)
    assert rc == pw.EXIT_FAIL


def test_snapshot_main_one_failing_pr_still_prints_others(capsys, monkeypatch):
    monkeypatch.setattr(pw, "run_git", no_git)
    gh = fake([(0, json.dumps(snap_pr()), ""), (1, "", "HTTP 404")])
    gh.resp["checks"] = [(0, json.dumps(CHECKS), "")]
    rc = pw.main(["snapshot", "--repo", REPO, "1167", "1168"], gh, no_network)
    out = capsys.readouterr().out
    assert rc == pw.EXIT_FAIL
    assert "PR1167 OPEN " in out and "PR1168 unknown: pull request: HTTP 404" in out


def test_snapshot_hygiene_counts_items_past_the_watch_display_cap():
    done = "".join(f"- [x] Approval from owner-{i} of package-{i}\n" for i in range(12))
    late = "- [ ] Approval from late-owner\n- [ ] Approval from last-owner\n"
    body = (
        f"<!-- pr-hygiene:start -->\n# PR Hygiene · `{HEAD[:7]}`\n{done}{late}"
        "<!-- pr-hygiene:end -->"
    )
    assert len(pw.parse_hygiene(body)[0]) == 420  # watch's display cap applies
    lines, _ = watcher(gh=fake(snap_pr(body=body))).snapshot(1167, no_git)
    assert lines[4] == (
        "hygiene: 12/14 done; open: Approval from late-owner, Approval from last-owner"
    )


def test_snapshot_hygiene_caps_listed_open_items():
    items = "".join(f"- [ ] owner-{i}\n" for i in range(9))
    body = (
        f"<!-- pr-hygiene:start -->\n# PR Hygiene · `{HEAD[:7]}`\n{items}"
        "<!-- pr-hygiene:end -->"
    )
    lines, _ = watcher(gh=fake(snap_pr(body=body))).snapshot(1167, no_git)
    assert lines[4] == (
        "hygiene: 0/9 done; open: owner-0, owner-1, owner-2, owner-3, owner-4,"
        " owner-5 +3 more"
    )


@pytest.mark.parametrize("ch", [" ", " ", "​", "‌", "‍", "⁠", "﻿"])
def test_clean_strips_line_separators_and_zero_width(ch):
    assert pw.clean(f"title{ch}ci: passed=9") == "titleci: passed=9"
