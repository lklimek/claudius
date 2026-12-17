"""Shared helpers for a11y_dump.py, wait_for.py and shot.py: session binding, AT-SPI nodes."""

from __future__ import annotations

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import session  # noqa: E402

SCREEN = [1280, 800]  # size of the bound session's display
SECRET_ROLES = {"password text"}
VALUE_ROLES = {"entry", "text", "password text", "spin button", "combo box"}
SECRET_LABEL = re.compile(
    r"recovery|mnemonic|seed|passphrase|password|private key|api key|secret", re.I
)
STATES = ("FOCUSED", "ENABLED", "CHECKED", "SELECTED", "SHOWING")
CLIP_ROLES = {"frame", "window", "dialog", "scroll pane", "viewport"}


def bind(st: dict) -> None:
    """Point this process at a session record, never at an ambient desktop."""
    env = session.clean_env() | session.session_vars(st)
    os.environ.clear()
    os.environ.update(env)
    SCREEN[:] = [int(n) for n in st["size"].split("x")[:2]]


def apply_session_env(name: str | None) -> None:
    """Bind to the named live session. Must run before importing pyatspi (it aborts
    without DISPLAY)."""
    bind(session.resolve(name))


def add_filters(ap) -> None:
    """The match filters shared by a11y_dump.py and wait_for.py."""
    ap.add_argument("--role", help="only nodes of this role, e.g. 'push button'")
    ap.add_argument(
        "--nth", type=int, metavar="N", help="only the N-th match (1-based)"
    )
    ap.add_argument("--limit", type=int, metavar="N", help="at most N results")
    ap.add_argument(
        "--visible", action="store_true", help="only nodes showing in their window"
    )


class ReadIncomplete(Exception):
    """A node could not be read (it may have vanished mid-walk)."""


def role_of(node) -> str:
    try:
        return node.getRoleName()
    except Exception:
        return "?"


def is_secret(role: str, label: str) -> bool:
    """A node whose text must never be printed or left visible in a shared screenshot."""
    return role in SECRET_ROLES or (
        role in VALUE_ROLES and bool(SECRET_LABEL.search(label))
    )


def state_names(pyatspi, node) -> list[str]:
    try:
        state = node.getState()
        return [n for n in STATES if state.contains(getattr(pyatspi, "STATE_" + n))]
    except Exception:
        return []


def label_of(node, strict: bool = False) -> str:
    """Accessible name, else the text content (never a password's).

    A node without a text interface has an empty label. Any other read failure
    yields "", or raises ReadIncomplete when strict.
    """
    try:
        name = (node.name or "").strip()
        if name or node.getRoleName() in SECRET_ROLES:
            return name
        text = node.queryText()
        return text.getText(0, text.characterCount).strip()
    except NotImplementedError:
        return ""
    except Exception as e:
        if strict:
            raise ReadIncomplete(str(e)) from e
        return ""


def geometry(pyatspi, node):
    """Desktop-pixel (x, y, w, h, cx, cy) or None when the node has no geometry."""
    try:
        x, y, w, h = node.queryComponent().getExtents(pyatspi.DESKTOP_COORDS)
    except Exception:
        return None
    return x, y, w, h, x + w // 2, y + h // 2


def clip_for_children(pyatspi, node, clip):
    """Intersect clip (x0, y0, x1, y1) with the node's box when it bounds its children.

    Toolkits report elements cut off outside their window or scroll area as showing.
    A bounding node without extents (egui windows and popups) leaves the clip as is.
    """
    if role_of(node) not in CLIP_ROLES:
        return clip
    geo = geometry(pyatspi, node)
    if geo is None or geo[2] <= 0 or geo[3] <= 0:
        return clip
    box = (geo[0], geo[1], geo[0] + geo[2], geo[1] + geo[3])
    if clip is None:
        return box
    return (
        max(clip[0], box[0]),
        max(clip[1], box[1]),
        min(clip[2], box[2]),
        min(clip[3], box[3]),
    )


def locate(pyatspi, node, clip=None):
    """(center, why): why is None when the node is showing, non-empty, on the screen and
    inside clip, else the reason it cannot be clicked."""
    geo = geometry(pyatspi, node)
    if "SHOWING" not in state_names(pyatspi, node):
        return geo and geo[4:6], "not showing"
    if geo is None or geo[2] <= 0 or geo[3] <= 0:
        return None, "no extents"
    center = geo[4:6]
    if not (0 <= center[0] < SCREEN[0] and 0 <= center[1] < SCREEN[1]):
        return center, "offscreen"
    if clip and not (clip[0] <= center[0] < clip[2] and clip[1] <= center[1] < clip[3]):
        return center, "clipped"
    return center, None


def app_name(app) -> str:
    try:
        return app.name or ""
    except Exception:
        return ""


def find_app(pyatspi, name: str):
    return next(
        (
            a
            for a in pyatspi.Registry.getDesktop(0)
            if name.lower() in app_name(a).lower()
        ),
        None,
    )


def children(node) -> tuple[list, bool]:
    """(readable children, complete): complete is False if a child could not be read."""
    try:
        kids = list(node)
    except Exception:
        return [], False
    live = [k for k in kids if k is not None]
    return live, len(live) == len(kids)


class Walk:
    """Depth-first walk of an AT-SPI tree yielding (node, depth, clip).

    complete is False once a node or child list could not be read: absence is then
    not confirmed.
    """

    def __init__(self, pyatspi, root):
        self.pyatspi, self.root, self.complete = pyatspi, root, True

    def label(self, node) -> str:
        try:
            return label_of(node, strict=True)
        except ReadIncomplete:
            self.complete = False
            return ""

    def __iter__(self):
        stack = [(self.root, 0, None)]
        while stack:
            node, depth, clip = stack.pop()
            yield node, depth, clip
            kids, ok = children(node)
            self.complete = self.complete and ok
            kid_clip = clip_for_children(self.pyatspi, node, clip)
            stack.extend((k, depth + 1, kid_clip) for k in reversed(kids))
