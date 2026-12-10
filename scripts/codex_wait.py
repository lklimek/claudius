#!/usr/bin/env python3
"""Block until one codex-companion job ends; print status, duration and a result tail.

Usage:
    codex_wait.py <job-id> [--timeout SECS] [--poll SECS] [--tail N]

Reads the job's own jobs/<job-id>.json in any Codex store (the discovery of
minion-monitoring.py --dump-job), never the `status` text table. A populated
pid is checked on every poll: the record can stay "running" after its process
died.

Exit codes:
    0    completed
    1    failed or cancelled
    2    job not found, ambiguous, record never readable, unknown status, or usage error
    3    record says running/queued but its process is dead (or the pid was reused)
    124  timeout; the job is still running
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import re
import sys
import time
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
MONITOR = PLUGIN_ROOT / "scripts/minion-monitoring.py"
SPEC = importlib.util.spec_from_file_location("claudius_minion_monitoring", MONITOR)
watchdog = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = watchdog
SPEC.loader.exec_module(watchdog)

CONTROL_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|[\x00-\x08\x0b-\x1f\x7f-\x9f]"
)
LINE_WIDTH = 300
LOG_TAIL_BYTES = 64 * 1024


def find_job(job_id: str) -> Path:
    matches = sorted(
        p
        for root in watchdog.codex_state_roots()
        for p in root.glob(f"*/jobs/{job_id}.json")
    )
    if not matches:
        raise LookupError(f"no job {job_id!r} under {watchdog.codex_state_root()}")
    if len(matches) > 1:
        raise LookupError(
            f"job {job_id!r} is ambiguous: {len(matches)} records: "
            + ", ".join(map(str, matches))
        )
    return matches[0]


def read_record(path: Path) -> dict | None:
    """The record, or None while it is half-written or briefly unreadable."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) else None


def duration(record: dict) -> str:
    start = watchdog._parse_timestamp(
        record.get("startedAt") or record.get("createdAt")
    )
    end = watchdog._parse_timestamp(
        record.get("completedAt") or record.get("cancelledAt")
    ) or int(time.time())
    if start is None:
        return "unknown duration"
    secs = max(0, end - start)
    return (
        f"{secs // 3600}h{secs % 3600 // 60:02d}m"
        if secs >= 3600
        else f"{secs // 60}m{secs % 60:02d}s"
    )


def tail(text: str, count: int, source: str, full: str) -> list[str]:
    lines = [CONTROL_RE.sub("", line)[:LINE_WIDTH] for line in text.splitlines()]
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return [f"{source}: empty"]
    shown = lines[-count:]
    return [
        f"{source} tail (last {len(shown)} of {len(lines)} lines; full: {full}):",
        *shown,
    ]


def log_text(path: Path) -> str:
    try:
        with path.with_suffix(".log").open("rb") as log:
            log.seek(0, 2)
            log.seek(max(0, log.tell() - LOG_TAIL_BYTES))
            return log.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def output(record: dict, path: Path, count: int) -> list[str]:
    result = record.get("result") if isinstance(record.get("result"), dict) else {}
    raw = next(
        (
            text
            for text in (result.get("rawOutput"), record.get("rendered"))
            if isinstance(text, str) and text.strip()
        ),
        None,
    )
    error = record.get("errorMessage")
    flat = " ".join(CONTROL_RE.sub("", str(error or "")).split())[:LINE_WIDTH]
    lines = [f"error: {flat}"] if flat else []
    if raw:
        return lines + tail(
            raw, count, "result", f"python3 {MONITOR} --dump-job {path.stem}"
        )
    log = path.with_suffix(".log")
    return lines + tail(log_text(path), count, "log", str(log))


def safe_token(value) -> str:
    text = str(value)
    return text if watchdog.SAFE_FIELD.fullmatch(text) else repr(text)[:60]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("job_id")
    parser.add_argument(
        "--timeout",
        type=float,
        default=110,
        help="seconds (default 110, under the Bash tool's default 120 s timeout)",
    )
    parser.add_argument(
        "--poll", type=float, default=5, help="seconds between checks (default 5)"
    )
    parser.add_argument(
        "--tail", type=int, default=15, help="result/log lines to print (default 15)"
    )
    args = parser.parse_args(argv)
    if not watchdog.SAFE_FIELD.fullmatch(args.job_id) or args.job_id in {".", ".."}:
        parser.error(f"unsafe job id {args.job_id!r}")
    if not (
        math.isfinite(args.timeout)
        and math.isfinite(args.poll)
        and args.timeout >= 0
        and args.poll > 0
        and args.tail >= 1
    ):
        parser.error("--timeout must be finite >= 0, --poll finite > 0, --tail >= 1")

    try:
        path = find_job(args.job_id)
    except (LookupError, OSError) as e:
        print(f"codex_wait: {e}", file=sys.stderr)
        return 2

    deadline = time.monotonic() + args.timeout
    proc = watchdog.ProcInspector()
    record = None
    while True:
        record = read_record(path) or record
        status = record.get("status") if record else None
        head = f"codex job {args.job_id}: {safe_token(status)} (phase {safe_token(record.get('phase') if record else None)})"
        if record and not (
            isinstance(status, str)
            and (
                status in watchdog.ACTIVE_STATUSES
                or status in watchdog.TERMINAL_STATUSES
            )
        ):
            print(
                f"codex_wait: {path} has unrecognized status {status!r}",
                file=sys.stderr,
            )
            return 2
        if status in watchdog.TERMINAL_STATUSES:
            workspace = CONTROL_RE.sub("", str(record.get("workspaceRoot")))
            print(f"{head} after {duration(record)}; workspace {workspace}")
            print("\n".join(output(record, path, args.tail)))
            return 0 if status == "completed" else 1
        if record and record.get("pid") is not None:
            workspace = Path(str(record.get("workspaceRoot") or "/nonexistent"))
            runtime = proc.launcher(record.get("pid"), workspace)
            if runtime in {"dead", "reused"}:
                again = read_record(path)
                if again and again.get("status") != status:
                    record = again
                    continue
                pid = safe_token(record.get("pid"))
                advice = (
                    "cancel from its --cwd before resuming (codex-sandbox-and-recovery.md § Harness Kills)"
                    if runtime == "dead"
                    else "inspect, do not cancel: cancel signals the recorded process group"
                )
                print(
                    f"{head} but pid {pid} is {runtime} after {duration(record)}; {advice}"
                )
                print("\n".join(output(record, path, args.tail)))
                return 3
        if time.monotonic() >= deadline:
            if record is None:
                print(
                    f"codex_wait: {path} stayed unreadable for {args.timeout:g}s; state unknown",
                    file=sys.stderr,
                )
                return 2
            print(
                f"{head}: still running after the {args.timeout:g}s wait; job age {duration(record)}"
            )
            print("\n".join(output(record, path, args.tail)))
            return 124
        time.sleep(min(args.poll, max(0.0, deadline - time.monotonic())))


if __name__ == "__main__":
    sys.exit(main())
