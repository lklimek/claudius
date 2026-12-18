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
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "xdg_current_desktop",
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
    with pytest.raises(session.SessionError):
        session.app_env(st, "", [])  # an empty value is not "omitted"


def test_children_bind_to_the_same_state_root_and_session(
    state_dir, monkeypatch, tmp_path
):
    """An isolated app (or a helper it starts) must find this session, not a same-named one."""
    st = fake_session(state_dir, "a")
    monkeypatch.delenv(session.STATE_ENV)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    env = session.app_env(st, str(tmp_path), [])
    assert env[session.STATE_ENV] == str(session.base_dir())
    assert env[session.SESSION_ENV] == "a"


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
    with pytest.raises(session.SessionError):
        session.resolve("")  # an explicit empty name never falls back to the variable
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


def test_bad_options_follow_the_exit_codes_of_their_command(state_dir):
    for argv, code in (
        (["run", "--bogus", "--", "true"], 125),
        (["stop", "--bogus"], 2),
    ):
        with pytest.raises(SystemExit) as e:
            session.main(argv)
        assert e.value.code == code
    with pytest.raises(SystemExit):  # no abbreviation: --n must not mean --no-mask
        session.main(["shot", "x.png", "--session", "a", "--n"])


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


def recorded_sleeper(state_dir, record=True):
    st = fake_session(state_dir, "a")
    proc, entry = sleeper()
    if record:
        (state_dir / "a" / "apps").write_text(f"{entry[0]} {entry[1]}\n")
    return st, proc


@pytest.fixture
def xdo(monkeypatch):
    """A fake xdotool: records calls; killing `kill` on Alt+F4 simulates a closing app."""
    x = SimpleNamespace(calls=[], kill=None)

    def fake(_env, *args, **_kw):
        x.calls.append(args)
        if "alt+F4" in args and x.kill:
            x.kill.kill()
            x.kill.wait()
        out = "77" if args[0] == "search" else "WIDTH=9\nHEIGHT=9"
        return SimpleNamespace(stdout=out, stderr="", returncode=0)

    monkeypatch.setattr(session, "xdotool", fake)
    return x


def test_close_reports_and_never_kills(state_dir, xdo):
    _, proc = recorded_sleeper(state_dir)
    try:
        argv = ["close", str(proc.pid), "--session", "a"]
        assert session.main([*argv, "--timeout", "0.5"]) == 1  # the app ignores Alt+F4
        with pytest.raises(subprocess.TimeoutExpired):
            proc.wait(
                0.5
            )  # still alive well after a kill would have landed: close never kills
        xdo.kill = proc
        assert session.main(argv) == 0
        assert proc.wait(timeout=5) is not None
    finally:
        proc.kill()
        proc.wait()


def test_window_and_close_only_act_on_apps_run_started(state_dir, xdo):
    st, stranger = recorded_sleeper(state_dir, record=False)
    parent = subprocess.Popen(
        ["sh", "-c", "sleep 60 & echo $!; wait"], stdout=subprocess.PIPE, text=True
    )
    (state_dir / "a" / "apps").write_text(
        f"{parent.pid} {session.start_time(parent.pid)}\n"
    )
    child = int(parent.stdout.readline())
    try:
        for verb in ("window", "close"):
            assert session.main([verb, str(stranger.pid), "--session", "a"]) == 2
        assert xdo.calls == [] and stranger.poll() is None
        session.check_ours(st, child)  # a descendant of a recorded app is fine
        assert (
            session.main(["window", str(child), "--session", "a", "--size", "700x500"])
            == 0
        )
        assert (
            "windowsize",
            "77",
            "700",
            "500",
            "windowmove",
            "77",
            "10",
            "0",
        ) in xdo.calls
        assert (
            session.main(["window", str(child), "--session", "a"]) == 0
        )  # screen - 20
        assert (
            "windowsize",
            "77",
            "780",
            "580",
            "windowmove",
            "77",
            "10",
            "0",
        ) in xdo.calls
    finally:
        for p in (stranger, parent):
            p.kill()
            p.wait()
        subprocess.run(["kill", str(child)])


def test_a_failing_xdotool_is_an_error_unless_the_caller_expects_it(monkeypatch):
    failed = SimpleNamespace(stdout="", stderr="boom", returncode=1)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: failed)
    with pytest.raises(session.SessionError, match="boom"):
        session.xdotool({}, "windowsize")
    assert session.xdotool({}, "search", check=False).returncode == 1


def test_teardown_stops_apps_then_window_manager_and_bus_then_xvfb(
    state_dir, monkeypatch
):
    st = fake_session(state_dir, "a")
    st["procs"] = {"xvfb": [1, "t"], "dbus": [2, "t"], "openbox": [3, "t"]}
    (state_dir / "a" / "apps").write_text("9 t\n")
    order = []
    monkeypatch.setattr(
        session,
        "terminate",
        lambda entries, _grace: order.append([e[0] for e in entries]),
    )
    session.teardown(st)
    assert order == [[9], [3, 2], [1]]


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
        states=(), text=None, actions=(), accept=True, broken=(), missing=(),
    ):  # fmt: skip
        self.name, self.role, self.box, self.showing = name, role, box, showing
        self.kids, self.states, self.text = list(kids), set(states), text
        self.actions, self.accept, self.done = list(actions), accept, []
        self.broken = set(broken)  # reads that raise: role, state, component
        self.missing = set(missing)  # interfaces the node does not implement

    def fail(self, what):
        if what in self.missing:
            raise NotImplementedError(what)
        if what in self.broken:
            raise RuntimeError(f"{what} unreadable")

    def __iter__(self):
        return iter(self.kids)

    def getRoleName(self):
        self.fail("role")
        return self.role

    def queryText(self):
        if self.text is None:
            raise NotImplementedError
        return SimpleNamespace(
            characterCount=len(self.text), getText=lambda *_: self.text
        )

    def queryComponent(self):
        self.fail("component")
        return SimpleNamespace(getExtents=lambda _coords: self.box)

    def queryAction(self):
        if not self.actions:
            raise NotImplementedError
        return SimpleNamespace(
            nActions=len(self.actions),
            getName=lambda i: self.actions[i],
            doAction=self.do_action,
        )

    def do_action(self, i):
        self.done.append(i)
        if self.accept == "raise":
            raise RuntimeError("reply lost")
        return self.accept

    def get_process_id(self):
        return getattr(self, "pid", 0)

    def getState(self):
        self.fail("state")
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


def test_nothing_acts_on_a_partly_read_tree(monkeypatch):
    clicks, clock = [], Clock()
    scan = lambda c: ([M("b", "Done", (1, 2), None, None)], c.t >= 2)  # noqa: E731
    run_label(
        monkeypatch,
        scan,
        clock,
        label_args(click=True),
        click=lambda *p: clicks.append(p),
    )
    assert clicks == [(1, 2)] and clock.t == 2  # only once the whole tree was read


def test_a_node_that_vanishes_before_the_action_is_rescanned_once(monkeypatch):
    class Gone(Node):
        def queryAction(self):
            raise RuntimeError("gone")

    good = Node("Done", actions=["click"])

    def scan(c):
        return [M("b", "Done", (0, 0), None, Gone("x") if c.t < 1 else good)], True

    code, out = run_label(monkeypatch, scan, Clock(), label_args(invoke=True))
    assert code == 0 and good.done == [0]
    always = lambda c: ([M("b", "Done", (0, 0), None, Gone("x"))], True)  # noqa: E731
    with pytest.raises(wait_for.WaitError, match="node gone"):
        run_label(monkeypatch, always, Clock(), label_args(invoke=True))


def test_an_action_that_raised_after_it_was_sent_is_never_repeated(monkeypatch):
    node = Node("Done", actions=["click"], accept="raise")
    scan = lambda c: ([M("b", "Done", (0, 0), None, node)], True)  # noqa: E731
    with pytest.raises(wait_for.WaitError) as e:
        run_label(monkeypatch, scan, Clock(), label_args(invoke=True))
    assert node.done == [0] and not isinstance(e.value, wait_for.Vanished)


def test_nth_and_limit_must_be_at_least_one_in_both_tools(monkeypatch, capsys):
    for flag in ("--nth", "--limit"):
        assert a11y_dump.main([flag, "0"]) == 2
        assert f"{flag} is 1-based" in capsys.readouterr().err  # not another error
        with pytest.raises(wait_for.WaitError, match=f"{flag} is 1-based"):
            wait_for.validate(
                wait_for.build_parser().parse_args(
                    ["--label", "x", "--app", "a", flag, "0"]
                )
            )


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
    n, out = dump_lines(root, "--role", "push button", "--nth", "1")
    assert n == 1 and "'shown'" in out[0]  # --nth counts visible nodes, like wait_for
    assert dump_lines(root, "--role", "push button", "--nth", "2")[0] == 0
    assert dump_lines(root, "--limit", "2")[0] == 2


def desk(*apps):
    registry = SimpleNamespace(getDesktop=lambda _: list(apps))
    return SimpleNamespace(Registry=registry, **vars(PYATSPI))


def test_dump_limit_spans_apps_and_a_visible_filter_can_exit_1():
    apps = [tree(Node("a"), Node("b")), tree(Node("c"), Node("d"))]
    out = []
    args = a11y_dump.build_parser().parse_args(["--limit", "4"])
    assert a11y_dump.run(desk(*apps), args, out.append) == 0
    assert len([line for line in out if not line.startswith("===")]) == 4
    hidden = tree(Node("a", showing=False))
    hidden.showing = False
    args = a11y_dump.build_parser().parse_args(["--visible"])
    assert a11y_dump.run(desk(hidden), args, lambda _: None) == 1


def test_dump_masks_unnamed_entries_and_never_prints_a_password_nodes_name():
    root = tree(
        Node("", "entry", text="seedwords"),
        Node(
            "Password DEMO123", "password text", text="DEMO123"
        ),  # egui puts the value in the name
        Node("Wallet password", "password text", text="x"),
    )
    for flags in ((), ("--values",), ("--grep", "DEMO")):
        text = "\n".join(dump_lines(root, *flags)[1])
        assert "seedwords" not in text and "DEMO" not in text and "Wallet" not in text
    assert "[password text] '***'" in text or "[password text] '***'" in "\n".join(
        dump_lines(root)[1]
    )


@pytest.mark.parametrize(
    "label",
    [
        "API_KEY",
        "apiKey",
        "api-key",
        "PrivateKey",
        "private_key",
        "WIF",
        "MNEMONIC",
        "Seed phrase",
        "passphrase",
        "Recovery phrase word 3",
        "PassPhrase",
        "walletPassPhrase",
        "passWord",
        "PIN",
        "walletPin",
        "access_token",
        "authToken",
        "Bearer token",
        "Private key",
        "Token",
        "Session token",
        "Bot token",
        "API tokens",
        "Access tokens",
        "authTokens",
        "Bot tokens",
        "GitHub token",
        "GITHUB_TOKEN",
        "npm token",
        "IdToken",
        "API_KEY",
        "PINCode",
        "WIFKey",
    ],
)
def test_secret_names_are_matched_by_raw_and_normalised_form(label):
    assert a11y_common.is_secret("entry", label)


def test_ordinary_entries_are_not_secrets_but_unnamed_ones_are():
    assert not any(
        a11y_common.is_secret("entry", n)
        for n in (
            "Name",
            "Amount",
            "Address",
            "Token name",
            "Tokens",
            "Token symbol",
            "Token amount",
            "Token balance",
            "token_id",
            "TokenName",
            "Pinned",
            "Spinner",
            "Opinion",
        )
    )
    assert not a11y_common.is_secret(
        "label", "Recovery phrase"
    ) and a11y_common.is_secret("entry", "")


def test_a_frame_with_unreadable_extents_clips_everything_below_but_a_dialog_does_not():
    frame = Node("w", "frame", broken={"component"}, kids=[Node("Next")])
    dialog = Node("", "dialog", broken={"component"}, kids=[Node("Next")])
    assert reasons(tree(frame))[:3:2] == (
        ["clipped"],
        False,
    )  # and nothing is confirmed
    assert reasons(tree(dialog))[:3:2] == ([None], False)


def test_unreadable_geometry_or_action_reads_make_the_scan_incomplete():
    class NoAction(Node):
        def queryAction(self):
            raise RuntimeError("gone")

    for how, node in (
        ("click", Node("Next", broken={"component"})),
        ("invoke", NoAction("Next")),
    ):
        why, found, complete = reasons(tree(node), how)
        assert not complete and not found  # not an unusable match that shifts --nth


def test_a_bounding_parent_without_a_component_makes_the_scan_incomplete():
    """Leaves and dialogs may lack extents (egui); a frame, window or scroll pane may not."""
    frame = Node("w", "frame", missing={"component"}, kids=[Node("Next")])
    assert reasons(tree(frame))[:3:2] == (["clipped"], False)
    dialog = Node("", "dialog", missing={"component"}, kids=[Node("Next")])
    assert reasons(tree(dialog))[:3:2] == ([None], True)  # egui dialogs keep working
    leaf = Node("Next", missing={"component"})
    assert reasons(tree(leaf))[:3:2] == (["no extents"], True)
    assert not reasons(tree(Node("w", "frame", broken={"role"}, kids=[Node("Next")])))[
        2
    ]


def test_an_application_without_children_is_not_read_yet_never_gone(monkeypatch):
    assert reasons(tree())[2] is False
    monkeypatch.setattr(a11y_common, "find_app", lambda *_: tree())
    clock = Clock()
    with pytest.raises(wait_for.WaitError, match="completely"):
        args = label_args(gone=True, allow_unseen=True)
        wait_for.wait_label(PYATSPI, args, None, clock.now, clock.sleep, print)


@pytest.mark.parametrize("flag", [["--nth", "1"], ["--visible"]])
def test_dump_filter_reads_that_fail_make_nth_and_visible_refuse(flag):
    """An unreadable node must neither shift the ordinal nor vanish from a filter."""
    root = tree(Node("Next", broken={"state"}), Node("Next", box=(100, 100, 40, 20)))
    args = a11y_dump.build_parser().parse_args(["--grep", "Next", *flag])
    out, err = [], []
    assert a11y_dump.run(desk(root), args, out.append, err.append) == 2
    assert err and not any("Next" in line for line in out)


def test_dump_nth_needs_a_completely_read_tree():
    root = tree(Node("a"), Node("b", broken={"role"}), Node("c"))
    args = a11y_dump.build_parser().parse_args(["--role", "push button", "--nth", "2"])
    out, err = [], []
    assert a11y_dump.run(desk(root), args, out.append, err.append) == 2
    assert err and "--nth" in err[0] and not any("push button" in line for line in out)
    plain = a11y_dump.build_parser().parse_args(["--role", "push button"])
    assert a11y_dump.run(desk(root), plain, out.append, err.append) == 0


def test_a_match_with_unreadable_state_or_role_makes_the_scan_incomplete():
    for broken in ({"state"}, {"role"}):
        why, found, complete = reasons(tree(Node("Next", broken=broken)))
        assert (
            not complete and not found
        )  # nothing acts on, or counts, an unreadable node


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


PNG8 = make_png(8, 8)


def test_a_rectangle_off_the_image_is_empty_and_leaves_it_intact():
    out = shot.paint(PNG8, [(-9, 0, -2, 5), (0, -5, 4, -1), (20, 20, 30, 30)])
    assert shot.decode(out)[3] == shot.decode(PNG8)[3]


def test_saved_screenshot_is_masked_atomically_and_never_unmasked_on_disk(tmp_path):
    dest = tmp_path / "out.png"
    assert shot.take(dest, lambda: [(0, 0, 8, 8)], lambda: PNG8) == 1
    assert all(not any(r) for r in shot.decode(dest.read_bytes())[3])
    assert list(tmp_path.iterdir()) == [dest] and dest.stat().st_mode & 0o777 == 0o600


def test_no_mask_saves_the_capture_as_is(tmp_path):
    shot.take(tmp_path / "o.png", None, lambda: PNG8)
    assert (tmp_path / "o.png").read_bytes() == PNG8


def test_a_failed_masking_leaves_no_file_and_never_overwrites_a_non_png(tmp_path):
    def boom():
        raise shot.ShotError("tree unreadable")

    dest = tmp_path / "out.png"
    for find, capture in ((boom, lambda: PNG8), (lambda: [], lambda: b"junk")):
        with pytest.raises(
            shot.ShotError
        ):  # a masked-mode capture is validated even with no rectangles
            shot.take(dest, find, capture)
    assert list(tmp_path.iterdir()) == []
    dest.write_text("precious")
    with pytest.raises(shot.ShotError):
        shot.take(dest, lambda: [], lambda: PNG8)
    assert dest.read_text() == "precious"


def test_a_tree_that_moves_during_the_capture_is_retried_once_then_refused(tmp_path):
    reads = iter([[(0, 0, 1, 1)], [(2, 2, 3, 3)], [(2, 2, 3, 3)], [(2, 2, 3, 3)]])
    assert shot.take(tmp_path / "a.png", lambda: next(reads), lambda: PNG8) == 1
    moving = iter([[(i, i, i + 1, i + 1)] for i in range(9)])
    with pytest.raises(shot.ShotError, match="changed"):
        shot.take(tmp_path / "b.png", lambda: next(moving), lambda: PNG8)
    assert not (tmp_path / "b.png").exists()


def rects_of(*kids, roles=(), patterns=()):
    return shot.secret_rects(desk(tree(*kids)), set(roles), patterns)


def test_secret_rects_masks_passwords_unnamed_and_secret_named_entries_by_default():
    got = rects_of(
        Node("", "password text", box=(1, 2, 3, 4)), Node("", "entry", box=(5, 6, 7, 8)),
        Node("API_KEY", "entry", box=(9, 9, 2, 2)), Node("PrivateKey", "text", box=(20, 20, 2, 2)),
        Node("Name", "entry", box=(50, 50, 5, 5)), Node("Go", box=(60, 60, 5, 5)),
    )  # fmt: skip
    assert got == [(1, 2, 4, 6), (5, 6, 12, 14), (9, 9, 11, 11), (20, 20, 22, 22)]


def test_secret_rects_adds_the_requested_roles_and_labels_and_skips_hidden_nodes():
    kids = [
        Node("x", "label", box=(1, 1, 2, 2)),
        Node("Go", box=(5, 5, 2, 2)),
        Node("", "entry", showing=False),
    ]
    assert rects_of(*kids, roles=["label"], patterns=[re.compile("^go$", re.I)]) == [
        (1, 1, 3, 3),
        (5, 5, 7, 7),
    ]


@pytest.mark.parametrize(
    "tree_",
    [
        tree(
            Node("", "password text", box=(0, 0, 0, 0))
        ),  # a secret that cannot be located
        tree(Node("", "password text", broken={"state"})),
        tree(Node("ok", broken={"role"})),
        tree(),  # no node but the application itself: accessibility is not there
        tree(Node("ok", role="")),  # a node without a role cannot be classified
    ],
)
def test_secret_rects_fails_closed(tree_):
    with pytest.raises(shot.ShotError):
        shot.secret_rects(desk(tree_), set(), [])
    with pytest.raises(shot.ShotError):
        shot.secret_rects(desk(), set(), [])  # no application at all


def test_secret_rects_refuses_an_empty_app_next_to_a_populated_one():
    with pytest.raises(shot.ShotError):
        shot.secret_rects(desk(tree(Node("Go")), tree()), set(), [])


def test_secret_rects_refuses_a_visible_window_without_an_accessibility_app():
    app = tree(Node("Go"))
    app.pid = 7
    assert shot.secret_rects(desk(app), set(), [], windows={7}) == []
    with pytest.raises(shot.ShotError, match="no accessibility"):
        shot.secret_rects(desk(app), set(), [], windows={7, 9})


def result(out, err, code):
    return SimpleNamespace(stdout=out, stderr=err, returncode=code)


def fake_xdotool(monkeypatch, search, pids=None):
    def run(argv, **_kw):
        if argv[1] == "search":
            return search
        pid = (pids or {}).get(argv[2])
        if pid:
            return result(f"{pid}\n", "", 0)
        return result("", f"window {argv[2]} has no pid associated with it.", 1)

    monkeypatch.setattr(subprocess, "run", run)


def test_window_pids_distinguish_no_windows_from_an_enumeration_failure(monkeypatch):
    fake_xdotool(
        monkeypatch, result("1 2 3", "", 0), {"1": 10, "2": 11}
    )  # 3: no _NET_WM_PID
    assert shot.window_pids() == {10, 11} and shot.window_pids(ignore=[11]) == {10}
    fake_xdotool(monkeypatch, result("", "", 1))
    assert shot.window_pids() == set()  # xdotool's "no window"
    for bad in (result("", "Can't open display", 1), result("", "", 2)):
        fake_xdotool(monkeypatch, bad)
        with pytest.raises(shot.ShotError, match="search failed"):
            shot.window_pids()
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("no xdotool"))
    )
    with pytest.raises(shot.ShotError):
        shot.window_pids()


@pytest.mark.parametrize(
    "failure",
    [
        result("", "", 2),
        result("", "X Error of failed request:  BadWindow", 1),
        result("", "", 1),  # an unexplained failure is not the known "no pid" message
        OSError("xdotool vanished"),
        subprocess.TimeoutExpired("xdotool", 10),
    ],
)
def test_a_failing_pid_lookup_of_one_window_refuses_the_shot(monkeypatch, failure):
    def run(argv, **_kw):
        if argv[1] == "search":
            return result("1 2", "", 0)
        if argv[2] == "2":
            if isinstance(failure, Exception):
                raise failure
            return failure
        return result("10\n", "", 0)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(shot.ShotError):
        shot.window_pids()


def test_shot_run_checks_visible_windows_against_the_accessibility_apps(
    state_dir, monkeypatch
):
    app = tree(Node("Go"))
    app.pid = 7
    monkeypatch.setitem(sys.modules, "pyatspi", desk(app))
    monkeypatch.setattr(os, "environ", dict(os.environ))  # bind() rewrites it
    monkeypatch.setattr(shot, "take", lambda dest, find, *rest: find())
    args = SimpleNamespace(no_mask=False, mask_label=[], mask_role=[], file="x.png")
    st = fake_session(state_dir, "a")
    monkeypatch.setattr(shot, "window_pids", lambda ignore: {7})
    assert shot.run(st, args) == 0
    monkeypatch.setattr(shot, "window_pids", lambda ignore: {7, 99})
    with pytest.raises(shot.ShotError, match="no accessibility app"):
        shot.run(st, args)  # the windows reach the check: it is not dead code


def test_grab_accepts_only_png_output(monkeypatch):
    def run_with(out, code=0):
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *a, **k: SimpleNamespace(stdout=out, returncode=code),
        )
        return shot.grab

    assert run_with(PNG8)() == PNG8
    for out, code in ((b"junk", 0), (PNG8, 1)):
        with pytest.raises(shot.ShotError):
            run_with(out, code)()


def test_shot_installs_a_sigterm_handler_that_runs_the_cleanup(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        session.signal, "signal", lambda sig, fn: seen.update({sig: fn})
    )
    monkeypatch.setattr(session, "resolve", lambda _n: {})
    monkeypatch.setattr(shot, "run", lambda st, a: 0)
    assert session.cmd_shot(SimpleNamespace(session="a")) == 0
    with pytest.raises(SystemExit):
        seen[session.signal.SIGTERM]()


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
        refused = cli(state_dir, "shot", str(png), "--session", "shots")
        assert (
            refused.returncode == 2 and not png.exists()
        )  # no app: nothing can be masked
        done = cli(state_dir, "shot", str(png), "--session", "shots", "--no-mask")
        assert done.returncode == 0, done.stderr
        assert shot.decode(png.read_bytes())[:2] == (800, 600)
        assert cli(state_dir, "window", "999999", "--session", "shots").returncode == 2
    finally:
        cli(state_dir, "stop", "--session", "shots", "--grace", "1")
