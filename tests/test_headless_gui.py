"""Tests for the headless-gui scripts: pure helpers, fake AT-SPI trees, one real session."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts" / "headless-gui"
sys.path.insert(0, str(SCRIPTS))
import a11y_common  # noqa: E402
import a11y_dump  # noqa: E402
import session  # noqa: E402
import wait_for  # noqa: E402


@pytest.fixture
def state_dir(monkeypatch):
    d = Path(tempfile.mkdtemp(prefix="hg-"))  # short: the bus socket path is limited
    monkeypatch.setenv(session.STATE_ENV, str(d))
    monkeypatch.delenv(session.SESSION_ENV, raising=False)
    yield d
    shutil.rmtree(d, ignore_errors=True)


def fake_session(state_dir: Path, name: str, live: bool = True) -> dict:
    """A session record whose processes are this test process (live) or nothing."""
    me = [os.getpid(), session.start_time(os.getpid())]
    st = {
        "name": name,
        "size": "800x600x24",
        "display": ":7",
        "bus": "unix:path=/x",
        "a11y": True,
        "procs": {"xvfb": me, "dbus": me} if live else {},
    }
    (state_dir / name).mkdir()
    session.save(st)
    return st


# ---------------------------------------------------------------- environment


def test_clean_env_drops_the_desktop_and_keeps_the_rest(monkeypatch):
    for name in (
        "DISPLAY", "WAYLAND_DISPLAY", "SWAYSOCK", "I3SOCK", "SESSION_MANAGER",
        "DBUS_SESSION_BUS_ADDRESS", "AT_SPI_BUS_ADDRESS", "XDG_SESSION_ID",
        "XDG_RUNTIME_DIR", "GSETTINGS_BACKEND", "QT_QPA_PLATFORM",
    ):  # fmt: skip
        monkeypatch.setenv(name, "real-desktop")
    monkeypatch.setenv("KEEP_ME", "1")
    env = session.clean_env()
    assert not [k for k in env if session.is_desktop_var(k)]
    assert env["KEEP_ME"] == "1" and "PATH" in env


def test_app_env_points_at_the_session_and_ignores_the_callers_desktop(
    state_dir, monkeypatch
):
    st = fake_session(state_dir, "a")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("SWAYSOCK", "/run/sway")
    monkeypatch.setenv("USER_THING", "x")
    env = session.app_env(st, None, ["OTHER=1"])
    assert env["DISPLAY"] == ":7" and env["OTHER"] == "1" and env["USER_THING"] == "x"
    assert "SWAYSOCK" not in env
    assert env["GSETTINGS_BACKEND"] == "memory"
    assert env["XDG_RUNTIME_DIR"] == str(state_dir / "a" / "run")


def test_isolate_gives_a_minimal_environment(state_dir, monkeypatch, tmp_path):
    st = fake_session(state_dir, "a")
    monkeypatch.setenv("USER_THING", "secret")
    home = tmp_path / "h"
    env = session.app_env(st, str(home), ["K=V"])
    assert home.is_dir() and env["HOME"] == str(home) and env["K"] == "V"
    assert "USER_THING" not in env and env["BROWSER"] == "/bin/true"
    assert env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/x"


@pytest.mark.parametrize("size", ["1280x800", "1024x768x16", "1280x800x24"])
def test_parse_size_accepts(size):
    assert session.parse_size(size).count("x") == 2


@pytest.mark.parametrize("size", ["", "800", "axb", "1280x800x7", "1280x800; id"])
def test_parse_size_rejects(size):
    with pytest.raises(session.SessionError):
        session.parse_size(size)


def test_parse_env_pairs():
    assert session.parse_env_pairs(["A=1", "B=x=y"]) == {"A": "1", "B": "x=y"}
    for bad in ("A", "=1", "1A=2", "A B=1", "AT_SPI_BUS_ADDRESS=x", "SWAYSOCK=/s"):
        with pytest.raises(session.SessionError):
            session.parse_env_pairs([bad])


def test_dbus_address_escapes_spaces_and_quotes():
    addr = session.dbus_address(Path("/tmp/a b/it's/bus"))
    assert addr == "unix:path=/tmp/a%20b/it%27s/bus"


def test_state_dir_is_absolute(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(session.STATE_ENV, "rel/state")
    assert session.base_dir() == (tmp_path / "rel" / "state").resolve()


# ---------------------------------------------------------------- session choice


def test_session_is_chosen_by_name_env_or_the_only_one(state_dir, monkeypatch):
    with pytest.raises(session.NoSession):
        session.resolve(None)
    fake_session(state_dir, "one")
    assert session.resolve(None)["name"] == "one"
    fake_session(state_dir, "two")
    with pytest.raises(session.SessionError, match="several"):
        session.resolve(None)  # an unnamed stop would pick one: refuse
    assert session.resolve("two")["name"] == "two"
    monkeypatch.setenv(session.SESSION_ENV, "one")
    assert session.resolve(None)["name"] == "one"
    with pytest.raises(session.NoSession):
        session.resolve("missing")


def test_dead_session_is_not_live_but_stop_can_find_it(state_dir):
    fake_session(state_dir, "dead", live=False)
    with pytest.raises(session.NoSession):
        session.resolve("dead")
    assert session.resolve("dead", live_only=False)["name"] == "dead"


def test_start_never_deletes_a_directory_it_did_not_create(state_dir, monkeypatch):
    """HEADLESS_GUI_HOME=$XDG_RUNTIME_DIR plus --name at-spi must not wipe the desktop's."""
    monkeypatch.setattr(session, "missing_tools", lambda: "")
    other = state_dir / "at-spi"
    other.mkdir()
    (other / "bus").write_text("desktop")
    old = time.time() - 3600
    os.utime(other, (old, old))
    assert session.main(["start", "--name", "at-spi"]) == 2
    assert (other / "bus").read_text() == "desktop"


def test_state_dir_must_not_be_the_desktop_runtime_dir(state_dir, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(state_dir))
    assert session.main(["start", "--name", "x"]) == 2


def test_filesystem_errors_exit_2_not_a_traceback(state_dir):
    fake_session(state_dir, "a")
    argv = [
        "run",
        "--session",
        "a",
        "--detach",
        "--log",
        "/nonexistent/x.log",
        "--",
        "true",
    ]
    assert session.main(argv) == 2


def test_session_name_is_validated(state_dir):
    for bad in ("../x", "a b", "", "x" * 33, ".", "..", "a/b"):
        with pytest.raises(session.SessionError):
            session.sdir(bad)


# ---------------------------------------------------------------- stopping processes


def sleeper():
    proc = subprocess.Popen(["sleep", "60"], start_new_session=True)
    return proc, [proc.pid, session.start_time(proc.pid)]


def test_terminate_stops_a_recorded_process():
    proc, entry = sleeper()
    session.terminate([entry], grace=2)
    assert proc.wait(timeout=5) < 0 and not session.alive(entry)


def test_terminate_never_touches_a_process_that_is_not_the_recorded_one():
    proc, _ = sleeper()
    try:
        session.terminate([[proc.pid, "0"]], grace=0.2)  # same pid, other start time
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait()


def test_terminate_gives_apps_the_grace_period_before_sigkill():
    script = "trap 'sleep 1; exit 0' TERM; while :; do sleep 0.1; done"
    proc = subprocess.Popen(["sh", "-c", script], start_new_session=True)
    time.sleep(0.3)
    session.terminate([[proc.pid, session.start_time(proc.pid)]], grace=10)
    assert proc.wait(timeout=5) == 0  # it exited by itself, not by SIGKILL


# ---------------------------------------------------------------- a11y tools


class Node:
    """A fake AT-SPI node: name, role, geometry, showing flag, children."""

    def __init__(
        self, name, role="push button", box=(10, 10, 40, 20), showing=True, kids=()
    ):
        self.name, self.role, self.box, self.showing = name, role, box, showing
        self.kids = list(kids)

    def __iter__(self):
        return iter(self.kids)

    def getRoleName(self):
        return self.role

    def queryText(self):
        raise NotImplementedError

    def queryComponent(self):
        box = self.box
        return SimpleNamespace(getExtents=lambda _coords: box)

    def getState(self):
        return SimpleNamespace(contains=lambda _s: self.showing)


PYATSPI = SimpleNamespace(DESKTOP_COORDS=0, STATE_SHOWING=1)


@pytest.fixture(autouse=True)
def screen():
    a11y_common.SCREEN[:] = [1280, 800]


def test_find_label_matches_a_regex_case_insensitively():
    import re

    tree = Node("app", "application", kids=[Node("Save"), Node("Cancel")])
    hit, complete = wait_for.find_label(PYATSPI, tree, re.compile("^cancel$", re.I))
    assert complete and hit[:2] == ("push button", "Cancel") and hit[2] == (30, 20)


def test_click_skips_matches_outside_the_screen_or_hidden():
    import re

    tree = Node(
        "app",
        kids=[
            Node("Next", box=(2000, 10, 40, 20)),  # scrolled off the screen
            Node("Next", showing=False),
            Node("Next", box=(0, 0, 0, 0)),
            Node("Next", box=(100, 100, 40, 20)),
        ],
    )
    rx = re.compile("next", re.I)
    assert wait_for.find_label(PYATSPI, tree, rx, click=True)[0][2] == (120, 110)
    plain = wait_for.find_label(PYATSPI, tree, rx)[0]
    assert plain[2] == (2020, 20)  # without --click the first match is reported
    windowed = Node(
        "app",
        kids=[
            Node(
                "win",
                "frame",
                box=(0, 0, 300, 300),
                kids=[Node("Next", box=(100, 400, 40, 20))],
            )
        ],
    )  # below its window, still on the screen
    assert wait_for.find_label(PYATSPI, windowed, rx, click=True)[0] is None
    only_hidden = Node("app", kids=[Node("Next", showing=False)])
    assert wait_for.find_label(PYATSPI, only_hidden, rx, click=True)[0] is None


def test_unreadable_label_makes_the_read_incomplete():
    import re

    class Unreadable(Node):
        @property
        def name(self):
            raise RuntimeError("node vanished")

        @name.setter
        def name(self, _value):
            pass

    hit, complete = wait_for.find_label(PYATSPI, Unreadable("x"), re.compile("zzz"))
    assert hit is None and not complete


def test_click_skips_everything_below_a_frame_with_unreadable_bounds():
    import re

    frame = Node("win", "frame", box=(0, 0, 0, 0), kids=[Node("Next")])
    hit = wait_for.find_label(
        PYATSPI, Node("app", kids=[frame]), re.compile("Next"), True
    )
    assert hit[0] is None


def test_gone_needs_a_completely_read_tree():
    import re

    class Broken(Node):
        def __iter__(self):
            raise RuntimeError("node vanished")

    hit, complete = wait_for.find_label(PYATSPI, Broken("app"), re.compile("x"))
    assert hit is None and not complete


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


def label_args(**kw):
    base = dict(label="Done", app="app", gone=False, click=False, timeout=5, interval=1)
    return SimpleNamespace(**{**base, **kw})


def run_label(monkeypatch, tree, clock, args, click=lambda *_: None):
    app = SimpleNamespace(name="app")
    monkeypatch.setattr(a11y_common, "find_app", lambda _p, _n: tree and app)
    monkeypatch.setattr(
        wait_for,
        "find_label",
        lambda *a, **k: tree(clock) if callable(tree) else (tree, True),
    )
    out = []
    code = wait_for.wait_label(PYATSPI, args, click, clock.now, clock.sleep, out.append)
    return code, out


def test_wait_label_found_gone_and_timeout(monkeypatch):
    clock = Clock()
    seen = lambda c: (("label", "Done", (1, 2)) if c.t >= 2 else None, True)  # noqa: E731
    code, out = run_label(monkeypatch, seen, clock, label_args())
    assert code == 0 and out[0].startswith("FOUND") and clock.t == 2

    clock = Clock()
    gone = lambda c: (None if c.t >= 3 else ("label", "Done", (1, 2)), True)  # noqa: E731
    code, out = run_label(monkeypatch, gone, clock, label_args(gone=True))
    assert code == 0 and out[0].startswith("GONE")

    code, out = run_label(monkeypatch, lambda c: (None, True), Clock(), label_args())
    assert code == 1 and out[0].startswith("TIMEOUT")


def test_wait_label_clicks_the_match(monkeypatch):
    clicks = []
    run_label(
        monkeypatch,
        lambda c: (("button", "Done", (7, 8)), True),
        Clock(),
        label_args(click=True),
        click=lambda x, y: clicks.append((x, y)),
    )
    assert clicks == [(7, 8)]


def test_wait_label_errors_when_the_app_is_missing_or_unreadable(monkeypatch):
    monkeypatch.setattr(a11y_common, "find_app", lambda *_: None)
    clock = Clock()
    with pytest.raises(wait_for.WaitError, match="no AT-SPI app"):
        wait_for.wait_label(PYATSPI, label_args(), None, clock.now, clock.sleep, print)


def screen_args(**kw):
    base = dict(
        screen_change=False, screen_stable=None, region=None, timeout=10, interval=1
    )
    return SimpleNamespace(**{**base, **kw})


def run_screen(frames, args):
    clock, seq, out = Clock(), iter(frames), []
    last = [None]

    def grab(_region):
        last[0] = next(seq, last[0])
        return last[0]

    return wait_for.wait_screen(args, grab, clock.now, clock.sleep, out.append), out


def test_wait_screen_change_stable_and_timeout():
    code, out = run_screen(["a", "a", "b"], screen_args(screen_change=True))
    assert code == 0 and out[0].startswith("CHANGED")
    code, out = run_screen(["a", "b", "c", "c", "c", "c"], screen_args(screen_stable=2))
    assert code == 0 and out[0].startswith("STABLE")
    code, _ = run_screen(["a"], screen_args(screen_change=True, timeout=3))
    assert code == 1
    code, _ = run_screen(["a", "b"] * 20, screen_args(screen_stable=2, timeout=5))
    assert code == 1


@pytest.mark.parametrize(
    "argv",
    [
        ["--screen-change", "--gone"],
        ["--label", "x", "--app", "a", "--gone", "--click"],
        ["--label", "x"],  # no --app
        ["--screen-change", "--region", "1,2,3"],
        ["--screen-change", "--interval", "0"],
    ],
)
def test_wait_for_rejects_bad_arguments(argv, monkeypatch):
    monkeypatch.delenv("A11Y_APP", raising=False)
    with pytest.raises(wait_for.WaitError):
        wait_for.validate(wait_for.build_parser().parse_args(argv))


def test_dump_prints_lines_with_centers_and_filters_by_grep():
    tree = Node(
        "app", "application", kids=[Node("Save"), Node("Cancel", box=(0, 0, 10, 10))]
    )
    out = []
    n = a11y_dump.dump(PYATSPI, tree, grep="cancel", out=out.append)
    assert n == 1 and "[push button] 'Cancel' @(0,0 10x10) center=(5,5)" in out[0]
    assert a11y_dump.dump(PYATSPI, tree, out=out.append) == 3


# ---------------------------------------------------------------- real session

NEEDED = ("Xvfb", "openbox", "dbus-daemon", "gdbus", "xdotool", "scrot")
needs_display_stack = pytest.mark.skipif(
    any(shutil.which(t) is None for t in NEEDED),
    reason="Xvfb, openbox, dbus-daemon, gdbus, xdotool and scrot are required",
)


def cli(state_dir, *args, env=None, timeout=90):
    environ = {**os.environ, session.STATE_ENV: str(state_dir), **(env or {})}
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "session.py"), *args],
        capture_output=True, text=True, timeout=timeout, env=environ,
    )  # fmt: skip


def processes_mentioning(text: str) -> list[str]:
    ps = subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True).stdout
    return [line for line in ps.splitlines() if text in line and "ps -eo" not in line]


@needs_display_stack
def test_session_lifecycle_start_status_run_stop(state_dir):
    state_dir = state_dir / "sp ace's"  # the bus address must survive odd characters
    desktop = {
        "DISPLAY": ":777",
        "WAYLAND_DISPLAY": "wayland-0",
        "SWAYSOCK": "/nowhere",
    }
    try:
        started = cli(state_dir, "start", "--name", "life", "--size", "800x600")
        assert started.returncode == 0, started.stderr
        assert cli(state_dir, "start", "--name", "life").returncode == 2  # refuses

        status = cli(state_dir, "status", "--session", "life")
        assert status.returncode == 0 and "DISPLAY=:" in status.stdout

        geom = cli(state_dir, "run", "--", "xdotool", "getdisplaygeometry", env=desktop)
        assert geom.stdout.split() == ["800", "600"], geom.stderr
        probe = "echo $DISPLAY/$WAYLAND_DISPLAY/$SWAYSOCK/$GSETTINGS_BACKEND"
        shown = cli(state_dir, "run", "--", "sh", "-c", probe, env=desktop).stdout
        display, wayland, sway, gsettings = shown.strip().split("/")
        assert display != ":777" and display.startswith(":")
        assert wayland == sway == "" and gsettings == "memory"

        app = cli(state_dir, "run", "--detach", "--log", str(state_dir / "app.log"),
                  "--", "sleep", "300")  # fmt: skip
        pid = int(app.stdout.split()[0].split("=")[1])
        assert Path(f"/proc/{pid}").exists()

        stopped = cli(state_dir, "stop", "--session", "life", "--grace", "5")
        assert stopped.returncode == 0, stopped.stderr
        assert not Path(f"/proc/{pid}").exists()
        assert not (state_dir / "life").exists()
        assert not processes_mentioning(str(state_dir))
        assert cli(state_dir, "status").returncode == 1
    finally:
        cli(state_dir, "stop", "--session", "life", "--grace", "1")


@needs_display_stack
def test_failed_start_leaves_nothing_behind(state_dir, tmp_path):
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "openbox").write_text("#!/bin/sh\nexit 1\n")  # window manager dies at once
    (fake / "openbox").chmod(0o755)
    path = f"{fake}{os.pathsep}{os.environ['PATH']}"
    result = cli(state_dir, "start", "--name", "bad", env={"PATH": path})
    assert result.returncode == 2 and "openbox" in result.stderr
    assert not (state_dir / "bad").exists()
    assert not processes_mentioning(str(state_dir))
