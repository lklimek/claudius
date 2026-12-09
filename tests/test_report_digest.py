"""report_digest.py contract: a short, fail-closed digest of a review report.json."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "report_digest.py"
SHA = "a" * 40
OTHER = "b" * 40


def finding(
    fid, title="Title", likelihood=0.5, impact=0.5, merge_class=None, loc="src/x.py:1-2"
):
    f = {
        "id": fid,
        "title": title,
        "location": loc,
        "description": "d",
        "recommendation": "r",
        "likelihood": likelihood,
        "impact": impact,
        "relevance": 1.0,
    }
    if merge_class:
        f["merge_class"] = merge_class
        if merge_class == "blocking":
            f["intent_basis"] = "G-DATA: loses rows"
    return f


def report(findings=(), commit=SHA, **summary):
    findings = list(findings)
    from_floats = {1: "INFO", 2: "LOW", 3: "MEDIUM", 4: "HIGH", 5: "CRITICAL"}
    counts = dict.fromkeys(from_floats.values(), 0)
    for f in findings:
        mean = (f["likelihood"] + f["impact"]) / 2
        band = (
            5
            if mean >= 0.9
            else 4
            if mean >= 0.7
            else 3
            if mean >= 0.4
            else 2
            if mean >= 0.1
            else 1
        )
        counts[from_floats[band]] += 1
    meta = {"project": "o/r", "date": "2026-12-09", "branch": "feat/x"}
    if commit:
        meta["commit"] = commit
    data = {
        "schema_version": "4.0.0",
        "metadata": meta,
        "executive_summary": {
            "overall_assessment": "Two issues need fixing.",
            "verdict_action": "Request changes",
            "review_coverage": {
                "complete": True,
                "required_reviewers": ["qa"],
                "minimum_whole_pr_providers": 1,
                "completed_reviewers": {"qa": {"provider": "claude", "whole_pr": True}},
            },
        },
        "agent_stats": [{"agent": "qa", "unique": len(findings), "redundant": 0}],
        "summary_statistics": {
            "total_findings": len(findings),
            "severity_counts": counts,
            **summary,
        },
        "findings": [
            {"title": "Code", "category": "code_quality", "findings": findings}
        ]
        if findings
        else [],
    }
    return data


def write(path: Path, data) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    return path


def run(*args, cwd=None):
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, args)],
        capture_output=True,
        text=True,
        cwd=cwd,
        timeout=60,
    )
    return proc.returncode, proc.stdout, proc.stderr


def git_repo(path: Path) -> str:
    path.mkdir()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    for cmd in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "x"]):
        subprocess.run(["git", "-C", str(path), *cmd], check=True, env=env)
    return subprocess.run(
        ["git", "-C", str(path), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_valid_report_digest_names_verdict_counts_findings_and_commit(tmp_path):
    data = report(
        [
            finding("CODE-001", "Loses rows", 0.8, 0.8, "blocking"),
            finding("CODE-002", "Typo", 0.1, 0.1),
        ]
    )
    path = write(tmp_path / "report.json", data)
    code, out, err = run(path, "--head", SHA)
    assert code == 0, err
    assert "Request changes" in out
    assert "HIGH 1" in out and "LOW 1" in out and "total 2" in out
    assert "CODE-001 HIGH blocking src/x.py:1-2 Loses rows" in out
    assert "CODE-002 LOW - src/x.py:1-2 Typo" in out
    assert SHA[:12] in out
    assert "HEAD matches" in out
    assert len(out.splitlines()) <= 20


def test_severity_comes_from_floats_not_a_stale_explicit_label(tmp_path):
    f = finding("CODE-001", likelihood=1.0, impact=1.0)
    f["severity"] = 1
    data = report([f])
    path = write(tmp_path / "report.json", data)
    code, out, err = run(path, "--head", SHA)
    assert "CODE-001 CRITICAL" in out
    assert "CRITICAL 1" in out


def test_blocking_findings_lead_then_severity_and_cut_is_reported(tmp_path):
    findings = [finding(f"CODE-{i:03d}", f"t{i}", 0.5, 0.5) for i in range(1, 9)]
    findings.append(finding("CODE-009", "crit", 1.0, 1.0))
    findings.append(finding("CODE-010", "block", 0.1, 0.1, "blocking"))
    path = write(tmp_path / "report.json", report(findings))
    code, out, _ = run(path, "--head", SHA, "--top", "3")
    rows = [line for line in out.splitlines() if line.startswith("  CODE-")]
    assert [r.split()[0] for r in rows] == ["CODE-010", "CODE-009", "CODE-001"]
    assert "7 more findings not shown" in out
    assert code == 0


def test_directory_picks_newest_report_json(tmp_path):
    old = write(tmp_path / "r1" / "report.json", report([finding("CODE-001", "old")]))
    new = write(tmp_path / "r2" / "report.json", report([finding("CODE-001", "new")]))
    os.utime(old, (1000, 1000))
    os.utime(new, (2000, 2000))
    code, out, err = run(tmp_path, "--head", SHA)
    assert code == 0, err
    assert str(new) in out and "newest of 2" in out
    assert "CODE-001 MEDIUM - src/x.py:1-2 new" in out


def test_directory_without_report_is_not_found(tmp_path):
    code, out, err = run(tmp_path, "--head", SHA)
    assert code == 2 and out == "" and "no report.json" in err


def test_missing_file_is_not_found(tmp_path):
    code, out, err = run(tmp_path / "nope.json", "--head", SHA)
    assert code == 2 and out == ""


def test_unreadable_candidate_is_invalid_not_a_crash(tmp_path, monkeypatch, capsys):
    # e.g. EACCES or a vanished file while find_report stats candidates
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    import report_digest

    def denied(path):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(report_digest, "find_report", denied)
    assert report_digest.main([str(tmp_path), "--head", SHA]) == 1
    out, err = capsys.readouterr()
    assert out == "" and f"INVALID: cannot read {tmp_path}" in err


def test_schema_invalid_report_prints_no_digest(tmp_path):
    data = report([finding("CODE-001")])
    del data["findings"][0]["findings"][0]["recommendation"]
    path = write(tmp_path / "report.json", data)
    code, out, err = run(path, "--head", SHA)
    assert code == 1
    assert out == ""
    assert "recommendation" in err and "INVALID" in err


def test_truncated_json_prints_no_digest(tmp_path):
    text = json.dumps(report([finding("CODE-001")]))
    path = write(tmp_path / "report.json", text[: len(text) // 2])
    code, out, err = run(path, "--head", SHA)
    assert code == 1 and out == "" and "INVALID" in err


def test_producer_section_array_is_rejected(tmp_path):
    path = write(
        tmp_path / "report.json",
        [{"title": "x", "category": "code_quality", "findings": []}],
    )
    code, out, err = run(path, "--head", SHA)
    assert code == 1 and out == ""


def test_stale_commit_is_flagged_first_and_nonzero(tmp_path):
    path = write(tmp_path / "report.json", report([finding("CODE-001")]))
    code, out, _ = run(path, "--head", OTHER)
    assert code == 3
    assert out.splitlines()[0].startswith("WARNING")
    assert "STALE" in out and SHA[:12] in out and OTHER[:12] in out


def test_report_without_commit_cannot_be_matched(tmp_path):
    path = write(tmp_path / "report.json", report([finding("CODE-001")], commit=None))
    code, out, _ = run(path, "--head", SHA)
    assert code == 3 and "names no commit" in out


def test_head_defaults_to_current_git_repo(tmp_path):
    head = git_repo(tmp_path / "repo")
    path = write(tmp_path / "report.json", report([finding("CODE-001")], commit=head))
    code, out, err = run(path, "-C", tmp_path / "repo")
    assert code == 0, out + err
    assert "HEAD matches" in out
    code, out, err = run(path, cwd=tmp_path / "repo")
    assert code == 0, out + err


def test_head_rev_is_resolved_in_the_repo(tmp_path):
    head = git_repo(tmp_path / "repo")
    path = write(tmp_path / "report.json", report([finding("CODE-001")], commit=head))
    code, out, _ = run(path, "-C", tmp_path / "repo", "--head", "HEAD")
    assert code == 0 and "HEAD matches" in out


def test_no_repo_and_no_head_says_not_compared(tmp_path):
    (tmp_path / "plain").mkdir()
    path = write(tmp_path / "report.json", report([finding("CODE-001")]))
    code, out, _ = run(path, "-C", tmp_path / "plain")
    assert code == 3 and "not compared" in out


def test_unresolvable_head_is_an_error(tmp_path):
    git_repo(tmp_path / "repo")
    path = write(tmp_path / "report.json", report([finding("CODE-001")]))
    code, out, err = run(path, "-C", tmp_path / "repo", "--head", "no-such-ref")
    assert code == 2 and out == ""


def test_summary_counts_disagreeing_with_findings_is_partial(tmp_path):
    data = report([finding("CODE-001")])
    data["summary_statistics"]["total_findings"] = 4
    path = write(tmp_path / "report.json", data)
    code, out, _ = run(path, "--head", SHA)
    assert code == 3
    assert out.splitlines()[0].startswith("WARNING") and "summary_statistics" in out


def test_incomplete_coverage_is_flagged(tmp_path):
    data = report([finding("CODE-001")])
    data["executive_summary"]["review_coverage"] = {"complete": False}
    path = write(tmp_path / "report.json", data)
    code, out, _ = run(path, "--head", SHA)
    assert code == 3 and "coverage INCOMPLETE" in out


def test_untrusted_text_is_flattened_and_bounded(tmp_path):
    title = "Bad\x1b[31mred\x1b[0m\nWARNING forged line " + "x" * 400
    data = report([finding("CODE-001", title)])
    data["executive_summary"]["verdict_action"] = "Approve\x07\r\nHEAD matches"
    path = write(tmp_path / "report.json", data)
    code, out, _ = run(path, "--head", SHA)
    assert "\x1b" not in out and "\x07" not in out and "\r" not in out
    assert not any(line.startswith("WARNING forged") for line in out.splitlines())
    assert "Badred" in out
    assert max(len(line) for line in out.splitlines()) <= 240
    assert "truncated" in out


def test_comment_check_report_shows_verdict_counts(tmp_path):
    data = report([])
    data["metadata"]["report_type"] = "comment_check"
    data["summary_statistics"]["verdict_counts"] = {"RESOLVED": 3, "UNRESOLVED": 1}
    path = write(tmp_path / "report.json", data)
    code, out, _ = run(path, "--head", SHA)
    assert code == 0 and "RESOLVED 3" in out and "UNRESOLVED 1" in out


def test_report_fixture_is_schema_valid_baseline(tmp_path):
    """Guard: the builder above produces a report the real validator accepts."""
    path = write(
        tmp_path / "report.json", report([finding("CODE-001", merge_class="blocking")])
    )
    validator = SCRIPT.parent / "validate_report.py"
    proc = subprocess.run(
        [sys.executable, str(validator), str(path)], capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("top", ["0", "-1", "x"])
def test_bad_top_is_a_usage_error(tmp_path, top):
    path = write(tmp_path / "report.json", report([finding("CODE-001")]))
    code, out, _ = run(path, "--head", SHA, "--top", top)
    assert code == 2 and out == ""


@pytest.mark.parametrize(
    "mutate, message",
    [
        (
            lambda d: d["executive_summary"].pop("review_coverage"),
            "coverage not recorded",
        ),
        (
            lambda d: d["executive_summary"]["review_coverage"].pop("complete"),
            "coverage not verified",
        ),
        (
            lambda d: d["executive_summary"]["review_coverage"][
                "required_reviewers"
            ].append("security"),
            "coverage not verified",
        ),
    ],
)
def test_coverage_must_be_affirmatively_complete(tmp_path, mutate, message):
    data = report([finding("CODE-001")])
    mutate(data)
    path = write(tmp_path / "report.json", data)
    code, out, _ = run(path, "--head", SHA)
    assert code == 3
    assert out.splitlines()[0].startswith("WARNING") and message in out


def test_missing_verdict_is_flagged(tmp_path):
    data = report([finding("CODE-001")])
    del data["executive_summary"]["verdict_action"]
    path = write(tmp_path / "report.json", data)
    code, out, _ = run(path, "--head", SHA)
    assert code == 3 and "states no verdict" in out


def test_help_lists_exit_codes():
    code, out, _ = run("--help")
    assert code == 0 and "Exit codes" in out and "3 " in out


def test_ordering_is_blocking_first_then_severity_only(tmp_path):
    findings = [
        finding("CODE-001", "blocking low", 0.1, 0.1, "blocking"),
        finding("CODE-002", "disputed low", 0.1, 0.1, "disputed"),
        finding("CODE-003", "critical", 1.0, 1.0, "non_blocking"),
    ]
    path = write(tmp_path / "report.json", report(findings))
    code, out, _ = run(path, "--head", SHA, "--top", "2")
    rows = [line.split()[0] for line in out.splitlines() if line.startswith("  CODE-")]
    assert rows == ["CODE-001", "CODE-003"]


def test_blank_verdict_action_falls_back_to_verdict_text(tmp_path):
    data = report([finding("CODE-001")])
    data["executive_summary"]["verdict_action"] = "  \t "
    data["executive_summary"]["verdict_text"] = "Approve"
    path = write(tmp_path / "report.json", data)
    code, out, _ = run(path, "--head", SHA)
    assert code == 0 and "verdict: Approve" in out


def test_blank_verdicts_are_no_verdict(tmp_path):
    data = report([finding("CODE-001")])
    data["executive_summary"]["verdict_action"] = " "
    data["executive_summary"]["verdict_text"] = "\n"
    path = write(tmp_path / "report.json", data)
    code, out, _ = run(path, "--head", SHA)
    assert code == 3 and "states no verdict" in out


def test_blank_head_is_an_error_not_the_default(tmp_path):
    head = git_repo(tmp_path / "repo")
    path = write(tmp_path / "report.json", report([finding("CODE-001")], commit=head))
    code, out, _ = run(path, "-C", tmp_path / "repo", "--head", "")
    assert code == 2 and out == ""
