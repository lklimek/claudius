"""GitHub CLI event streams as optional wake signals for the PR watcher."""

from __future__ import annotations

import subprocess
import threading
import time

EVENT_TYPES = tuple(
    f"com.github.pull_request.{event}.v1"
    for event in (
        "review.submitted",
        "state.changed",
        "head.changed",
        "merge_conflict",
        "check_suite.status.changed",
    )
)
ATTACHED = ("Listening for events.", "Listening for events on a new subscription.")
DISCONNECTED = (
    "Event stream failed, reconnecting",
    "Event stream closed, reconnecting",
    "Event stream ended (",
    "Could not attach the event stream, retrying",
    "Subscription expired, creating it again.",
    "Subscription not found, creating it again.",
)


def _reap(process: subprocess.Popen, timeout: float) -> None:
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


class EventStreams:
    def __init__(self, repo: str) -> None:
        self.repo = repo
        self.attempted: set[int] = set()
        self.listeners: list[tuple[subprocess.Popen, threading.Thread]] = []
        self.ready: set[int] = set()
        self.pending: set[int] = set()
        self.condition = threading.Condition()
        self._starting = False
        self._pending_sigterm: int | None = None

    def on_sigterm(self, signum: int, _frame) -> None:
        self._pending_sigterm = signum
        if not self._starting:
            self._raise_pending_sigterm()

    def _raise_pending_sigterm(self) -> None:
        signum = self._pending_sigterm
        if signum is not None:
            self._pending_sigterm = None
            raise SystemExit(128 + signum)

    def start(self, pr: int, url: str) -> None:
        expected = f"https://github.com/{self.repo}/pull/{pr}"
        if pr in self.attempted or url.casefold() != expected.casefold():
            return
        self.attempted.add(pr)
        # gh reuses the same account/PR/event-types subscription across runs.
        # Deleting it would break other watchers using it until it expires.
        # Defer SIGTERM while Popen returns its handle and startup owns it.
        self._starting = True
        try:
            try:
                process = subprocess.Popen(
                    [
                        "gh",
                        "event",
                        "listen",
                        "--resource",
                        url,
                        "--event",
                        ",".join(EVENT_TYPES),
                        "--follow",
                        "--jq",
                        ".type",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    encoding="utf-8",
                    errors="replace",
                )
            except OSError:
                return
            try:
                self._raise_pending_sigterm()
                reader = threading.Thread(
                    target=self._read, args=(pr, process), daemon=True
                )
                self._raise_pending_sigterm()
                self.listeners.append((process, reader))
            except BaseException:
                process.terminate()
                _reap(process, 2)
                process.stdout.close()
                raise
        finally:
            self._starting = False
            self._raise_pending_sigterm()
        try:
            reader.start()
        except RuntimeError:
            process.terminate()
            process.stdout.close()

    def _notify(self, pr: int, ready: bool | None = None) -> None:
        with self.condition:
            if ready is not None:
                if ready == (pr in self.ready):
                    return
                if ready:
                    self.ready.add(pr)
                else:
                    self.ready.discard(pr)
            self.pending.add(pr)
            self.condition.notify()

    def _read(self, pr: int, process: subprocess.Popen) -> None:
        try:
            with process.stdout as stream:
                for line in stream:
                    line = line.rstrip()
                    if line in ATTACHED:
                        self._notify(pr, True)
                    elif line.startswith(DISCONNECTED):
                        self._notify(pr, False)
                    elif line in EVENT_TYPES:  # gh --jq .type emits one short line.
                        self._notify(pr)
        finally:
            self._notify(pr, False)
            process.wait()

    def wait(self, timeout: float) -> tuple[set[int], set[int]]:
        with self.condition:
            self.condition.wait_for(lambda: self.pending, timeout=timeout)
            pending, self.pending = self.pending, set()
            return pending, self.ready.copy()

    def close(self) -> None:
        for process, _ in self.listeners:
            process.terminate()
        deadline = time.monotonic() + 2
        for process, reader in self.listeners:
            _reap(process, max(0, deadline - time.monotonic()))
            if reader.ident is None:
                process.stdout.close()
            else:
                reader.join(timeout=max(0, deadline - time.monotonic()))
