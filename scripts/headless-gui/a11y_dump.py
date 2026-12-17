#!/usr/bin/env python3
"""Print the AT-SPI accessibility tree of a running GUI app: roles, labels, geometry.

  a11y_dump.py [APP] [--grep TEXT] [--roles] [--list] [--session NAME]

APP     case-insensitive substring of the AT-SPI application name (default:
        env A11Y_APP; without either, every app on the session bus is dumped)
--grep  only nodes whose line contains TEXT (case-insensitive)
--roles with --grep, also keep unlabeled nodes (to find interactive widgets)
--list  only list application names

Each line: [role] 'label' @(x,y wxh) center=(cx,cy), desktop pixels: click the
center. Exit 0 printed, 1 nothing matched --grep, 2 error (no session, app
not on the bus). Needs python3-pyatspi and an app with accessibility enabled.
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import a11y_common as common  # noqa: E402


def format_node(pyatspi, node, depth: int) -> tuple[str, str]:
    """Return (line, label) for a node."""
    try:
        role = node.getRoleName()
    except Exception:
        role = "?"
    label = common.label_of(node)
    geo = common.geometry(pyatspi, node)
    where = (
        f" @({geo[0]},{geo[1]} {geo[2]}x{geo[3]}) center=({geo[4]},{geo[5]})"
        if geo
        else ""
    )
    return f"{'  ' * depth}[{role}] {label!r}{where}", label


def dump(pyatspi, root, grep=None, roles=False, out=print) -> int:
    """Walk the tree depth first; return the number of lines printed."""
    needle = grep.lower() if grep else None
    printed = 0
    stack = [(root, 0)]
    while stack:
        node, depth = stack.pop()
        line, label = format_node(pyatspi, node, depth)
        if needle is None or needle in line.lower() or (roles and not label):
            out(line)
            printed += 1
        stack.extend((c, depth + 1) for c in reversed(common.children(node)[0]))
    return printed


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
        out(f"=== APP: {common.app_name(app)} ===")
        printed += dump(pyatspi, app, args.grep, args.roles, out)
    return 0 if printed or not args.grep else 1


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("app", nargs="?", default=os.environ.get("A11Y_APP"))
    ap.add_argument("--grep")
    ap.add_argument("--roles", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--session")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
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
