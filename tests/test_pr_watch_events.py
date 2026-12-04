"""Drive the watcher CLI with a fake gh executable and no network."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

WATCH = Path(__file__).resolve().parents[1] / "scripts" / "pr_watch.py"
EVENT = "com.github.pull_request.review.submitted.v1"

INTERRUPT_SPAWN = """
import os
import signal
import subprocess
import sys
from pathlib import Path

watch = Path(sys.argv.pop(1))
sys.path.insert(0, str(watch.parent))
from pr_watch import main

original_popen = subprocess.Popen

def interrupt_listener(args, *positional, **kwargs):
    child = original_popen(args, *positional, **kwargs)
    if args[:3] == ["gh", "event", "listen"]:
        (Path(os.environ["FAKE_PATH"]) / "spawned").write_text(str(child.pid))
        signal.raise_signal(signal.SIGTERM)
    return child

subprocess.Popen = interrupt_listener
sys.exit(main())
"""

FAKE_GH = r"""
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
mode = os.environ["FAKE_MODE"]
root = Path(os.environ["FAKE_PATH"])
reads = root / "reads"
review = root / "review"

def read_count():
    return len(reads.read_text().splitlines()) if reads.exists() else 0

def wait_for_reads(count):
    deadline = time.monotonic() + 5
    while read_count() < count:
        if time.monotonic() >= deadline:
            raise TimeoutError("watcher did not read")
        time.sleep(0.01)

def event():
    print(EVENT, flush=True)

if args[:2] == ["event", "listen"]:
    with (root / "listeners").open("a") as log:
        print(os.getpid(), file=log)
    assert args[args.index("--jq") + 1] == ".type"
    (root / "listen-args").write_text(json.dumps(args))
    if mode == "startup-interrupted":
        time.sleep(60)
        sys.exit()
    if mode == "forbidden":
        sys.exit("HTTP 403: Event subscriptions are not enabled for this account")
    if mode == "unsupported":
        sys.exit('unknown command "event" for "gh"')
    if mode == "limit":
        sys.exit("HTTP 422: Subscription limit exceeded")
    print("Listening for events.", file=sys.stderr, flush=True)
    wait_for_reads(2)
    if mode in {"death", "disconnect", "expired"}:
        if mode == "death":
            sys.exit(8)
        if mode == "expired":
            print("Subscription expired, creating it again.", file=sys.stderr, flush=True)
        else:
            print("Event stream closed, reconnecting.", file=sys.stderr, flush=True)
    if mode == "duplicate":
        event()
        wait_for_reads(3)
        event()
        wait_for_reads(4)
    if mode in {"wake", "duplicate"}:
        review.touch()
        event()
    time.sleep(60)
elif args[:2] == ["api", "graphql"]:
    with reads.open("a") as log:
        print(time.monotonic(), file=log)
    fallback = mode in {"forbidden", "limit", "unsupported", "opt-out", "enterprise"}
    if review.exists() or fallback and read_count() >= 3 or (
        mode == "healthy" and read_count() >= 4
    ) or (
        mode in {"death", "disconnect", "expired"} and read_count() >= 5
    ):
        reviews = [{"id": "review-id", "state": "APPROVED", "body": ""}]
    else:
        reviews = []
    host = "enterprise.example" if mode == "enterprise" else "github.com"
    print(json.dumps({
        "url": f"https://{host}/example/demo/pull/42",
        "headRefOid": "a" * 40,
        "state": "OPEN",
        "isDraft": False,
        "reviewDecision": "APPROVED" if reviews else None,
        "reviewThreads": {"nodes": []},
        "reviews": {"nodes": reviews},
        "body": "",
    }))
elif args[:2] == ["pr", "checks"]:
    print("[]")
else:
    sys.exit(f"unexpected gh arguments: {args}")
"""


@pytest.fixture
def fake_watch(tmp_path, monkeypatch):
    gh = tmp_path / "gh"
    gh.write_text(f"#!{sys.executable}\nEVENT = {EVENT!r}\n{FAKE_GH}")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("FAKE_PATH", str(tmp_path))
    for name in ("GATE_BOT", "GATE_FEED_URL", "GATE_MARKER"):
        monkeypatch.delenv(name, raising=False)

    def launch(mode, interval, *options, oneshot=True):
        monkeypatch.setenv("FAKE_MODE", mode)
        args = [
            sys.executable,
            str(WATCH),
            "watch",
            "--repo",
            "example/demo",
            "--quiet-init",
            "--interval",
            interval,
            "--probe-interval",
            "0",
            *options,
            "42",
        ]
        if oneshot:
            args.append("--oneshot")
        if mode == "startup-interrupted":
            args[1:1] = ["-c", INTERRUPT_SPAWN]
        return subprocess.Popen(
            args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )

    return launch


def wait(proc, timeout=7):
    try:
        return proc.communicate(timeout=timeout)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.communicate(timeout=3)


@pytest.mark.parametrize(("mode", "read_count"), [("wake", 3), ("duplicate", 5)])
def test_stream_reads_on_wake_and_never_emits_a_duplicate(
    fake_watch, tmp_path, mode, read_count
):
    with fake_watch(mode, "30", "42") as proc:
        stdout, stderr = wait(proc)
        assert proc.returncode == 0, stderr
    assert len(stdout.splitlines()) == 1
    assert "decision=APPROVED" in stdout
    assert len((tmp_path / "reads").read_text().splitlines()) == read_count
    cmd = json.loads((tmp_path / "listen-args").read_text())
    assert cmd[:2] == ["event", "listen"]
    assert cmd[cmd.index("--resource") + 1] == "https://github.com/example/demo/pull/42"
    assert EVENT in cmd[cmd.index("--event") + 1]
    pids = (tmp_path / "listeners").read_text().splitlines()
    assert len(pids) == 1
    with pytest.raises(ProcessLookupError):
        os.kill(int(pids[0]), 0)


@pytest.mark.parametrize(
    "mode", ["forbidden", "unsupported", "limit", "death", "disconnect", "expired"]
)
def test_stream_failure_falls_back_to_polling(fake_watch, tmp_path, mode):
    with fake_watch(mode, "0.35") as proc:
        stdout, stderr = wait(proc)
        assert proc.returncode == 0, stderr
    assert (tmp_path / "listeners").is_file()
    assert "decision=APPROVED" in stdout
    reads = [float(line) for line in (tmp_path / "reads").read_text().splitlines()]
    assert reads[-1] - reads[-2] < 0.65


@pytest.mark.parametrize("mode", ["opt-out", "enterprise"])
def test_poll_only_never_starts_listener(fake_watch, tmp_path, mode):
    options = ["--no-events"] if mode == "opt-out" else []
    with fake_watch(mode, "0.10", *options) as proc:
        stdout, stderr = wait(proc)
        assert proc.returncode == 0, stderr
    assert "decision=APPROVED" in stdout
    assert not (tmp_path / "listeners").exists()


def test_healthy_stream_keeps_slower_polling(fake_watch, tmp_path):
    with fake_watch("healthy", "0.60") as proc:
        stdout, stderr = wait(proc)
        assert proc.returncode == 0, stderr
    assert "decision=APPROVED" in stdout
    reads = [float(line) for line in (tmp_path / "reads").read_text().splitlines()]
    assert reads[-1] - reads[-2] >= 1.05


def test_sigterm_reaps_listener(fake_watch, tmp_path):
    with fake_watch("quiet", "30", oneshot=False) as proc:
        deadline = time.monotonic() + 5
        listener = tmp_path / "listeners"
        while not listener.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        proc.terminate()
        _, stderr = wait(proc)
        assert proc.returncode == 143, stderr
    with pytest.raises(ProcessLookupError):
        os.kill(int(listener.read_text()), 0)


def test_sigterm_during_listener_spawn_reaps_child(fake_watch, tmp_path):
    with fake_watch("startup-interrupted", "30", oneshot=False) as proc:
        _, stderr = wait(proc)
        assert proc.returncode == 143, stderr
    pid = int((tmp_path / "spawned").read_text())
    try:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
