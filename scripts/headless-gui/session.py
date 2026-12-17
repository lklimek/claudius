#!/usr/bin/env python3
"""Private headless GUI session: own Xvfb + openbox + private D-Bus (own AT-SPI bus).

  session.py check | start [--name N (default: default)] [--size WxH[xD]]
  session.py env|status|stop [--grace S]|run ...|shot FILE|window PID|close PID --session NAME
  session.py run [--detach [--log F]] [--isolate HOME] [--env K=V]... -- CMD...
  session.py shot FILE [--mask-role R]... [--mask-label RE]... [--no-mask]
  session.py window PID [--size WxH] | close PID [--timeout S]

Every command but check/start needs --session NAME or HEADLESS_GUI_SESSION: a
sole session is never implied (it may be another task's).
Exit: 0 ok, 1 no live session, 2 error; `run`: the command's status (a signal N
gives 128+N), 125 for run's own failures. Guards against accidents, not hostile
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
OWN_FAILURE = 125  # `run` exit code for its own failures, never a command's status
TOOLS = dict(  # binary -> apt package
    Xvfb="xvfb", openbox="openbox", gdbus="libglib2.0-bin", xdotool="xdotool",
    scrot="scrot", xclip="xclip", **{"dbus-daemon": "dbus-daemon"},
)  # fmt: skip
# Variables that would point a child at the caller's desktop, bus or compositor:
# matched case-insensitively by exact name or prefix.
DESKTOP_NAMES = set(
    """DISPLAY XAUTHORITY SESSION_MANAGER DESKTOP_STARTUP_ID GSETTINGS_BACKEND
    GDK_BACKEND SDL_VIDEODRIVER WINIT_UNIX_BACKEND""".split()
)
DESKTOP_PREFIXES = (
    "WAYLAND", "WAYFIRE", "SWAY", "I3", "NIRI", "MIR_", "BSPWM", "HYPRLAND", "KDE_",
    "XDG_", "DBUS_", "AT_SPI", "QT_QPA",
)  # fmt: skip


class SessionError(Exception):
    """User-facing failure: exit 2."""


class NoSession(SessionError):
    """No live session: exit 1."""


# ------------------------------------------------------------------ helpers


def is_desktop_var(name: str) -> bool:
    name = name.upper()
    return name in DESKTOP_NAMES or name.startswith(DESKTOP_PREFIXES)


def check_final_env(env: dict, pinned: dict) -> None:
    """Refuse a child environment that holds a desktop variable other than the session's own."""
    bad = sorted(k for k, v in env.items() if is_desktop_var(k) and pinned.get(k) != v)
    if bad:
        raise SessionError(f"environment would reach the caller's desktop: {bad}")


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
    """The named session: NAME, else $HEADLESS_GUI_SESSION. Never "the only one"."""
    name = os.environ.get(SESSION_ENV) if name is None else name
    if name is None:
        raise SessionError(
            "no session named: pass --session NAME or set " + SESSION_ENV
        )
    sdir(name)  # validates the name; an empty one is an error
    st = load(name)
    if not st or (live_only and not is_live(st)):
        raise NoSession(f"no live session {name!r} (start one: session.py start)")
    return st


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
        STATE_ENV: str(
            base_dir()
        ),  # nested helpers bind to this session, not a same-named one
    }


def app_env(st: dict, isolate: str | None, extra: list[str]) -> dict[str, str]:
    """An app's environment: the caller's minus desktop variables, or minimal with --isolate."""
    env = clean_env()
    if isolate is not None:  # an empty value is an error, not "omitted"
        if not os.path.isabs(isolate) or not os.path.isdir(isolate):
            raise SessionError(
                f"--isolate {isolate!r}: need an existing absolute directory"
            )
        env = {k: os.environ[k] for k in ("PATH", "LANG") if k in os.environ}
        env.update(HOME=isolate, BROWSER="/bin/true")
    return {**env, **parse_env_pairs(extra), **session_vars(st)}


def read_apps(name: str) -> list:
    """[pid, start_time] of every app `run` started (dead ones are filtered by alive())."""
    try:
        lines = (sdir(name) / "apps").read_text().splitlines()
    except OSError:
        return []
    return [[int(p[0]), p[1]] for p in map(str.split, lines) if len(p) == 2]


# ------------------------------------------------------------------ start


def died(what: str, proc) -> SessionError:
    """The failure of an exited infrastructure process, with the tail of its log
    (teardown deletes the log, so it is read now)."""
    try:
        tail = proc.log.read_text(errors="replace").strip().splitlines()[-8:]
    except OSError:
        tail = []
    return SessionError("\n".join([f"{what}: process exited", *tail]))


def wait_until(check, timeout: float, what: str, proc=None):
    """Poll check() until truthy; fail when proc exits or timeout passes."""
    deadline = time.monotonic() + timeout
    while not (value := check()):
        if proc is not None and proc.poll() is not None:
            raise died(what, proc)
        if time.monotonic() > deadline:
            raise SessionError(f"{what}: not ready after {timeout:g}s")
        time.sleep(0.1)
    return value


def spawn(st: dict, key: str, argv: list[str], env: dict, **kw):
    """Start an infrastructure process in its own session and record it."""
    own = (
        "DISPLAY",
        "DBUS_SESSION_BUS_ADDRESS",
        "XDG_RUNTIME_DIR",
        "GSETTINGS_BACKEND",
    )
    check_final_env(env, {k: env[k] for k in own if k in env})
    path = sdir(st["name"]) / f"{key}.log"
    with path.open("ab") as log:
        stdio = dict(stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        proc = subprocess.Popen(argv, env=env, start_new_session=True, **stdio, **kw)
    proc.log = path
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
        if not (number := pipe.readline().strip()):  # EOF: Xvfb exited before reporting
            raise died("Xvfb", xvfb)
        st["display"] = env["DISPLAY"] = ":" + number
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
    cmd = a.cmd[1:] if a.cmd[:1] == ["--"] else a.cmd
    if not cmd:
        raise SessionError("run: no command (usage: run [options] -- CMD...)")
    st = resolve(a.session)
    env, out = app_env(st, a.isolate, a.env), None
    check_final_env(
        env, session_vars(st)
    )  # against values built afresh from the record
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
        code = proc.wait()
        return 128 - code if code < 0 else code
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
    if not os.environ.get(STATE_ENV):
        try:
            base_dir().rmdir()  # the default state dir, once the last session is gone
        except OSError:
            pass
    print(f"stopped {st['name']}")
    return 0


def xdotool(env: dict, *args: str, check: bool = True):
    try:
        done = subprocess.run(
            ["xdotool", *args], env=env, capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SessionError(f"xdotool {args[0]}: {e}") from e
    if check and done.returncode:
        raise SessionError(f"xdotool {args[0]} failed: {done.stderr.strip()}")
    return done


def parent_pid(pid: int) -> int:
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return 0


def check_ours(st: dict, pid: int) -> None:
    """pid must be an app `run` recorded for this session, or a descendant of one."""
    mine = {e[0] for e in read_apps(st["name"]) if alive(e)}
    p = pid
    while p > 1 and p not in mine:
        p = parent_pid(p)
    if p <= 1:
        raise SessionError(
            f"pid {pid} was not started by `run` in session {st['name']!r}"
        )


def find_window(env: dict, pid: int, timeout: float) -> str:
    """The largest visible window of pid; waits for one, stops early when pid exits."""
    ident, deadline = start_time(pid), time.monotonic() + timeout
    if ident is None:
        raise SessionError(f"pid {pid} is not running")
    while True:
        search = xdotool(env, "search", "--onlyvisible", "--pid", str(pid), check=False)
        wins = search.stdout.split()
        if wins:
            sizes = {}
            for w in wins:
                g = xdotool(env, "getwindowgeometry", "--shell", w).stdout.split()
                geo = dict(x.split("=", 1) for x in g if "=" in x)
                sizes[w] = int(geo.get("WIDTH", 0)) * int(geo.get("HEIGHT", 0))
            return max(sizes, key=sizes.get)
        if not alive([pid, ident]):
            raise SessionError(f"pid {pid} exited before showing a window")
        if time.monotonic() > deadline:
            raise SessionError(f"no window of pid {pid} after {timeout:g}s")
        time.sleep(0.5)


def cmd_window(a) -> int:
    """Wait for the app's window, size and place it inside the screen, activate it."""
    st = resolve(a.session)
    env = clean_env() | session_vars(st)
    if a.size and not re.fullmatch(r"\d+x\d+", a.size):
        raise SessionError(f"bad --size {a.size!r}: use WxH")
    check_ours(st, a.pid)
    w, h = (
        a.size.split("x")
        if a.size
        else (int(n) - 20 for n in st["size"].split("x")[:2])
    )
    win = find_window(env, a.pid, a.timeout)
    xdotool(env, "windowsize", win, str(w), str(h), "windowmove", win, "10", "0")
    xdotool(env, "windowactivate", "--sync", win)
    print(f"window={win} size={w}x{h}")
    return 0


def cmd_close(a) -> int:
    """Close the app's window like a user (Alt+F4), wait for the process; never kills."""
    st = resolve(a.session)
    env, ident = clean_env() | session_vars(st), start_time(a.pid)
    if ident is None:
        print(f"pid {a.pid} already exited")
        return 0
    check_ours(st, a.pid)
    win = find_window(env, a.pid, 5)
    xdotool(env, "windowactivate", "--sync", win, "key", "--clearmodifiers", "alt+F4")
    t0 = time.monotonic()
    while alive([a.pid, ident]) and time.monotonic() - t0 < a.timeout:
        time.sleep(0.2)
    if alive([a.pid, ident]):
        print(
            f"pid {a.pid} still running {a.timeout:g}s after the close request (not killed)"
        )
        return 1
    print(f"pid {a.pid} exited {time.monotonic() - t0:.1f}s after the close request")
    return 0


def cmd_shot(a) -> int:
    """Screenshot with secrets painted over, written atomically (see shot.py)."""
    import shot  # needs the a11y tools: loaded only here

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # run the cleanup in take()
    try:
        return shot.run(resolve(a.session), a)
    except shot.ShotError as e:
        raise SessionError(str(e)) from e


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = ap.add_subparsers(dest="command", required=True)

    def add(name, fn, session=True):
        p = sub.add_parser(name, allow_abbrev=False)  # --n must not become --no-mask
        p.set_defaults(fn=fn)
        if session:
            p.add_argument("--session", help=f"session name (or ${SESSION_ENV})")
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
    p = add("shot", cmd_shot)
    p.add_argument("file")
    p.add_argument("--mask-role", action="append", default=[], metavar="ROLE")
    p.add_argument("--mask-label", action="append", default=[], metavar="REGEX")
    p.add_argument("--no-mask", action="store_true", help="skip the secret masking")
    p = add("window", cmd_window)
    p.add_argument("pid", type=int)
    p.add_argument("--size", help="WxH (default: the screen minus 20 pixels)")
    p.add_argument("--timeout", type=float, default=60)
    p = add("close", cmd_close)
    p.add_argument("pid", type=int)
    p.add_argument("--timeout", type=float, default=60)
    p = add("stop", cmd_stop)
    p.add_argument(
        "--grace", type=float, default=DEFAULT_GRACE, help="seconds for apps"
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as e:  # argparse already printed the usage error
        raise SystemExit(OWN_FAILURE if argv[:1] == ["run"] and e.code == 2 else e.code)
    try:
        return args.fn(args)
    except (SessionError, OSError) as e:
        print(f"session.py: {e}", file=sys.stderr)
        if args.command == "run":
            return OWN_FAILURE
        return 1 if isinstance(e, NoSession) else 2


if __name__ == "__main__":
    sys.exit(main())
