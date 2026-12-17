"""Shared helpers for a11y_dump.py and wait_for.py: session binding and AT-SPI nodes."""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import session  # noqa: E402

SCREEN = [1280, 800]  # size of the bound session's display


def apply_session_env(name: str | None) -> None:
    """Point this process at a live headless session, never at an ambient desktop.

    Must run before importing pyatspi (it aborts without DISPLAY).
    """
    st = session.resolve(name)
    env = session.clean_env() | session.session_vars(st)
    os.environ.clear()
    os.environ.update(env)
    SCREEN[:] = [int(n) for n in st["size"].split("x")[:2]]


class ReadIncomplete(Exception):
    """A node could not be read (it may have vanished mid-walk)."""


def label_of(node, strict: bool = False) -> str:
    """Accessible name, else the text content.

    A node without a text interface has an empty label. Any other read failure
    yields "", or raises ReadIncomplete when strict.
    """
    try:
        name = (node.name or "").strip()
        if name:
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


CLIP_ROLES = {"frame", "window", "dialog", "scroll pane", "viewport"}


def clip_for_children(pyatspi, node, clip):
    """Intersect clip (x0, y0, x1, y1) with the node's box when it bounds its children.

    Toolkits report elements cut off outside their window or scroll area as showing.
    A bounding node whose box cannot be read leaves nothing clickable below it.
    """
    try:
        bounds = node.getRoleName() in CLIP_ROLES
    except Exception:
        return clip
    if not bounds:
        return clip
    geo = geometry(pyatspi, node)
    if geo is None or geo[2] <= 0 or geo[3] <= 0:
        return (0, 0, 0, 0)
    box = (geo[0], geo[1], geo[0] + geo[2], geo[1] + geo[3])
    if clip is None:
        return box
    return (
        max(clip[0], box[0]),
        max(clip[1], box[1]),
        min(clip[2], box[2]),
        min(clip[3], box[3]),
    )


def clickable(pyatspi, node, clip=None):
    """Center (cx, cy) if the node is showing, non-empty, on the screen and inside clip."""
    geo = geometry(pyatspi, node)
    if geo is None or geo[2] <= 0 or geo[3] <= 0:
        return None
    if not (0 <= geo[4] < SCREEN[0] and 0 <= geo[5] < SCREEN[1]):
        return None
    if clip and not (clip[0] <= geo[4] < clip[2] and clip[1] <= geo[5] < clip[3]):
        return None
    try:
        showing = node.getState().contains(pyatspi.STATE_SHOWING)
    except Exception:
        return None
    return (geo[4], geo[5]) if showing else None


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
