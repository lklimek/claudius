#!/usr/bin/env python3
"""Wait for a GUI state instead of sleeping. Exit 0 reached, 1 timeout, 2 error.

  wait_for.py --session NAME --app NAME --label REGEX [--gone [--allow-unseen] | --click | --invoke]
              [--role ROLE] [--nth N] [--visible] [--limit N]
  wait_for.py --session NAME --screen-change [--region X,Y,W,H]
  wait_for.py --session NAME --screen-stable SECS [--region X,Y,W,H]

--label        wait until a showing node whose accessible label/text matches REGEX
               (case-insensitive) appears; --gone: until none is showing any more
               (needs a fully read tree and a sighting first, else TIMEOUT "never
               seen"; --allow-unseen drops the sighting)
--click        click the center of the match (showing, non-empty, on the screen and
               inside its window and the scroll panes the toolkit exposes (egui
               exposes none); others are skipped with a reason; acts only on a
               completely read tree)
--invoke       run its AT-SPI default action: no pointer, so it works under modals,
               popups and occlusion
--role, --nth  only nodes of that role; act on the N-th usable match (1-based, default 1)
--visible      with the appear mode, require the node to be inside its window
--limit N      matches listed in a timeout message (3)
--screen-change  the screen (or region) differs from now
--screen-stable  the screen (or region) stays unchanged for SECS
--app NAME     AT-SPI application name substring (or env A11Y_APP)
--session NAME headless session (or env HEADLESS_GUI_SESSION); --timeout S (60);
               --interval S (1.0)

Prints `FOUND [role] 'label' center=(x,y) match N of M after T` (M usable matches).
Animations keep --screen-* from settling: prefer --label. Needs python3-pyatspi;
scrot for --screen-*, xdotool for --click.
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
from collections import Counter
from typing import Any, NamedTuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import a11y_common as common  # noqa: E402

HOVER = 0.3  # pointer-move frame before a click (immediate-mode toolkits)


class WaitError(Exception):
    """Exit 2: the wait cannot be carried out."""


class Vanished(WaitError):
    """The node to act on is gone or has no readable action."""


class Match(NamedTuple):
    role: str
    label: str
    center: tuple | None
    reason: str | None  # None: usable; else why this match is skipped
    node: Any


def has_action(node, strict: bool = False) -> bool:
    try:
        return node.queryAction().nActions > 0
    except NotImplementedError:
        return False  # no Action interface: a plain "no action"
    except Exception as e:
        if strict:
            raise common.ReadIncomplete(str(e)) from e
        return False


def find_matches(pyatspi, root, rx, how, role=None):
    """Every node under root whose label matches rx (and role), in tree order.

    how: "appear" needs the node showing; "click" also non-empty, on the screen and
    inside its window and scroll areas; "invoke" showing with an action. Returns
    (matches, complete): complete is False when some node could not be read, so
    absence is not confirmed.
    """
    walk, found = common.Walk(pyatspi, root), []
    for node, _, clip in walk:
        label = walk.label(node)
        if not label or not rx.search(label):
            continue
        kind = walk.read(common.role_of, node)
        loc = walk.read(common.locate, pyatspi, node, clip)
        if kind is None or loc is None or (role and kind != role):
            continue  # unreadable: the scan is incomplete, nothing acts on it
        center, why = loc
        if why != "not showing" and how == "invoke":
            actionable = walk.read(has_action, node)
            if actionable is None:
                continue
            why = None if actionable else "no action"
        elif why != "not showing" and how == "appear":
            why = None
        found.append(Match(kind, label, center, why, node))
    return found, walk.complete


def invoke(node) -> str:
    try:
        action = node.queryAction()
        name = action.getName(0)
    except Exception as e:  # nothing was sent: safe to rescan
        raise Vanished(f"cannot run the action (node gone?): {e}") from e
    try:
        done = action.doAction(0)
    except Exception as e:  # sent, reply unknown: never repeat a possibly done action
        raise WaitError(f"action {name!r} failed after it was sent: {e}") from e
    if not done:
        raise WaitError(f"action {name!r} refused by the app")
    return name


def why_not(matches, usable, args) -> str:
    if not matches:
        return "no match"
    if usable:
        return f"only {usable} usable matches, --nth {args.nth}"
    counts = ", ".join(
        f"{n} {r}" for r, n in Counter(m.reason for m in matches).items()
    )
    shown = "; ".join(
        f"[{m.role}] {m.label!r} {m.center} {m.reason}"
        for m in matches[: args.limit or 3]
    )
    return f"{len(matches)} matches, none usable ({counts}): {shown}"


def wait_label(pyatspi, args, click, now=time.monotonic, sleep=time.sleep, out=print):
    try:
        rx = re.compile(args.label, re.I)
    except re.error as e:
        raise WaitError(f"bad --label regex: {e}") from e
    how = (
        "invoke" if args.invoke else "click" if args.click or args.visible else "appear"
    )
    start = now()
    deadline = start + args.timeout
    seen_app = ever_complete = seen = retried = False
    matches, usable, nth = [], [], args.nth or 1
    while True:
        app = common.find_app(pyatspi, args.app)
        if app is not None:
            seen_app = True
            matches, complete = find_matches(pyatspi, app, rx, how, args.role)
            ever_complete = ever_complete or complete
            usable = [m for m in matches if m.reason is None]
            seen = seen or bool(usable)
            if args.gone and not usable and complete and (seen or args.allow_unseen):
                out(f"GONE {args.label!r} after {now() - start:.1f}s")
                return 0
            if (
                complete and not args.gone and len(usable) >= nth
            ):  # never act on a partly read tree
                pick, verb, extra = usable[nth - 1], "FOUND", ""
                if args.click:
                    click(*pick.center)
                elif args.invoke:
                    try:
                        verb, extra = "INVOKED", f" action={invoke(pick.node)!r}"
                    except Vanished:
                        if retried:  # one rescan, then give up
                            raise
                        retried = True
                        sleep(args.interval)
                        continue
                out(
                    f"{verb} [{pick.role}] {pick.label!r} center={pick.center}{extra} "
                    f"match {nth} of {len(usable)} after {now() - start:.1f}s"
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
    if args.gone:
        why = (
            "still present (or the tree is not fully readable)"
            if seen
            else "never seen"
        )
    else:
        why = why_not(matches, len(usable), args)
    out(f"TIMEOUT {args.label!r}: {why} after {now() - start:.1f}s")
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
    for flag in ("gone", "click", "invoke", "allow-unseen"):
        ap.add_argument(f"--{flag}", action="store_true")
    ap.add_argument("--app", default=os.environ.get("A11Y_APP"))
    ap.add_argument("--region", help="X,Y,W,H")
    ap.add_argument("--session")
    ap.add_argument("--timeout", type=float, default=60)
    ap.add_argument("--interval", type=float, default=1.0)
    common.add_filters(ap)
    return ap


def validate(args) -> None:
    modes = [args.gone, args.click, args.invoke]
    if any(modes) and args.label is None:
        raise WaitError("--gone/--click/--invoke need --label")
    if sum(modes) > 1:
        raise WaitError("--gone, --click and --invoke are exclusive")
    if args.label is not None and not args.app:
        raise WaitError("--app or A11Y_APP required with --label")
    if args.region and not re.fullmatch(r"\d+,\d+,\d+,\d+", args.region):
        raise WaitError("--region must be X,Y,W,H")
    if args.interval <= 0 or args.timeout < 0:
        raise WaitError("--interval must be > 0 and --timeout >= 0")
    for flag in ("nth", "limit"):
        if getattr(args, flag) is not None and getattr(args, flag) < 1:
            raise WaitError(f"--{flag} is 1-based")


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
