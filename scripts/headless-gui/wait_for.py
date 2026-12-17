#!/usr/bin/env python3
"""Wait for a GUI state instead of sleeping. Exit 0 reached, 1 timeout, 2 error.

  wait_for.py --app NAME --label REGEX [--gone | --click]
  wait_for.py --screen-change [--region X,Y,W,H]
  wait_for.py --screen-stable SECS [--region X,Y,W,H]

--label        wait until an accessible label/text matching REGEX (case-insensitive)
               appears, or with --gone disappears (a fully read tree is needed to
               confirm); --click then clicks the center of the first showing,
               non-empty match inside the screen and its window
--screen-change  the screen (or region) differs from now
--screen-stable  the screen (or region) stays unchanged for SECS
--app NAME     AT-SPI application name substring (or env A11Y_APP)
--session NAME headless session (default: the only one); --timeout S (60);
               --interval S (1.0)

Prints the first match as `FOUND [role] 'label' center=(x,y) after T`. Animations
keep --screen-* from settling: prefer --label. Needs python3-pyatspi; scrot for
--screen-*, xdotool for --click.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import a11y_common as common  # noqa: E402

HOVER = 0.3  # pointer-move frame before a click (immediate-mode toolkits)


class WaitError(Exception):
    """Exit 2: the wait cannot be carried out."""


def find_label(pyatspi, root, rx, click=False):
    """Depth-first search under root for a label matching rx.

    Returns (hit, complete): hit is (role, label, center|None) or None; complete is
    False when some node could not be read, so absence is not confirmed. With
    click, matches that are hidden, empty or outside the screen or their window
    are skipped.
    """
    complete = True
    stack = [(root, None)]
    while stack:
        node, clip = stack.pop()
        kids, kids_ok = common.children(node)
        complete = complete and kids_ok
        try:
            label = common.label_of(node, strict=True)
        except common.ReadIncomplete:
            label, complete = "", False
        if label and rx.search(label):
            geo = common.geometry(pyatspi, node)
            center = (
                common.clickable(pyatspi, node, clip) if click else geo and geo[4:6]
            )
            if center or not click:
                try:
                    role = node.getRoleName()
                except Exception:
                    role = "?"
                return (role, label, center), complete
        kid_clip = common.clip_for_children(pyatspi, node, clip) if click else None
        stack.extend((k, kid_clip) for k in reversed(kids))
    return None, complete


def wait_label(pyatspi, args, click, now=time.monotonic, sleep=time.sleep, out=print):
    try:
        rx = re.compile(args.label, re.I)
    except re.error as e:
        raise WaitError(f"bad --label regex: {e}") from e
    start = now()
    deadline = start + args.timeout
    seen_app = ever_complete = False
    while True:
        app = common.find_app(pyatspi, args.app)
        if app is not None:
            seen_app = True
            hit, complete = find_label(pyatspi, app, rx, args.click)
            ever_complete = ever_complete or complete
            if args.gone and hit is None and complete:
                out(f"GONE {args.label!r} after {now() - start:.1f}s")
                return 0
            if hit is not None and not args.gone:
                role, label, center = hit
                if args.click:
                    click(*center)
                out(
                    f"FOUND [{role}] {label!r} center={center} after {now() - start:.1f}s"
                )
                return 0
        elif seen_app:
            raise WaitError(f"app {args.app!r} vanished from the a11y bus (crashed?)")
        if now() >= deadline:
            break
        sleep(min(args.interval, deadline - now()))
    if not seen_app:
        raise WaitError(
            f"no AT-SPI app matching {args.app!r} (started in this session?)"
        )
    if not ever_complete:
        raise WaitError("the accessibility tree could not be read completely")
    why = "still present" if args.gone else "not found (or none clickable)"
    out(f"TIMEOUT {args.label!r} {why} after {now() - start:.1f}s")
    return 1


def wait_screen(args, grab, now=time.monotonic, sleep=time.sleep, out=print):
    start = now()
    deadline = start + args.timeout
    base = prev = grab(args.region)
    last_change = now()
    while now() < deadline:
        sleep(min(args.interval, max(deadline - now(), 0)))
        cur, t = grab(args.region), now()
        if args.screen_change and cur != base:
            out(f"CHANGED after {t - start:.1f}s")
            return 0
        if args.screen_stable is not None:
            if cur != prev:
                last_change = t
            elif t - last_change >= args.screen_stable:
                out(f"STABLE for {args.screen_stable:g}s after {t - start:.1f}s")
                return 0
        prev = cur
    what = "unchanged" if args.screen_change else "still changing"
    out(f"TIMEOUT screen {what} after {now() - start:.1f}s")
    return 1


def grab_hash(region) -> str:
    """Hash of a fresh capture (scrot), whole screen or region X,Y,W,H."""
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "s.png")
        cmd = ["scrot", "-o"] + (["-a", region] if region else []) + [path]
        try:
            ok = subprocess.run(cmd, capture_output=True, timeout=30).returncode == 0
        except (OSError, subprocess.TimeoutExpired) as e:
            raise WaitError(f"scrot failed: {e}") from e
        if not ok:
            raise WaitError("scrot failed (is the display reachable?)")
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()


def xdotool_click(x: int, y: int) -> None:
    """Hover one frame, then click."""
    try:
        subprocess.run(["xdotool", "mousemove", str(x), str(y)], check=True, timeout=5)
        time.sleep(HOVER)
        subprocess.run(["xdotool", "click", "1"], check=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as e:
        raise WaitError(f"xdotool click failed: {e}") from e


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--label")
    mode.add_argument("--screen-change", action="store_true")
    mode.add_argument("--screen-stable", type=float, metavar="SECS")
    ap.add_argument("--gone", action="store_true")
    ap.add_argument("--click", action="store_true")
    ap.add_argument("--app", default=os.environ.get("A11Y_APP"))
    ap.add_argument("--region", help="X,Y,W,H")
    ap.add_argument("--session")
    ap.add_argument("--timeout", type=float, default=60)
    ap.add_argument("--interval", type=float, default=1.0)
    return ap


def validate(args) -> None:
    if (args.gone or args.click) and args.label is None:
        raise WaitError("--gone/--click need --label")
    if args.gone and args.click:
        raise WaitError("--gone and --click are exclusive")
    if args.label is not None and not args.app:
        raise WaitError("--app or A11Y_APP required with --label")
    if args.region and not re.fullmatch(r"\d+,\d+,\d+,\d+", args.region):
        raise WaitError("--region must be X,Y,W,H")
    if args.interval <= 0 or args.timeout < 0:
        raise WaitError("--interval must be > 0 and --timeout >= 0")


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        validate(args)
        common.apply_session_env(args.session)
        if args.label is None:
            return wait_screen(args, grab_hash)
        try:
            import pyatspi  # after the environment is set: it aborts without DISPLAY
        except ImportError as e:
            raise WaitError("python3-pyatspi missing (session.py check)") from e
        return wait_label(pyatspi, args, xdotool_click)
    except (WaitError, common.session.SessionError) as e:
        print(f"wait_for: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
