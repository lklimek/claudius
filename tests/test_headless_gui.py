"""Tests for the headless-gui scripts: pure helpers, fake AT-SPI trees, one real session."""

from __future__ import annotations

import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts" / "headless-gui"
sys.path.insert(0, str(SCRIPTS))
import a11y_common  # noqa: E402
import a11y_dump  # noqa: E402
import session  # noqa: E402
import shot  # noqa: E402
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


DESKTOP = (
    "DISPLAY", "WAYLAND_DISPLAY", "WAYFIRE_SOCKET", "SWAYSOCK", "I3SOCK", "XAUTHORITY",
    "SESSION_MANAGER", "DBUS_SESSION_BUS_ADDRESS", "AT_SPI_BUS_ADDRESS", "XDG_SESSION_ID",
    "XDG_RUNTIME_DIR", "GSETTINGS_BACKEND", "QT_QPA_PLATFORM", "GDK_BACKEND", "display",
)  # fmt: skip


def test_clean_env_drops_the_desktop_and_keeps_the_rest(monkeypatch):
    for name in DESKTOP:
        monkeypatch.setenv(name, "real-desktop")
    monkeypatch.setenv("KEEP_ME", "1")
    env = session.clean_env()
    assert not [k for k in DESKTOP if k in env]
    assert env["KEEP_ME"] == "1" and "PATH" in env


@pytest.mark.parametrize("name", DESKTOP)
def test_every_desktop_variable_is_refused_as_an_env_pair_in_any_case(name):
    for spelling in (name, name.lower(), name.upper()):
        with pytest.raises(session.SessionError):
            session.parse_env_pairs([f"{spelling}=x"])


def test_the_final_environment_of_a_child_is_checked(state_dir):
    session.check_final_env({"DISPLAY": ":7", "PATH": "/bin"}, {"DISPLAY": ":7"})
    for leak in ({"WAYFIRE_SOCKET": "/s"}, {"DISPLAY": ":0"}, {"dbus_x": "1"}):
        with pytest.raises(session.SessionError):
            session.check_final_env({"PATH": "/bin", **leak}, {"DISPLAY": ":7"})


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
    home.mkdir()
    env = session.app_env(st, str(home), ["K=V"])
    assert env["HOME"] == str(home) and env["K"] == "V"
    assert "USER_THING" not in env and env["BROWSER"] == "/bin/true"
    assert env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/x"


def test_isolate_needs_an_existing_absolute_directory(state_dir, monkeypatch, tmp_path):
    st = fake_session(state_dir, "a")
    monkeypatch.chdir(tmp_path)
    for bad in ("rel", str(tmp_path / "typo")):
        with pytest.raises(session.SessionError):
            session.app_env(st, bad, [])
    assert not (tmp_path / "rel").exists() and not (tmp_path / "typo").exists()


@pytest.mark.parametrize(
    "size, full",
    [("1280x800", "1280x800x24"), ("1024x768x16", "1024x768x16"), ("800x600x32", "800x600x32")],
)  # fmt: skip
def test_parse_size_accepts(size, full):
    assert session.parse_size(size) == full


@pytest.mark.parametrize("size", ["", "800", "axb", "1280x800x7", "1280x800; id"])
def test_parse_size_rejects(size):
    with pytest.raises(session.SessionError):
        session.parse_size(size)


def test_parse_env_pairs():
    assert session.parse_env_pairs(["A=1", "B=x=y"]) == {"A": "1", "B": "x=y"}
    for bad in ("A", "=1", "1A=2", "A B=1"):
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


def test_session_is_chosen_by_name_or_env_never_by_being_the_only_one(
    state_dir, monkeypatch
):
    with pytest.raises(session.SessionError, match="--session"):
        session.resolve(None)
    fake_session(state_dir, "one")
    with pytest.raises(session.SessionError, match="--session"):
        session.resolve(None)  # a sole session is not implied: it may be another task's
    fake_session(state_dir, "two")
    assert session.resolve("two")["name"] == "two"
    monkeypatch.setenv(session.SESSION_ENV, "one")
    assert session.resolve(None)["name"] == "one"
    for empty in ("", None):  # an empty selector is an error, not "omitted"
        monkeypatch.setenv(session.SESSION_ENV, "")
        with pytest.raises(session.SessionError):
            session.resolve(empty)
    with pytest.raises(session.NoSession):
        session.resolve("missing")


@pytest.mark.parametrize(
    "argv", [["stop"], ["stop", "--session", ""], ["run", "--", "true"]]
)
def test_stop_and_run_refuse_without_a_session_name(state_dir, argv):
    fake_session(state_dir, "only")
    assert session.main(argv) == (125 if argv[0] == "run" else 2)
    assert (state_dir / "only" / "session.json").exists()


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
    assert session.main(["start", "--name", "at-spi"]) == 2
    assert (other / "bus").read_text() == "desktop"


def test_state_dir_must_not_be_the_desktop_runtime_dir(state_dir, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(state_dir))
    assert session.main(["start", "--name", "x"]) == 2


def test_filesystem_errors_are_the_runs_own_failure_not_a_traceback(state_dir):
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
    assert session.main(argv) == session.OWN_FAILURE


def test_session_name_is_validated(state_dir):
    for bad in ("../x", "a b", "", "x" * 33, ".", "..", "a/b"):
        with pytest.raises(session.SessionError):
            session.sdir(bad)


def run_code(*cmd):
    return session.main(["run", "--session", "a", "--", *cmd])


def test_run_reserves_125_for_its_own_failures_and_maps_signals(state_dir):
    fake_session(state_dir, "a")
    assert run_code("sh", "-c", "exit 3") == 3
    assert run_code("sh", "-c", "kill -TERM $$") == 128 + 15
    assert run_code("/nonexistent/app") == 125
    assert session.main(["run", "--session", "gone", "--", "true"]) == 125


def test_stop_removes_the_empty_default_state_dir(monkeypatch, tmp_path):
    monkeypatch.delenv(session.STATE_ENV, raising=False)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    st = {"name": "a", "size": "800x600x24", "display": "", "bus": "", "procs": {}}
    session.sdir("a").mkdir(parents=True)
    session.save(st)
    assert session.main(["stop", "--session", "a"]) == 0
    assert list(tmp_path.iterdir()) == []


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


# ---------------------------------------------------------------- windows


def test_close_reports_and_never_kills(monkeypatch):
    proc, entry = sleeper()
    keys = []

    def fake(_env, *args):
        keys.append(args)
        if "alt+F4" in args and closes:
            proc.kill()
            proc.wait()
        return SimpleNamespace(
            stdout="77" if args[0] == "search" else "WIDTH=9\nHEIGHT=9"
        )

    monkeypatch.setattr(session, "xdotool", fake)
    monkeypatch.setattr(
        session, "resolve", lambda *_: {"name": "a", "display": ":7", "bus": "b"}
    )
    try:
        closes = False  # the app ignores the close request
        t = time.monotonic()
        assert (
            session.main(["close", str(proc.pid), "--session", "a", "--timeout", "0.5"])
            == 1
        )
        assert (
            proc.poll() is None and time.monotonic() - t < 3
        )  # still alive, not killed
        closes = True
        assert session.main(["close", str(proc.pid), "--session", "a"]) == 0
        assert proc.poll() is not None
    finally:
        proc.kill()
        proc.wait()


# ---------------------------------------------------------------- a11y tools

STATES = SimpleNamespace(
    STATE_SHOWING=1, STATE_FOCUSED=2, STATE_ENABLED=3, STATE_CHECKED=4, STATE_SELECTED=5
)
PYATSPI = SimpleNamespace(DESKTOP_COORDS=0, **vars(STATES))
FOCUSED, ENABLED = STATES.STATE_FOCUSED, STATES.STATE_ENABLED


class Node:
    """A fake AT-SPI node: name, role, geometry, state, text, actions, children."""

    def __init__(
        self, name, role="push button", box=(10, 10, 40, 20), showing=True, kids=(),
        states=(), text=None, actions=(), accept=True,
    ):  # fmt: skip
        self.name, self.role, self.box, self.showing = name, role, box, showing
        self.kids, self.states, self.text = list(kids), set(states), text
        self.actions, self.accept, self.done = list(actions), accept, []

    def __iter__(self):
        return iter(self.kids)

    def getRoleName(self):
        return self.role

    def queryText(self):
        if self.text is None:
            raise NotImplementedError
        return SimpleNamespace(
            characterCount=len(self.text), getText=lambda *_: self.text
        )

    def queryComponent(self):
        return SimpleNamespace(getExtents=lambda _coords: self.box)

    def queryAction(self):
        if not self.actions:
            raise NotImplementedError
        return SimpleNamespace(
            nActions=len(self.actions),
            getName=lambda i: self.actions[i],
            doAction=lambda i: self.done.append(i) or self.accept,
        )

    def getState(self):
        show = STATES.STATE_SHOWING
        return SimpleNamespace(
            contains=lambda s: self.showing if s == show else s in self.states
        )


@pytest.fixture(autouse=True)
def screen():
    a11y_common.SCREEN[:] = [1280, 800]


def tree(*kids):
    return Node("app", "application", kids=kids)


def reasons(root, how="click", label="next", **kw):
    found, complete = wait_for.find_matches(
        PYATSPI, root, re.compile(label, re.I), how, **kw
    )
    return [m.reason for m in found], found, complete


def test_find_matches_regex_is_case_insensitive_and_reports_the_center():
    why, found, complete = reasons(
        tree(Node("Save"), Node("Cancel")), "appear", "^cancel$"
    )
    assert (
        complete
        and why == [None]
        and found[0][:3] == ("push button", "Cancel", (30, 20))
    )


def test_click_matches_say_why_they_are_unusable():
    root = tree(
        Node("Next", box=(2000, 10, 40, 20)),  # scrolled off the screen
        Node("Next", showing=False),
        Node("Next", box=(0, 0, 0, 0)),
        Node("Next", box=(100, 100, 40, 20)),
    )
    assert reasons(root)[0] == ["offscreen", "not showing", "no extents", None]
    assert reasons(root)[1][3].center == (120, 110)
    # appear mode only cares that the node is showing
    assert reasons(root, "appear")[0] == [None, "not showing", None, None]


def test_matches_below_their_window_or_scroll_area_are_clipped_away():
    win = Node(
        "win",
        "frame",
        box=(0, 0, 300, 300),
        kids=[Node("Next", box=(100, 400, 40, 20))],
    )
    assert reasons(tree(win))[0] == [
        "clipped"
    ]  # still on the screen, outside its window
    scroll = Node(
        "", "scroll pane", box=(0, 100, 300, 200),
        kids=[Node("Next", box=(10, 50, 40, 20)), Node("Next", box=(10, 150, 40, 20))],
    )  # fmt: skip
    why, found, _ = reasons(tree(scroll))
    assert why == ["clipped", None] and found[1].center == (30, 160)


def test_a_dialog_without_extents_keeps_the_parent_clip():
    """egui exposes its windows and popups as extent-less `dialog` nodes."""
    button = Node("Next", box=(100, 100, 40, 20))
    far = Node("Next", box=(100, 400, 40, 20))
    dialog = Node("", "dialog", box=(0, 0, 0, 0), kids=[button, far])
    frame = Node("win", "frame", box=(0, 0, 300, 300), kids=[dialog])
    assert reasons(tree(frame))[0] == [None, "clipped"]
    assert reasons(tree(dialog))[0] == [None, None]


def test_invoke_needs_a_showing_node_with_an_action_not_geometry():
    root = tree(
        Node("Next", showing=False, actions=["click"]),
        Node("Next"),  # no action
        Node("Next", box=(2000, 2000, 5, 5), actions=["click"]),  # offscreen is fine
    )
    assert reasons(root, "invoke")[0] == ["not showing", "no action", None]


def test_role_filter_keeps_only_that_role():
    root = tree(Node("Next", "label"), Node("Next", "push button"))
    assert [m.role for m in reasons(root, role="label")[1]] == ["label"]


def test_unreadable_label_makes_the_read_incomplete():
    class Unreadable(Node):
        @property
        def name(self):
            raise RuntimeError("node vanished")

        @name.setter
        def name(self, _value):
            pass

    _, complete = wait_for.find_matches(
        PYATSPI, Unreadable("x"), re.compile("zzz"), "appear"
    )
    assert not complete


def test_an_unreadable_child_list_makes_the_read_incomplete():
    class Broken(Node):
        def __iter__(self):
            raise RuntimeError("node vanished")

    _, _, complete = reasons(Broken("app"))
    assert not complete


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


M = wait_for.Match


def label_args(**kw):
    base = dict(
        label="Done", app="app", gone=False, click=False, invoke=False, allow_unseen=False,
        role=None, nth=None, visible=False, limit=5, timeout=5, interval=1,
    )  # fmt: skip
    return SimpleNamespace(**{**base, **kw})


def run_label(monkeypatch, scan, clock, args, click=lambda *_: None):
    """scan(clock) -> (matches, complete): what each look at the tree finds."""
    monkeypatch.setattr(a11y_common, "find_app", lambda *_: SimpleNamespace(name="app"))
    monkeypatch.setattr(wait_for, "find_matches", lambda *a, **k: scan(clock))
    out = []
    code = wait_for.wait_label(PYATSPI, args, click, clock.now, clock.sleep, out.append)
    return code, out


def test_wait_label_found_gone_and_timeout(monkeypatch):
    clock = Clock()
    code, out = run_label(
        monkeypatch,
        lambda c: ([M("b", "Done", (1, 2), None, None)] * (c.t >= 2), True),
        clock,
        label_args(),
    )
    assert (
        code == 0
        and out[0].startswith("FOUND")
        and clock.t == 2
        and "match 1 of 1" in out[0]
    )
    clock = Clock()
    seen_then_gone = lambda c: ([M("b", "Done", (1, 2), None, None)] * (c.t < 3), True)  # noqa: E731
    code, out = run_label(monkeypatch, seen_then_gone, clock, label_args(gone=True))
    assert code == 0 and out[0].startswith("GONE") and clock.t == 3
    code, out = run_label(monkeypatch, lambda c: ([], True), Clock(), label_args())
    assert code == 1 and out[0].startswith("TIMEOUT") and "no match" in out[0]


def test_gone_needs_the_label_seen_once_unless_allowed(monkeypatch):
    code, out = run_label(
        monkeypatch, lambda c: ([], True), Clock(), label_args(gone=True)
    )
    assert code == 1 and "never seen" in out[0]
    code, out = run_label(
        monkeypatch,
        lambda c: ([], True),
        Clock(),
        label_args(gone=True, allow_unseen=True),
    )
    assert code == 0 and out[0].startswith("GONE")
    hidden = lambda c: ([M("b", "Done", (1, 2), "not showing", None)], True)  # noqa: E731
    code, out = run_label(monkeypatch, hidden, Clock(), label_args(gone=True))
    assert code == 1 and "never seen" in out[0]  # a hidden node never appeared


def test_gone_is_not_confirmed_by_a_partly_read_tree(monkeypatch):
    shown = M("b", "Done", (1, 2), None, None)
    scan = lambda c: ([shown], True) if c.t < 1 else ([], False)  # noqa: E731
    code, out = run_label(monkeypatch, scan, Clock(), label_args(gone=True))
    assert code == 1 and not any(o.startswith("GONE") for o in out)
    with pytest.raises(wait_for.WaitError, match="completely"):
        run_label(monkeypatch, lambda c: ([], False), Clock(), label_args(gone=True))


def test_timeout_names_the_reason_matches_were_unusable(monkeypatch):
    found = [
        M("b", "Done", (1, 2), "clipped", None),
        M("b", "Done", (1, 2), "not showing", None),
    ]
    code, out = run_label(
        monkeypatch, lambda c: (found, True), Clock(), label_args(click=True)
    )
    assert (
        code == 1
        and "2 matches" in out[0]
        and "1 clipped" in out[0]
        and "1 not showing" in out[0]
    )
    one = [M("b", "Done", (1, 2), None, None)]
    code, out = run_label(
        monkeypatch, lambda c: (one, True), Clock(), label_args(nth=2)
    )
    assert code == 1 and "only 1 usable" in out[0]


def test_wait_label_clicks_the_nth_usable_match(monkeypatch):
    clicks = []
    found = [M("b", "Done", (0, 0), "clipped", None)] + [
        M("b", "Done", (i, i), None, None) for i in (1, 2, 3)
    ]
    code, out = run_label(monkeypatch, lambda c: (found, True), Clock(),
                          label_args(click=True, nth=2), click=lambda x, y: clicks.append((x, y)))  # fmt: skip
    assert code == 0 and clicks == [(2, 2)] and "match 2 of 3" in out[0]


def test_wait_label_invokes_the_action_without_the_pointer(monkeypatch):
    node = Node("Done", actions=["click"])
    code, out = run_label(monkeypatch, lambda c: ([M("b", "Done", (0, 0), None, node)], True),
                          Clock(), label_args(invoke=True))  # fmt: skip
    assert code == 0 and node.done == [0] and out[0].startswith("INVOKED")
    refusing = Node("Done", actions=["click"], accept=False)
    with pytest.raises(wait_for.WaitError, match="refused"):
        run_label(monkeypatch, lambda c: ([M("b", "Done", (0, 0), None, refusing)], True),
                  Clock(), label_args(invoke=True))  # fmt: skip


def test_wait_label_errors_when_the_app_is_missing_or_vanishes(monkeypatch):
    monkeypatch.setattr(a11y_common, "find_app", lambda *_: None)
    clock = Clock()
    with pytest.raises(wait_for.WaitError, match="no AT-SPI app"):
        wait_for.wait_label(PYATSPI, label_args(), None, clock.now, clock.sleep, print)
    apps = iter([SimpleNamespace(name="app"), None])
    monkeypatch.setattr(a11y_common, "find_app", lambda *_: next(apps))
    monkeypatch.setattr(wait_for, "find_matches", lambda *a, **k: ([], True))
    with pytest.raises(wait_for.WaitError, match="vanished"):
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
        ["--label", "x", "--app", "a", "--invoke", "--click"],
        ["--label", "x"],  # no --app
        ["--screen-change", "--region", "1,2,3"],
        ["--screen-change", "--interval", "0"],
        ["--label", "x", "--app", "a", "--nth", "0"],
    ],
)
def test_wait_for_rejects_bad_arguments(argv, monkeypatch):
    monkeypatch.delenv("A11Y_APP", raising=False)
    with pytest.raises(wait_for.WaitError):
        wait_for.validate(wait_for.build_parser().parse_args(argv))


def dump_lines(root, *argv):
    out = []
    count = a11y_dump.dump(
        PYATSPI, root, a11y_dump.build_parser().parse_args(argv), out.append
    )
    return count, out


def test_dump_prints_lines_with_centers_and_filters_by_grep():
    root = tree(Node("Save"), Node("Cancel", box=(0, 0, 10, 10)))
    n, out = dump_lines(root, "--grep", "cancel")
    assert n == 1 and "[push button] 'Cancel' @(0,0 10x10) center=(5,5)" in out[0]
    assert dump_lines(root)[0] == 3


def test_dump_states_and_focused():
    root = tree(
        Node("A", states={FOCUSED, ENABLED}), Node("B", states={ENABLED}, showing=False)
    )
    assert "states=FOCUSED,ENABLED,SHOWING" in dump_lines(root, "--states")[1][1]
    assert "states=ENABLED" in dump_lines(root, "--states")[1][2]
    n, out = dump_lines(root, "--focused")
    assert n == 1 and "'A'" in out[0] and "FOCUSED" in out[0]


def test_dump_values_mask_secrets_and_never_print_them_as_labels():
    root = tree(
        Node("Name", "entry", text="alice"),
        Node("", "password text", text="hunter2"),
        Node("Recovery phrase word 1", "entry", text="abandon"),
    )
    n, out = dump_lines(root, "--values")
    text = "\n".join(out)
    assert (
        "hunter2" not in text
        and "abandon" not in text
        and "alice" not in text.replace("value='alice'", "")
    )
    assert "value='alice'" in text and text.count("value='***'") == 2
    assert "hunter2" not in "\n".join(dump_lines(root)[1])  # also without --values


def test_dump_visible_role_nth_limit():
    scroll = Node("", "scroll pane", box=(0, 100, 300, 200), kids=[
        Node("hidden", box=(10, 50, 40, 20)), Node("shown", box=(10, 150, 40, 20)),
        Node("off", showing=False, box=(10, 160, 40, 20)),
    ])  # fmt: skip
    root = tree(scroll, Node("lbl", "label", box=(500, 500, 10, 10)))
    labels = " ".join(dump_lines(root, "--visible")[1])
    assert "'shown'" in labels and "'hidden'" not in labels and "'off'" not in labels
    assert dump_lines(root, "--role", "label")[0] == 1
    n, out = dump_lines(root, "--role", "push button", "--nth", "2")
    assert n == 1 and "'shown'" in out[0]
    assert dump_lines(root, "--limit", "2")[0] == 2


# ---------------------------------------------------------------- screenshots


def paeth(a, b, c):
    pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
    return a if pa <= pb and pa <= pc else b if pb <= pc else c


def make_png(w, h, bpp=3, filtered=False):
    """A PNG whose pixel (x, y) is (x, y, 7[, 255]); filtered rows cycle all five filters."""
    rows = [bytes(b for x in range(w) for b in (x, y, 7, 255)[:bpp]) for y in range(h)]
    raw, prev = b"", bytes(w * bpp)
    for y, row in enumerate(rows):
        f, out = (y % 5 if filtered else 0), bytearray()
        for i, v in enumerate(row):
            a, c = (row[i - bpp], prev[i - bpp]) if i >= bpp else (0, 0)
            pred = [0, a, prev[i], (a + prev[i]) // 2, paeth(a, prev[i], c)][f]
            out.append((v - pred) & 255)
        raw, prev = raw + bytes([f]) + bytes(out), row
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2 if bpp == 3 else 6, 0, 0, 0)

    def chunk(kind, body):
        crc = struct.pack(">I", zlib.crc32(kind + body))
        return struct.pack(">I", len(body)) + kind + body + crc

    idat = chunk(b"IDAT", zlib.compress(raw))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + idat + chunk(b"IEND", b"")


@pytest.mark.parametrize("bpp", [3, 4])
@pytest.mark.parametrize("filtered", [False, True])
def test_paint_blacks_out_exactly_the_rectangles(bpp, filtered):
    w, h, black = 12, 10, (0, 0, 0, 255)[:bpp]
    data = make_png(w, h, bpp, filtered)
    _, _, _, rows = shot.decode(data)
    assert rows[3][5 * bpp : 6 * bpp] == bytes((5, 3, 7, 255)[:bpp])  # decoded right
    _, _, _, rows = shot.decode(shot.paint(data, [(2, 1, 5, 4), (-9, 8, 99, 99)]))
    for y in range(h):
        for x in range(w):
            inside = (2 <= x < 5 and 1 <= y < 4) or y >= 8
            want = bytes(black) if inside else bytes((x, y, 7, 255)[:bpp])
            assert rows[y][x * bpp : (x + 1) * bpp] == want, (x, y)


def test_paint_rejects_what_it_cannot_decode():
    with pytest.raises(shot.ShotError):
        shot.paint(b"not a png", [(0, 0, 1, 1)])


def png_grab(path):
    Path(path).write_bytes(make_png(8, 8))


def test_saved_screenshot_is_masked_atomically_and_leaves_no_unmasked_copy(tmp_path):
    raw = []
    dest = tmp_path / "out.png"
    shot.take(dest, lambda: [(0, 0, 8, 8)], lambda p: (raw.append(p), png_grab(p)))
    assert all(not any(r) for r in shot.decode(dest.read_bytes())[3])
    assert not Path(raw[0]).exists() and list(tmp_path.iterdir()) == [dest]
    assert dest.stat().st_mode & 0o777 == 0o600


def test_a_failed_masking_leaves_no_file_and_never_overwrites_a_non_png(tmp_path):
    def boom():
        raise shot.ShotError("tree unreadable")

    dest = tmp_path / "out.png"
    with pytest.raises(shot.ShotError):
        shot.take(dest, boom, png_grab)
    assert list(tmp_path.iterdir()) == []
    dest.write_text("precious")
    with pytest.raises(shot.ShotError):
        shot.take(dest, lambda: [], png_grab)
    assert dest.read_text() == "precious"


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


def processes_of(state_dir) -> list[str]:
    """Processes that run in a session of this state dir (by environment, not argv)."""
    mark = b"XDG_RUNTIME_DIR=" + str(state_dir).encode()
    found = []
    for env in Path("/proc").glob("[0-9]*/environ"):
        try:
            if mark in env.read_bytes():
                found.append(env.parent.name)
        except OSError:
            pass
    return found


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

        geom = cli(
            state_dir,
            "run",
            "--session",
            "life",
            "--",
            "xdotool",
            "getdisplaygeometry",
            env=desktop,
        )
        assert geom.stdout.split() == ["800", "600"], geom.stderr
        probe = "echo $DISPLAY/$WAYLAND_DISPLAY/$SWAYSOCK/$GSETTINGS_BACKEND"
        shown = cli(
            state_dir, "run", "--session", "life", "--", "sh", "-c", probe, env=desktop
        ).stdout
        display, wayland, sway, gsettings = shown.strip().split("/")
        assert display != ":777" and display.startswith(":")
        assert wayland == sway == "" and gsettings == "memory"

        app = cli(state_dir, "run", "--session", "life", "--detach", "--log",
                  str(state_dir / "app.log"), "--", "sleep", "300")  # fmt: skip
        pid = int(app.stdout.split()[0].split("=")[1])
        assert Path(f"/proc/{pid}").exists()

        stopped = cli(state_dir, "stop", "--session", "life", "--grace", "5")
        assert stopped.returncode == 0, stopped.stderr
        assert not Path(f"/proc/{pid}").exists()
        assert not (state_dir / "life").exists()
        assert not processes_of(state_dir)
        assert cli(state_dir, "status", "--session", "life").returncode == 1
        assert cli(state_dir, "stop").returncode == 2  # never "the only session"
    finally:
        cli(state_dir, "stop", "--session", "life", "--grace", "1")


@needs_display_stack
@pytest.mark.parametrize("tool", ["openbox", "Xvfb"])
def test_failed_start_names_the_failing_process_and_leaves_nothing_behind(
    state_dir, tmp_path, tool
):
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / tool).write_text("#!/bin/sh\necho boom-from-$0 >&2\nexit 1\n")
    (fake / tool).chmod(0o755)
    path = f"{fake}{os.pathsep}{os.environ['PATH']}"
    result = cli(state_dir, "start", "--name", "bad", env={"PATH": path})
    assert result.returncode == 2 and tool in result.stderr
    assert f"boom-from-{fake}/{tool}" in result.stderr  # its log, read before teardown
    assert "openbox" not in result.stderr or tool == "openbox"
    assert not (state_dir / "bad").exists()
    assert not processes_of(state_dir)


@needs_display_stack
def test_shot_and_window_work_in_a_real_session(state_dir):
    try:
        assert (
            cli(state_dir, "start", "--name", "shots", "--size", "800x600").returncode
            == 0
        )
        png = state_dir / "s.png"
        done = cli(state_dir, "shot", str(png), "--session", "shots")
        assert done.returncode == 0, done.stderr
        assert shot.decode(png.read_bytes())[:2] == (800, 600)
        assert cli(state_dir, "window", "999999", "--session", "shots").returncode == 2
    finally:
        cli(state_dir, "stop", "--session", "shots", "--grace", "1")
