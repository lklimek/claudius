#!/usr/bin/env python3
"""Print the AT-SPI accessibility tree of a running GUI app: roles, labels, geometry.

  a11y_dump.py [APP] --session NAME [--grep TEXT] [--roles] [--list]
               [--states] [--focused] [--values] [--visible] [--role ROLE] [--nth N] [--limit N]

APP       case-insensitive substring of the AT-SPI application name (default:
          env A11Y_APP; without either, every app on the session bus is dumped)
--grep    only nodes whose line contains TEXT (case-insensitive)
--roles   with --grep, also keep unlabeled nodes (to find interactive widgets)
--list    only list application names
--states  add states=FOCUSED,ENABLED,CHECKED,SELECTED,SHOWING (those that hold)
--focused only the focused node(s), with states
--values  add value='...' of entries; passwords and secret-named entries print ***
--visible only nodes showing, on screen and inside their window and the scroll panes
          the toolkit exposes (egui exposes none: a scrolled-out node still shows)
--role, --nth (1-based, counts visible nodes), --limit (all apps together): keep the
          role / the Nth / the first N matching nodes

Each line: [role] 'label' @(x,y wxh) center=(cx,cy), desktop pixels: click the
center. Exit 0 printed, 1 nothing matched a filter, 2 error (no session, app
not on the bus). Needs python3-pyatspi and an app with accessibility enabled.
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import a11y_common as common  # noqa: E402


def format_node(pyatspi, node, depth: int, a, role: str, label: str) -> str:
    """The output line of a node of that role and label."""
    geo = common.geometry(pyatspi, node)
    where = (
        f" @({geo[0]},{geo[1]} {geo[2]}x{geo[3]}) center=({geo[4]},{geo[5]})"
        if geo
        else ""
    )
    line = f"{'  ' * depth}[{role}] {label!r}{where}"
    if a.states or a.focused:
        line += " states=" + ",".join(common.state_names(pyatspi, node))
    value = common.text_of(node) if a.values and role in common.VALUE_ROLES else None
    if value is not None:
        line += (
            f" value={'***' if value and common.is_secret(role, label) else value!r}"
        )
    return line


class Incomplete(Exception):
    """--nth and --visible select by reads: they cannot be trusted when some failed."""


def dump(pyatspi, root, a, out=print, limit=None) -> int:
    """Walk the tree depth first; return the number of lines printed (at most limit,
    default --limit). --nth counts visible nodes only, like wait_for's usable matches,
    and needs a completely read tree (else Incomplete, nothing printed)."""
    needle = a.grep.lower() if a.grep else None
    lines, matched = [], 0
    limit = a.limit if limit is None else limit
    walk = common.Walk(pyatspi, root)
    for node, depth, clip in walk:
        role, label = walk.read(common.role_of, node) or "?", walk.label(node)
        line = format_node(pyatspi, node, depth, a, role, label)
        if a.visible or a.nth:  # a node that cannot be located is not "visible"
            located = walk.read(common.locate, pyatspi, node, clip)
            if located is None or located[1]:
                continue
        if (
            (a.role and role != a.role)
            or (a.focused and "FOCUSED" not in common.state_names(pyatspi, node))
            or (needle and needle not in line.lower() and not (a.roles and not label))
        ):
            continue
        matched += 1
        if a.nth and matched != a.nth:
            continue
        lines.append(line)
        if limit and len(lines) >= limit and not a.nth:
            break
    if (a.nth or a.visible) and not walk.complete:
        raise Incomplete(
            "part of the accessibility tree could not be read, so --nth/--visible are not reliable: retry"
        )
    for line in lines:
        out(line)
    return len(lines)


def run(pyatspi, args, out=print, err=None) -> int:
    err = err or (lambda m: print(m, file=sys.stderr))
    desktop = list(pyatspi.Registry.getDesktop(0))
    names = [common.app_name(a) for a in desktop]
    if args.list:
        for n in names:
            out(n)
        return 0
    apps = [
        a
        for a in desktop
        if not args.app or args.app.lower() in common.app_name(a).lower()
    ]
    if not apps:
        err(
            f"no AT-SPI app matching {args.app!r}; apps on the bus: {names}. "
            "Empty list: app not started in this session, its accessibility not enabled, or window unfocused."
        )
        return 2
    printed = 0
    for app in apps:
        if args.limit and printed >= args.limit:
            break
        out(f"=== APP: {common.app_name(app)} ===")
        try:
            printed += dump(
                pyatspi, app, args, out, args.limit and args.limit - printed
            )
        except Incomplete as e:
            err(f"a11y_dump: {e}")
            return 2
    filtered = args.grep or args.role or args.focused or args.nth or args.visible
    return 0 if printed or not filtered else 1


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("app", nargs="?", default=os.environ.get("A11Y_APP"))
    ap.add_argument("--grep")
    for flag in ("roles", "list", "states", "focused", "values"):
        ap.add_argument(f"--{flag}", action="store_true")
    ap.add_argument("--session")
    common.add_filters(ap)
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    for flag in ("nth", "limit"):
        if getattr(args, flag) is not None and getattr(args, flag) < 1:
            print(f"a11y_dump: --{flag} is 1-based", file=sys.stderr)
            return 2
    try:
        common.apply_session_env(args.session)
    except common.session.SessionError as e:
        print(f"a11y_dump: {e}", file=sys.stderr)
        return 2
    try:
        import pyatspi  # after the environment is set: it aborts without DISPLAY
    except ImportError:
        print(
            "a11y_dump: python3-pyatspi missing (run: session.py check)",
            file=sys.stderr,
        )
        return 2

    return run(pyatspi, args)


if __name__ == "__main__":
    sys.exit(main())
