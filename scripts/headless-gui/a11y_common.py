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
    r"recovery|mnemonic|seed|passphrase|password|private ?key|api ?key|secret"
    r"|(?:api|access|auth|bearer|bot|refresh|session|github|npm)[\s_-]*tokens?"
    r"|token(?!s\b|[\s_-]*(?:name|symbol|amount|balance|count|id)\b)|\bwif\b|\bpin\b",
    re.I,  # a credential "token" (plural too), not the names and amounts of a token UI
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


def role_of(node, strict: bool = False) -> str:
    try:
        role = node.getRoleName()
    except Exception as e:
        if strict:
            raise ReadIncomplete(str(e)) from e
        return "?"
    if strict and not role:  # a node that cannot be classified is not read
        raise ReadIncomplete("no role")
    return role


def is_secret(role: str, label: str) -> bool:
    """A node whose text must never be printed or left visible in a shared screenshot:
    a password, an unnamed entry, or an entry named like a secret (case, `_`, `-` and
    camelCase and acronym insensitive: both the raw and the split form are matched)."""
    split = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", label)  # PINCode -> PIN Code
    spaced = re.sub(r"[_-]+", " ", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", split))
    named = SECRET_LABEL.search(label) or SECRET_LABEL.search(spaced)
    return role in SECRET_ROLES or (role in VALUE_ROLES and (not label or bool(named)))


def state_names(pyatspi, node, strict: bool = False) -> list[str]:
    try:
        state = node.getState()
        return [n for n in STATES if state.contains(getattr(pyatspi, "STATE_" + n))]
    except Exception as e:
        if strict:
            raise ReadIncomplete(str(e)) from e
        return []


def text_of(node) -> str | None:
    try:
        text = node.queryText()
        return text.getText(0, text.characterCount)
    except Exception:
        return None


def label_of(node, strict: bool = False) -> str:
    """Accessible name; for a node without one, the text content, except for entries
    (their text is a value, not a label). A password's name may hold the typed value
    (egui): it is never returned, only *** . Any read failure yields "", or raises
    ReadIncomplete when strict.
    """
    try:
        name = (node.name or "").strip()
        role = node.getRoleName()
        if role in SECRET_ROLES:
            return "***" if name else ""
        if name or role in VALUE_ROLES:
            return name
        text = node.queryText()
        return text.getText(0, text.characterCount).strip()
    except NotImplementedError:
        return ""
    except Exception as e:
        if strict:
            raise ReadIncomplete(str(e)) from e
        return ""


def geometry(pyatspi, node, strict: bool = False):
    """Desktop-pixel (x, y, w, h, cx, cy), or None when the node has no geometry (or,
    unless strict, when it cannot be read: strict raises ReadIncomplete)."""
    try:
        x, y, w, h = node.queryComponent().getExtents(pyatspi.DESKTOP_COORDS)
    except NotImplementedError:
        return None
    except Exception as e:
        if strict:
            raise ReadIncomplete(str(e)) from e
        return None
    return x, y, w, h, x + w // 2, y + h // 2


def clip_for_children(role, geo, clip):
    """Intersect clip (x0, y0, x1, y1) with the box geo (see geometry) of a node of that
    role when it bounds its children.

    Toolkits report elements cut off outside their window or scroll area as showing.
    A dialog without extents (egui windows and popups) leaves the clip as is; any
    other bounding node whose box cannot be read leaves nothing clickable below it.
    """
    if role not in CLIP_ROLES:
        return clip
    if geo is None or geo[2] <= 0 or geo[3] <= 0:
        return clip if role == "dialog" else (0, 0, 0, 0)
    box = (geo[0], geo[1], geo[0] + geo[2], geo[1] + geo[3])
    if clip is None:
        return box
    return (
        max(clip[0], box[0]),
        max(clip[1], box[1]),
        min(clip[2], box[2]),
        min(clip[3], box[3]),
    )


def locate(pyatspi, node, clip=None, strict=False):
    """(center, why): why is None when the node is showing, non-empty, on the screen and
    inside clip, else the reason it cannot be clicked. strict: an unreadable state
    or geometry raises ReadIncomplete instead of reading as "not showing"/"no extents"."""
    geo = geometry(pyatspi, node, strict)
    if "SHOWING" not in state_names(pyatspi, node, strict):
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

    def read(self, fn, *args):
        """fn(*args, strict=True), or None (and incomplete) when the read fails."""
        try:
            return fn(*args, strict=True)
        except ReadIncomplete:
            self.complete = False
            return None

    def label(self, node) -> str:
        return self.read(label_of, node) or ""

    def __iter__(self):
        stack = [(self.root, 0, None)]
        while stack:
            node, depth, clip = stack.pop()
            yield node, depth, clip
            kids, ok = children(node)
            # an application without children is not read yet, not "empty"
            self.complete = self.complete and ok and (bool(kids) or depth > 0)
            role = self.read(role_of, node)
            geo = (
                self.read(geometry, self.pyatspi, node) if role in CLIP_ROLES else None
            )
            if geo is None and role in CLIP_ROLES - {"dialog"}:
                self.complete = (
                    False  # a bounding parent without extents hides what is clipped
                )
            kid_clip = clip_for_children(role, geo, clip)
            stack.extend((k, depth + 1, kid_clip) for k in reversed(kids))
