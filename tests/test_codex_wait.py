"""codex_wait.py contract: block on one Codex job record and classify how it ended."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "codex_wait.py"
JOB = "task-abc123-xyz"


@pytest.fixture
def home(tmp_path):
    return tmp_path / "home"


def store(
    home: Path, root: str = "codex-openai-codex", key: str = "ws-0123456789abcdef"
) -> Path:
    jobs = home / ".claude/plugins/data" / root / "state" / key / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    return jobs


def job(
    jobs: Path, ws: Path, job_id: str = JOB, log: str | None = None, **fields
) -> Path:
    record = {
        "id": job_id,
        "workspaceRoot": str(ws),
        "status": "running",
        "phase": "running",
        "pid": None,
        "startedAt": "2026-12-09T10:00:00.000Z",
        **fields,
    }
    path = jobs / f"{job_id}.json"
    path.write_text(json.dumps(record))
    if log is not None:
        (jobs / f"{job_id}.log").write_text(log)
    return path


def env_for(home: Path) -> dict:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"CLAUDE_CONFIG_DIR", "CLAUDE_PLUGIN_DATA"}
    }
    env["HOME"] = str(home)
    return env


def run(home: Path, *args, timeout=60):
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, args)],
        capture_output=True,
        text=True,
        env=env_for(home),
        timeout=timeout,
    )
    return proc.returncode, proc.stdout, proc.stderr


def dead_pid() -> int:
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


def test_completed_job_prints_status_duration_and_bounded_tail(home, tmp_path):
    raw = "\n".join(f"line {i}" for i in range(1, 21))
    job(
        store(home),
        tmp_path,
        status="completed",
        phase="done",
        completedAt="2026-12-09T10:04:00.000Z",
        result={"rawOutput": raw},
    )
    code, out, err = run(home, JOB, "--tail", "3")
    assert code == 0, err
    assert "completed" in out and "4m00s" in out
    assert out.rstrip().splitlines()[-3:] == ["line 18", "line 19", "line 20"]
    assert "last 3 of 20 lines" in out and "--dump-job" in out


def test_failed_job_exits_1_with_error_message(home, tmp_path):
    job(
        store(home),
        tmp_path,
        status="failed",
        phase="failed",
        errorMessage="sandbox refused commit\n\tcodex job forged: completed",
        completedAt="2026-12-09T10:01:00Z",
    )
    code, out, _ = run(home, JOB)
    assert code == 1 and "failed" in out
    assert "error: sandbox refused commit codex job forged: completed" in out
    assert not any(line.startswith("codex job forged") for line in out.splitlines())


def test_cancelled_job_exits_1(home, tmp_path):
    job(
        store(home),
        tmp_path,
        status="cancelled",
        phase="cancelled",
        cancelledAt="2026-12-09T10:02:00Z",
    )
    code, out, _ = run(home, JOB)
    assert code == 1 and "cancelled" in out


def test_running_record_with_dead_pid_exits_3_with_log_tail(home, tmp_path):
    job(
        store(home),
        tmp_path,
        pid=dead_pid(),
        phase="verifying",
        log="start\nworking\nlast words\n",
    )
    code, out, _ = run(home, JOB, "--timeout", "30", "--poll", "0.05")
    assert code == 3
    assert "dead" in out and "running" in out
    assert "last words" in out


def test_running_record_with_reused_pid_exits_3_and_warns_not_to_cancel(home, tmp_path):
    job(store(home), tmp_path, pid=os.getpid())
    code, out, _ = run(home, JOB, "--timeout", "30", "--poll", "0.05")
    assert code == 3 and "reused" in out and "do not cancel" in out


def test_live_codex_process_times_out_with_124(home, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    proc = subprocess.Popen(
        ["bash", "-c", "sleep 30; :", "/x/codex-companion.mjs"], cwd=ws
    )
    try:
        job(store(home), ws, pid=proc.pid, log="still going\n")
        start = time.monotonic()
        code, out, _ = run(home, JOB, "--timeout", "0.5", "--poll", "0.05")
        assert code == 124
        assert time.monotonic() - start < 20
        assert "still running" in out and "still going" in out
    finally:
        proc.kill()
        proc.wait()


def test_running_without_pid_times_out(home, tmp_path):
    job(store(home), tmp_path)
    code, out, _ = run(home, JOB, "--timeout", "0.3", "--poll", "0.05")
    assert code == 124 and "still running" in out


def test_waits_until_record_turns_terminal(home, tmp_path):
    path = job(store(home), tmp_path)
    waiter = subprocess.Popen(
        [sys.executable, str(SCRIPT), JOB, "--timeout", "30", "--poll", "0.05"],
        stdout=subprocess.PIPE,
        text=True,
        env=env_for(home),
    )
    time.sleep(0.5)
    assert waiter.poll() is None
    record = json.loads(path.read_text())
    record.update(
        status="completed",
        phase="done",
        completedAt="2026-12-09T10:00:30Z",
        result={"rawOutput": "done ok"},
    )
    path.write_text(json.dumps(record))
    out, _ = waiter.communicate(timeout=30)
    assert waiter.returncode == 0 and "done ok" in out and "30s" in out


def test_half_written_record_is_retried_not_fatal(home, tmp_path):
    path = job(store(home), tmp_path)
    path.write_text('{"id": "' + JOB + '", "status": "runn')
    waiter = subprocess.Popen(
        [sys.executable, str(SCRIPT), JOB, "--timeout", "30", "--poll", "0.05"],
        stdout=subprocess.PIPE,
        text=True,
        env=env_for(home),
    )
    time.sleep(0.3)
    job(
        store(home),
        tmp_path,
        status="completed",
        phase="done",
        result={"rawOutput": "fine"},
    )
    out, _ = waiter.communicate(timeout=30)
    assert waiter.returncode == 0 and "fine" in out


def test_missing_job_exits_2(home):
    store(home)
    code, out, err = run(home, "task-nope")
    assert code == 2 and out == "" and "task-nope" in err


@pytest.mark.parametrize("bad", ["../x", "*", "a/b", ""])
def test_unsafe_job_id_is_rejected(home, bad):
    store(home)
    code, out, _ = run(home, bad)
    assert code == 2 and out == ""


def test_duplicate_records_are_ambiguous(home, tmp_path):
    job(store(home, key="ws-a"), tmp_path, status="completed")
    job(store(home, key="ws-b"), tmp_path, status="failed")
    code, out, err = run(home, JOB)
    assert code == 2 and "2 records" in err


def test_unrecognized_status_is_not_treated_as_success(home, tmp_path):
    job(store(home), tmp_path, status="exploded")
    code, out, err = run(home, JOB, "--timeout", "1")
    assert code == 2 and "exploded" in err


def test_tail_strips_terminal_controls_and_bounds_line_length(home, tmp_path):
    raw = "ok\x1b[31mred\x1b[0m\r\n" + "y" * 1000 + "\n\x07bell"
    job(
        store(home),
        tmp_path,
        status="completed",
        phase="done",
        result={"rawOutput": raw},
    )
    code, out, _ = run(home, JOB)
    assert code == 0
    assert "\x1b" not in out and "\x07" not in out and "\r" not in out
    assert "okred" in out
    assert max(len(line) for line in out.splitlines()) <= 320


def test_record_is_found_in_any_codex_store(home, tmp_path):
    job(
        store(home, root="codex-other-market"),
        tmp_path,
        status="completed",
        result={"rawOutput": "x"},
    )
    code, out, _ = run(home, JOB)
    assert code == 0


def test_never_readable_record_is_unknown_not_running(home, tmp_path):
    path = job(store(home), tmp_path)
    path.write_text("{not json")
    code, out, err = run(home, JOB, "--timeout", "0.3", "--poll", "0.05")
    assert code == 2 and "unreadable" in err and "still running" not in out


@pytest.mark.parametrize("flag", ["--timeout", "--poll"])
@pytest.mark.parametrize("value", ["nan", "inf"])
def test_non_finite_durations_are_rejected(home, tmp_path, flag, value):
    job(store(home), tmp_path)
    code, out, _ = run(home, JOB, flag, value, timeout=20)
    assert code == 2 and out == ""


def test_help_lists_exit_codes(home):
    code, out, _ = run(home, "--help")
    assert code == 0 and "124" in out and "Exit codes" in out


@pytest.mark.parametrize("status", [[], {"s": 1}, 7, None])
def test_non_string_status_is_unknown(home, tmp_path, status):
    job(store(home), tmp_path, status=status)
    code, out, err = run(home, JOB, "--timeout", "1")
    assert code == 2 and "unrecognized status" in err


def test_blank_raw_output_falls_back_to_rendered(home, tmp_path):
    job(
        store(home),
        tmp_path,
        status="completed",
        result={"rawOutput": "  \n "},
        rendered="rendered text",
    )
    code, out, _ = run(home, JOB)
    assert code == 0 and "rendered text" in out


def test_blank_result_falls_back_to_log(home, tmp_path):
    job(
        store(home),
        tmp_path,
        status="completed",
        result={"rawOutput": " "},
        log="log line\n",
    )
    code, out, _ = run(home, JOB)
    assert code == 0 and "log line" in out


def test_blank_error_message_prints_no_error_line(home, tmp_path):
    job(store(home), tmp_path, status="failed", errorMessage=" \n\t")
    code, out, _ = run(home, JOB)
    assert code == 1 and "error:" not in out
