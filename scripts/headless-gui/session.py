#!/usr/bin/env python3
"""Private headless GUI session: own Xvfb + openbox + private D-Bus (own AT-SPI bus).

  session.py check | start [--name N] [--size WxH[xD]] | env | status | stop [--grace S]
  session.py run [--detach [--log F]] [--isolate HOME] [--env K=V]... -- CMD...
  (env, status, stop, run take --session NAME; default: the only session)

Exit: 0 ok, 1 no live session, 2 error. Guards against accidents, not hostile
processes: a free display number, private buses, no inherited desktop variables,
and `stop` ends only processes recorded in the session's state (pid + start
time): apps first (SIGTERM, grace, SIGKILL), then the infrastructure.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SESSION_ENV = "HEADLESS_GUI_SESSION"
STATE_ENV = "HEADLESS_GUI_HOME"  # overrides the state directory
DEFAULT_SIZE = "1280x800x24"
DEFAULT_GRACE = 60.0
TOOLS = dict(  # binary -> apt package
    Xvfb="xvfb", openbox="openbox", gdbus="libglib2.0-bin", xdotool="xdotool",
    scrot="scrot", xclip="xclip", **{"dbus-daemon": "dbus-daemon"},
)  # fmt: skip
# Variables that would point a child at the caller's desktop, bus or compositor.
DESKTOP_VARS = set(
    """DISPLAY WAYLAND_DISPLAY WAYLAND_SOCKET XAUTHORITY XDG_RUNTIME_DIR
    XDG_ACTIVATION_TOKEN XDG_SEAT XDG_VTNR SESSION_MANAGER DESKTOP_STARTUP_ID
    SWAYSOCK I3SOCK NIRI_SOCKET MIR_SOCKET BSPWM_SOCKET GSETTINGS_BACKEND
    GDK_BACKEND QT_QPA_PLATFORM SDL_VIDEODRIVER WINIT_UNIX_BACKEND""".split()
)
DESKTOP_PREFIXES = ("XDG_SESSION_", "DBUS_", "AT_SPI_", "HYPRLAND_", "KDE_")


class SessionError(Exception):
    """User-facing failure: exit 2."""


class NoSession(SessionError):
    """No live session: exit 1."""


# ------------------------------------------------------------------ helpers


def is_desktop_var(name: str) -> bool:
    return name in DESKTOP_VARS or name.startswith(DESKTOP_PREFIXES)


def clean_env() -> dict[str, str]:
    """The caller's environment without its desktop variables."""
    return {k: v for k, v in os.environ.items() if not is_desktop_var(k)}


def parse_size(size: str) -> str:
    m = re.fullmatch(r"(\d{3,5})x(\d{3,5})(?:x(8|16|24|32))?", size)
    if not m:
        raise SessionError(f"bad --size {size!r}: use WxH or WxHxDEPTH, e.g. 1280x800")
    return f"{m[1]}x{m[2]}x{m[3] or 24}"


def parse_env_pairs(items: list[str]) -> dict[str, str]:
    if any(not re.match(r"[A-Za-z_]\w*=", i) for i in items):
        raise SessionError("bad --env: use KEY=VALUE")
    pairs = dict(i.split("=", 1) for i in items)
    if any(is_desktop_var(k) for k in pairs):
        raise SessionError("--env cannot set display, bus or desktop variables")
    return pairs


def dbus_address(path: Path) -> str:
    """unix:path= address with every byte outside the D-Bus 'optionally escaped' set %-encoded."""
    safe = set(b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_/.\\")
    return "unix:path=" + "".join(
        chr(b) if b in safe else f"%{b:02x}" for b in os.fsencode(path)
    )


def start_time(pid: int) -> str | None:
    """Process start time (clock ticks since boot): with the pid, its identity."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    fields = stat[stat.rindex(")") + 2 :].split()  # fields[0] is the state
    return None if fields[0] in "ZX" else fields[19]


def succeeds(argv: list[str], env: dict) -> bool:
    return subprocess.run(argv, env=env, capture_output=True).returncode == 0


def alive(entry) -> bool:
    """entry = [pid, start_time] recorded at spawn: true only for that same process."""
    return bool(entry) and start_time(entry[0]) == entry[1]


def terminate(entries: list, grace: float) -> None:
    """SIGTERM the recorded processes' groups (each leads one), wait, then SIGKILL."""

    def send(sig):
        for e in entries:
            if alive(e):
                try:
                    os.killpg(e[0], sig)
                except (ProcessLookupError, PermissionError):
                    pass

    send(signal.SIGTERM)
    deadline = time.monotonic() + grace
    while any(alive(e) for e in entries) and time.monotonic() < deadline:
        time.sleep(0.1)
    send(signal.SIGKILL)


# ------------------------------------------------------------------ state


def base_dir() -> Path:
    base = Path(
        os.environ.get(STATE_ENV)
        or Path(tempfile.gettempdir()) / f"headless-gui-{os.getuid()}"
    ).resolve()
    if base == Path(os.environ.get("XDG_RUNTIME_DIR", "/nonexistent")).resolve():
        raise SessionError("the state directory must not be the desktop's runtime dir")
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    return base


def sdir(name: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}", name):
        raise SessionError(f"bad session name {name!r}: 1-32 of A-Z a-z 0-9 . _ -")
    return base_dir() / name


def load(name: str) -> dict | None:
    """The session record of that name, or None when the directory holds none of ours."""
    try:
        st = json.loads((sdir(name) / "session.json").read_text())
    except (OSError, ValueError, SessionError):
        return None
    ok = isinstance(st, dict) and st.get("name") == name
    return st if ok and isinstance(st.get("procs"), dict) else None


def save(st: dict) -> None:
    d = sdir(st["name"])
    (d / "session.tmp").write_text(json.dumps(st))
    (d / "session.tmp").replace(d / "session.json")


def is_live(st: dict | None) -> bool:
    return bool(st) and all(alive(st["procs"].get(k)) for k in ("xvfb", "dbus"))


def resolve(name: str | None, live_only: bool = True) -> dict:
    """The named session, else $HEADLESS_GUI_SESSION, else the only existing one."""
    name = name or os.environ.get(SESSION_ENV)
    if name:
        sdir(name)  # validates the name
        found = [load(name)]
    else:
        found = [load(p.name) for p in sorted(base_dir().glob("*/"))]
    found = [s for s in found if s and (is_live(s) or not live_only)]
    if not found:
        raise NoSession(f"no live session {name or ''} (start one: session.py start)")
    if len(found) > 1:
        names = ", ".join(s["name"] for s in found)
        raise SessionError(f"several sessions ({names}): pass --session NAME")
    return found[0]


def session_vars(st: dict) -> dict[str, str]:
    """The variables that put a process on this session's display and buses."""
    return {
        "DISPLAY": st["display"],
        "DBUS_SESSION_BUS_ADDRESS": st["bus"],
        "XDG_RUNTIME_DIR": str(sdir(st["name"]) / "run"),
        "GSETTINGS_BACKEND": "memory",
        "QT_ACCESSIBILITY": "1",
        "GDK_BACKEND": "x11",
        "QT_QPA_PLATFORM": "xcb",
        "SDL_VIDEODRIVER": "x11",
        "WINIT_UNIX_BACKEND": "x11",
        SESSION_ENV: st["name"],
    }


def app_env(st: dict, isolate: str | None, extra: list[str]) -> dict[str, str]:
    """An app's environment: the caller's minus desktop variables, or minimal with --isolate."""
    env = clean_env()
    if isolate:
        home = Path(isolate).resolve()
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        env = {k: os.environ[k] for k in ("PATH", "LANG") if k in os.environ}
        env.update(HOME=str(home), BROWSER="/bin/true")
    return {**env, **parse_env_pairs(extra), **session_vars(st)}


def read_apps(name: str) -> list:
    """[pid, start_time] of every app `run` started (dead ones are filtered by alive())."""
    try:
        lines = (sdir(name) / "apps").read_text().splitlines()
    except OSError:
        return []
    return [[int(p[0]), p[1]] for p in map(str.split, lines) if len(p) == 2]


# ------------------------------------------------------------------ start


def wait_until(check, timeout: float, what: str, proc=None):
    """Poll check() until truthy; fail when proc exits or timeout passes."""
    deadline = time.monotonic() + timeout
    while not (value := check()):
        if proc is not None and proc.poll() is not None:
            raise SessionError(
                f"{what}: process exited (see its log in the session dir)"
            )
        if time.monotonic() > deadline:
            raise SessionError(f"{what}: not ready after {timeout:g}s")
        time.sleep(0.1)
    return value


def spawn(st: dict, key: str, argv: list[str], env: dict, **kw):
    """Start an infrastructure process in its own session and record it."""
    with (sdir(st["name"]) / f"{key}.log").open("ab") as log:
        stdio = dict(stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        proc = subprocess.Popen(argv, env=env, start_new_session=True, **stdio, **kw)
    st["procs"][key] = [proc.pid, start_time(proc.pid)]
    save(st)
    return proc


def enable_a11y(env: dict) -> bool:
    """Turn the a11y bus on; the first call also starts it (at-spi2-core)."""

    call = "gdbus call --session --dest org.a11y.Bus --object-path /org/a11y/bus"
    call += " --method org.freedesktop.DBus.Properties.Set org.a11y.Status"
    try:
        for flag in ("ScreenReaderEnabled", "IsEnabled"):
            argv = [*call.split(), flag, "<true>"]
            wait_until(lambda: succeeds(argv, env), 10, "accessibility bus")
    except SessionError:
        return False
    return True


def teardown(st: dict, grace: float = DEFAULT_GRACE) -> None:
    """Stop the session's recorded processes (apps first), delete its directory."""
    procs = st["procs"]
    terminate(read_apps(st["name"]), grace)
    terminate([procs[k] for k in ("openbox", "dbus") if k in procs], min(grace, 5))
    terminate([procs[k] for k in ("xvfb",) if k in procs], min(grace, 5))
    shutil.rmtree(sdir(st["name"]), ignore_errors=True)


def build(st: dict, size: str) -> None:
    d = sdir(st["name"])
    for sub in ("home", "run"):
        (d / sub).mkdir(mode=0o700)
    env = clean_env()
    env.update(HOME=str(d / "home"), XDG_RUNTIME_DIR=str(d / "run"))
    env["GSETTINGS_BACKEND"] = "memory"
    # -displayfd: Xvfb picks a free display number itself and reports it.
    r, w = os.pipe()
    argv = ["Xvfb", "-displayfd", str(w), "-screen", "0", size, "-nolisten", "tcp"]
    xvfb = spawn(st, "xvfb", argv, env, pass_fds=(w,))
    os.close(w)
    with os.fdopen(r) as pipe:
        wait_until(lambda: select.select([pipe], [], [], 0.1)[0], 15, "Xvfb", xvfb)
        st["display"] = env["DISPLAY"] = ":" + pipe.readline().strip()
    # dbus-daemon follows Xvfb: the a11y bus launcher it activates needs DISPLAY.
    st["bus"] = env["DBUS_SESSION_BUS_ADDRESS"] = dbus_address(d / "bus")
    dbus = spawn(
        st,
        "dbus",
        ["dbus-daemon", "--session", "--nofork", f"--address={st['bus']}"],
        env,
    )
    wait_until(lambda: (d / "bus").exists(), 10, "session bus", dbus)
    openbox = spawn(st, "openbox", ["openbox", "--sm-disable"], env)

    # An EWMH window manager publishes the desktop count once it is up.
    wait_until(
        lambda: succeeds(["xdotool", "get_num_desktops"], env), 10, "openbox", openbox
    )
    st["a11y"] = enable_a11y(env)
    save(st)


def cmd_start(a) -> int:
    size, d = parse_size(a.size), sdir(a.name)
    missing = missing_tools()
    if missing:
        raise SessionError(f"missing tools, install: sudo apt-get install {missing}")
    st = {"name": a.name, "size": size, "procs": {}, "display": "", "bus": ""}
    try:
        d.mkdir(mode=0o700)
    except FileExistsError:
        old = load(a.name)
        if old is None:  # never delete a directory this tool did not create
            raise SessionError(f"{d} exists and is not a session: remove it by hand")
        if any(alive(e) for e in old["procs"].values()):
            raise SessionError(f"session {a.name!r} is running: pick another --name")
        teardown(old)  # leftovers of a dead session
        d.mkdir(mode=0o700)
    save(st)  # the record marks the directory as ours from the start
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    try:
        build(st, size)
    except BaseException:
        teardown(st, grace=1)  # a failed start leaves nothing behind
        raise
    print(f"started {a.name}: DISPLAY={st['display']} size={size} a11y={st['a11y']}")
    if not st["a11y"]:
        print("warning: accessibility bus not enabled (at-spi2-core?)", file=sys.stderr)
    if re.search(
        r"[^A-Za-z0-9/._-]", str(d)
    ):  # at-spi puts the path unescaped in its address
        print(
            "warning: apps may not reach the a11y bus: plain state path advised",
            file=sys.stderr,
        )
    return 0


# ------------------------------------------------------------------ other commands


def missing_tools() -> str:
    pkgs = {pkg for tool, pkg in TOOLS.items() if not shutil.which(tool)}
    launchers = (
        "/usr/libexec/at-spi-bus-launcher",
        "/usr/lib/at-spi2-core/at-spi-bus-launcher",
    )
    if not any(Path(p).exists() for p in launchers):
        pkgs.add("at-spi2-core")
    if importlib.util.find_spec("pyatspi") is None:
        pkgs.add("python3-pyatspi")
    return " ".join(sorted(pkgs))


def cmd_check(_) -> int:
    missing = missing_tools()
    print(f"missing: sudo apt-get install {missing}" if missing else "ok")
    return 2 if missing else 0


def cmd_run(a) -> int:
    st = resolve(a.session)
    cmd = a.cmd[1:] if a.cmd[:1] == ["--"] else a.cmd
    if not cmd:
        raise SessionError("run: no command (usage: run [options] -- CMD...)")
    env, out = app_env(st, a.isolate, a.env), None
    if a.detach:
        out = open(a.log or sdir(st["name"]) / f"app-{time.time_ns()}.log", "ab")
    stdin = subprocess.DEVNULL if a.detach else None
    try:
        proc = subprocess.Popen(
            cmd, env=env, stdin=stdin, stdout=out, stderr=out, start_new_session=True
        )
    except OSError as e:
        raise SessionError(f"cannot start {cmd[0]!r}: {e}") from e
    with (sdir(st["name"]) / "apps").open("a") as f:  # `stop` ends what is listed here
        f.write(f"{proc.pid} {start_time(proc.pid)}\n")
    if a.detach:
        print(f"pid={proc.pid} log={out.name}")
        return 0
    try:
        return proc.wait()
    except KeyboardInterrupt:
        terminate([[proc.pid, start_time(proc.pid)]], 5)
        return 130


def cmd_env(a) -> int:
    keep = session_vars(resolve(a.session))
    for name in sorted(n for n in os.environ if is_desktop_var(n) and n not in keep):
        print(f"unset {name}")
    for k, v in keep.items():
        print(f"export {k}={shlex.quote(v)}")
    return 0


def cmd_status(a) -> int:
    st = resolve(a.session)
    apps = sum(alive(e) for e in read_apps(st["name"]))
    print(
        f"{st['name']}: DISPLAY={st['display']} size={st['size']} "
        f"a11y={st['a11y']} apps={apps} bus={st['bus']}"
    )
    return 0


def cmd_stop(a) -> int:
    st = resolve(a.session, live_only=False)  # also cleans up a half-dead session
    teardown(st, a.grace)
    print(f"stopped {st['name']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = ap.add_subparsers(dest="command", required=True)

    def add(name, fn, session=True):
        p = sub.add_parser(name)
        p.set_defaults(fn=fn)
        if session:
            p.add_argument("--session", help="session name (default: the only one)")
        return p

    add("check", cmd_check, session=False)
    p = add("start", cmd_start, session=False)
    p.add_argument("--name", default="default")
    p.add_argument("--size", default=DEFAULT_SIZE)
    p = add("run", cmd_run)
    p.add_argument("--detach", action="store_true")
    p.add_argument("--log", help="log file of a detached app")
    p.add_argument("--isolate", metavar="HOME", help="minimal environment, HOME=DIR")
    p.add_argument("--env", action="append", default=[], metavar="K=V")
    p.add_argument("cmd", nargs=argparse.REMAINDER)
    add("env", cmd_env)
    add("status", cmd_status)
    p = add("stop", cmd_stop)
    p.add_argument(
        "--grace", type=float, default=DEFAULT_GRACE, help="seconds for apps"
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except (SessionError, OSError) as e:
        print(f"session.py: {e}", file=sys.stderr)
        return 1 if isinstance(e, NoSession) else 2


if __name__ == "__main__":
    sys.exit(main())
