#!/usr/bin/env python3
"""Print a short digest of a consolidated review report.json.

Usage:
    report_digest.py <report.json|DIR> [--top N] [--head REV] [-C REPO]

DIR selects the newest report.json beneath it. The reviewed commit is compared
with --head (resolved in REPO), else with REPO's HEAD; REPO defaults to cwd.

Exit codes:
    0  Digest printed; report valid and current: coverage proven complete, verdict
       stated, commit matches HEAD (findings may still block the merge)
    1  Report invalid or unreadable (bad JSON, schema errors); no digest printed
    2  Report not found, unresolvable --head, or usage error
    3  Digest printed with WARNING lines first: stale or unknown commit, coverage
       not proven complete, no verdict, or summary counts disagreeing with findings
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import validate_report  # noqa: E402
from severity_util import (  # noqa: E402
    has_complete_review_coverage,
    MERGE_CLASS_ORDER,
    SEV_LABELS,
    SEV_ORDER,
    effective_severity,
    load_json_strict,
    migrate_legacy_floats,
    sanitize_log_value,
)

ANSI_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|[\x80-\x9f]"
)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
ROW_WIDTH = 200
MAX_ERRORS = 5


class Text:
    """Flattens untrusted report text to one bounded line and remembers cuts."""

    def __init__(self) -> None:
        self.cut: list[str] = []

    def __call__(self, value, limit: int, what: str = "") -> str:
        text = sanitize_log_value(ANSI_RE.sub("", str(value or "")), limit=1 << 20)
        if len(text) <= limit:
            return text
        if what:
            self.cut.append(what)
        return text[: limit - 1] + "…"


def find_report(path: Path) -> tuple[Path, int]:
    if not path.is_dir():
        if not path.is_file():
            raise FileNotFoundError(f"report not found: {path}")
        return path, 0
    reports = [p for p in path.rglob("report.json") if p.is_file()]
    if not reports:
        raise FileNotFoundError(f"no report.json under {path}")
    return max(reports, key=lambda p: p.stat().st_mtime), len(reports)


def git_commit(repo: Path, rev: str) -> str | None:
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "rev-parse",
                "--verify",
                "--quiet",
                "--end-of-options",
                f"{rev}^{{commit}}",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    sha = proc.stdout.strip()
    return sha if proc.returncode == 0 and SHA_RE.match(sha) else None


def positive_int(value: str) -> int:
    if not value.isdigit() or int(value) < 1:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {value!r}")
    return int(value)


def ordered_findings(report: dict) -> list[tuple[int, dict]]:
    rows = [
        (effective_severity(f), f)
        for section in report.get("findings", [])
        for f in section.get("findings", [])
    ]
    rank = {
        mc: i
        for i, mc in enumerate(
            ["blocking", "disputed", "non_blocking", "out_of_scope_follow_up"]
        )
    }
    rows.sort(
        key=lambda r: (rank.get(r[1].get("merge_class"), len(rank)), -r[0], r[1]["id"])
    )
    return rows


def digest(
    report: dict, top: int, head: str | None, head_label: str
) -> tuple[list[str], list[str]]:
    """Return (warnings, lines) for a schema-valid report."""
    text = Text()
    meta = report["metadata"]
    summary = report["executive_summary"]
    stats = report["summary_statistics"]
    rows = ordered_findings(report)
    warnings: list[str] = []

    commit = meta.get("commit")
    if not commit:
        warnings.append("report names no commit; cannot tell whether it reviewed HEAD")
    elif head is None:
        warnings.append(f"HEAD not compared: {head_label} (pass --head REV or -C REPO)")
    elif commit != head:
        warnings.append(
            f"STALE: report reviewed {commit[:12]}, HEAD is {head[:12]} ({head_label})"
        )

    coverage = summary.get("review_coverage")
    if not has_complete_review_coverage(report):
        if coverage is None:
            coverage_state = "coverage not recorded"
        elif coverage.get("complete") is False:
            coverage_state = "coverage INCOMPLETE"
        else:
            coverage_state = (
                "coverage not verified (required reviewer or provider evidence missing)"
            )
        warnings.append(f"review {coverage_state}")
    verdict = summary.get("verdict_action") or summary.get("verdict_text")
    if not verdict:
        warnings.append("report states no verdict")

    counts = dict.fromkeys(SEV_ORDER, 0)
    for sev, _ in rows:
        counts[SEV_LABELS[sev]] += 1
    claimed = {label: stats["severity_counts"].get(label, 0) for label in SEV_ORDER}
    if stats["total_findings"] != len(rows) or claimed != counts:
        warnings.append(
            f"summary_statistics disagree with findings (claims total {stats['total_findings']}, "
            f"{len(rows)} present); counts below are from the findings"
        )

    lines = []
    base = meta.get("base_commit")
    lines.append(
        "reviewed: "
        + text(f"{meta.get('project', '?')} {meta.get('branch', '')}", 80)
        + f" @ {commit[:12] if commit else '?'}"
        + (f" (base {base[:12]})" if base else "")
        + f", {text(meta.get('date'), 10)}"
    )
    if commit and head == commit:
        lines.append(f"HEAD matches {head[:12]} ({head_label})")
    lines.append(
        "verdict: " + (text(verdict, 180, "verdict") if verdict else "not stated")
    )
    lines.append("summary: " + text(summary["overall_assessment"], 220, "summary"))
    if has_complete_review_coverage(report):
        lines.append(
            f"coverage: complete, {len(coverage['required_reviewers'])} required reviewers"
        )
    else:
        lines.append(f"{coverage_state} (see executive_summary)")
    merge = [
        f"{mc} {n}"
        for mc in MERGE_CLASS_ORDER
        if (n := sum(1 for _, f in rows if f.get("merge_class") == mc))
    ]
    lines.append(
        f"findings: total {len(rows)} ("
        + ", ".join(f"{label} {counts[label]}" for label in SEV_ORDER)
        + ")"
        + (f"; {', '.join(merge)}" if merge else "")
    )
    verdicts = stats.get("verdict_counts")
    if verdicts:
        lines.append("comments: " + ", ".join(f"{k} {v}" for k, v in verdicts.items()))
    shown = rows[:top]
    if shown:
        lines.append(
            f"top {len(shown)} of {len(rows)} (blocking first, then severity):"
        )
    for sev, f in shown:
        prefix = (
            f"  {text(f['id'], 20)} {SEV_LABELS[sev]} {text(f.get('merge_class') or '-', 24)} "
            f"{text(f['location'], 70, 'location')}"
        )
        lines.append(
            f"{prefix} {text(f['title'], max(30, ROW_WIDTH - len(prefix) - 1), 'title')}"
        )
    cut = []
    if len(rows) > top:
        cut.append(
            f"{len(rows) - top} more findings not shown (--top {len(rows)} lists all)"
        )
    if text.cut:
        names = sorted(set(text.cut))
        cut.append("truncated: " + ", ".join(f"{text.cut.count(n)} {n}" for n in names))
    if cut:
        lines.append("cut: " + "; ".join(cut))
    return warnings, lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "path", type=Path, help="report.json or a directory holding report.json files"
    )
    parser.add_argument(
        "--top", type=positive_int, default=8, help="findings to list (default 8)"
    )
    parser.add_argument(
        "--head", help="commit/rev the report must match (default: HEAD of -C)"
    )
    parser.add_argument(
        "-C",
        dest="repo",
        type=Path,
        default=Path.cwd(),
        help="git repo for HEAD (default: cwd)",
    )
    args = parser.parse_args(argv)

    try:
        path, siblings = find_report(args.path)
        raw = path.read_text(encoding="utf-8")
        mtime = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).strftime(
            "%Y-%m-%d %H:%M UTC"
        )
    except FileNotFoundError as e:
        print(f"report_digest: {e}", file=sys.stderr)
        return 2
    except (OSError, UnicodeDecodeError) as e:
        print(f"INVALID: cannot read {path}: {e}", file=sys.stderr)
        return 1

    try:
        report = load_json_strict(raw)
    except (ValueError, RecursionError) as e:
        print(f"INVALID: {path} is not complete JSON: {e}", file=sys.stderr)
        return 1
    migrated = bool(isinstance(report, (dict, list)) and migrate_legacy_floats(report))
    schema = load_json_strict(validate_report.DEFAULT_SCHEMA.read_text())
    errors = [
        f"[{'.'.join(map(str, e.absolute_path)) or '(root)'}] {e.message}"
        for e in validate_report.schema_errors(report, schema)
    ]
    if not errors:
        errors = validate_report.comment_assessment_errors(report)
    if errors:
        print(
            f"INVALID: {path}: {len(errors)} schema error(s); no digest",
            file=sys.stderr,
        )
        for error in errors[:MAX_ERRORS]:
            print("  " + sanitize_log_value(error, limit=200), file=sys.stderr)
        if len(errors) > MAX_ERRORS:
            print(
                f"  +{len(errors) - MAX_ERRORS} more (validate_report.py lists all)",
                file=sys.stderr,
            )
        return 1

    if args.head:
        head = (
            args.head if SHA_RE.match(args.head) else git_commit(args.repo, args.head)
        )
        if head is None:
            print(
                f"report_digest: cannot resolve --head {args.head!r} in {args.repo}",
                file=sys.stderr,
            )
            return 2
        head_label = f"--head {sanitize_log_value(args.head, 40)}"
    else:
        head = git_commit(args.repo, "HEAD")
        head_label = (
            f"HEAD of {args.repo}" if head else f"{args.repo} is not a git repository"
        )

    warnings, lines = digest(report, args.top, head, head_label)
    header = (
        f"report: {path}"
        + (f" (newest of {siblings})" if siblings else "")
        + f", {mtime}"
    )
    if migrated:
        header += ", schema-v3 migrated in memory"
    for warning in warnings:
        print(f"WARNING: {warning}")
    print(header)
    print("\n".join(lines))
    return 3 if warnings else 0


if __name__ == "__main__":
    sys.exit(main())
