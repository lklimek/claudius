"""`session.py shot`: a screenshot with secrets painted over, written atomically.

Masked: password entries, entries named like a secret (recovery phrase, seed,
password, private key, ...), --mask-role ROLE nodes and --mask-label REGEX nodes,
located through the accessibility tree (labels are never masked). The unmasked
capture lives only in memory; the destination appears only once masked (0600),
never half-written. The tree must be complete, non-empty and stable around the
capture, else nothing is written. PNG handling is
a small pure-Python decoder/painter (8-bit RGB/RGBA, as scrot writes), so no
imaging library is required.
"""

from __future__ import annotations

import os
import re
import struct
import subprocess
import zlib
from pathlib import Path

import a11y_common as common

PNG = b"\x89PNG\r\n\x1a\n"


class ShotError(Exception):
    """The screenshot could not be taken or masked: exit 2, no file written."""


def paeth(a: int, b: int, c: int) -> int:
    pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
    return a if pa <= pb and pa <= pc else b if pb <= pc else c


def decode(data: bytes):
    """(width, height, bytes per pixel, rows of bytearray) of an 8-bit RGB/RGBA PNG."""
    if data[:8] != PNG:
        raise ShotError("not a PNG")
    pos, idat, hdr = 8, [], None
    while pos + 8 <= len(data):
        size, kind = struct.unpack(">I4s", data[pos : pos + 8])
        body, pos = data[pos + 8 : pos + 8 + size], pos + 12 + size
        if kind == b"IHDR":
            hdr = struct.unpack(">IIBBBBB", body)
        elif kind == b"IDAT":
            idat.append(body)
    if hdr is None or hdr[2:] not in ((8, 2, 0, 0, 0), (8, 6, 0, 0, 0)):
        raise ShotError("unsupported PNG: need 8-bit RGB or RGBA, not interlaced")
    (w, h), bpp = hdr[:2], 3 if hdr[3] == 2 else 4
    try:
        raw = zlib.decompress(b"".join(idat))
    except zlib.error as e:
        raise ShotError(f"corrupt PNG: {e}") from e
    stride, rows, prev = w * bpp, [], bytearray(w * bpp)
    for y in range(h):
        start = y * (stride + 1)
        kind, line = raw[start], bytearray(raw[start + 1 : start + 1 + stride])
        if kind == 2:
            line = bytearray((x + u) & 255 for x, u in zip(line, prev))
        elif kind in (1, 3, 4):
            for i in range(stride):
                a, c = (line[i - bpp], prev[i - bpp]) if i >= bpp else (0, 0)
                b = prev[i]
                add = a if kind == 1 else (a + b) // 2 if kind == 3 else paeth(a, b, c)
                line[i] = (line[i] + add) & 255
        elif kind:
            raise ShotError(f"corrupt PNG: filter {kind}")
        rows.append(line)
        prev = line
    return w, h, bpp, rows


def paint(data: bytes, rects) -> bytes:
    """The PNG with each rectangle (x0, y0, x1, y1) filled black, clipped to the image."""
    w, h, bpp, rows = decode(data)
    black = b"\0\0\0" if bpp == 3 else b"\0\0\0\xff"
    for x0, y0, x1, y1 in rects:
        x0, x1, y0, y1 = max(x0, 0), min(x1, w), max(y0, 0), min(y1, h)
        for y in range(y0, y1 if x0 < x1 else y0):  # a rectangle off the image is empty
            rows[y][x0 * bpp : x1 * bpp] = black * (x1 - x0)

    def chunk(kind: bytes, body: bytes) -> bytes:
        crc = struct.pack(">I", zlib.crc32(kind + body))
        return struct.pack(">I", len(body)) + kind + body + crc

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2 if bpp == 3 else 6, 0, 0, 0)
    idat = zlib.compress(b"".join(b"\0" + bytes(r) for r in rows))
    return PNG + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def grab() -> bytes:
    """A PNG of the screen, held in memory: the unmasked capture never touches the disk."""
    try:
        done = subprocess.run(["scrot", "-o", "-"], capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ShotError(f"scrot failed: {e}") from e
    if done.returncode or done.stdout[:8] != PNG:
        raise ShotError("scrot failed (is the display reachable?)")
    return done.stdout


def window_pids(ignore=()) -> set[int]:
    """Pids owning a visible window on the display (xdotool), except those in ignore."""
    pids = set()
    try:
        found = subprocess.run(
            ["xdotool", "search", "--onlyvisible", "--name", ""],
            capture_output=True, text=True, timeout=10,
        )  # fmt: skip
        # exit 1 without a message is xdotool's "no window"; anything else is a failure
        if found.returncode not in (0, 1) or (
            found.returncode and found.stderr.strip()
        ):
            raise ShotError(f"xdotool search failed: {found.stderr.strip()}")
        for win in (
            found.stdout.split()
        ):  # a window without _NET_WM_PID has no pid: a documented limit
            out = subprocess.run(
                ["xdotool", "getwindowpid", win],
                capture_output=True, text=True, timeout=10,
            )  # fmt: skip
            text = out.stdout + out.stderr
            if out.returncode == 0 and out.stdout.strip().isdigit():
                pids.add(int(out.stdout))
            elif not (out.returncode == 1 and "no pid associated" in text):
                raise ShotError(
                    f"xdotool getwindowpid {win} failed: {text.strip()[:120]}"
                )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ShotError(f"xdotool failed: {e}") from e
    return pids - set(ignore)


def secret_rects(pyatspi, roles, patterns, windows=()):
    """Rectangles of every showing node that is secret or asked for. Fails closed: an
    app without nodes, a visible window (pid in windows) without an accessibility app,
    a partly unreadable tree, or a secret without extents is an error (a node missed
    could leave a secret visible)."""
    try:
        apps, complete = common.children(pyatspi.Registry.getDesktop(0))
    except Exception as e:
        raise ShotError(
            f"accessibility tree unreadable ({e}): retry, or --no-mask"
        ) from e
    rects, pids = [], set()
    for app in apps:
        walk, nodes = common.Walk(pyatspi, app), 0
        try:
            pids.add(app.get_process_id())
        except Exception:
            complete = False
        for node, _, _ in walk:
            nodes += 1
            role, label = walk.read(common.role_of, node), walk.label(node)
            if role is None or not (
                common.is_secret(role, label)
                or role in roles
                or any(p.search(label) for p in patterns)
            ):
                continue
            states = walk.read(common.state_names, pyatspi, node)
            if states is None or "SHOWING" not in states:
                continue
            geo = common.geometry(pyatspi, node)
            if geo is None or geo[2] <= 0 or geo[3] <= 0:
                raise ShotError(
                    f"secret [{role}] {label!r} has no extents: cannot mask it"
                )
            rects.append((geo[0], geo[1], geo[0] + geo[2], geo[1] + geo[3]))
        complete = complete and walk.complete
        if nodes <= 1:
            raise ShotError(
                f"{common.app_name(app)!r} exposes no accessibility tree: cannot mask; retry, or --no-mask"
            )
    if not apps:
        raise ShotError(
            "no application on the accessibility bus: cannot mask; retry, or --no-mask"
        )
    if set(windows) - pids:
        raise ShotError(
            f"visible window of pid {sorted(set(windows) - pids)} has no accessibility app: cannot mask; retry, or --no-mask"
        )
    if not complete:
        raise ShotError("accessibility tree not fully readable: retry, or --no-mask")
    return rects


def take(dest, find_rects, capture=grab) -> int:
    """Capture, mask the rectangles find_rects() returns (None: --no-mask), save
    atomically; returns their count. The tree is read before and after the capture
    (it lags the screen after a transition): a capture is kept only if both agree."""
    dest = Path(dest)
    if dest.exists() and dest.read_bytes()[:8] != PNG:
        raise ShotError(f"{dest} exists and is not a PNG: not overwriting")
    for _ in range(2):
        before = find_rects() if find_rects else None
        data = capture()
        rects = find_rects() if find_rects else None
        if rects == before:
            break
    else:
        raise ShotError(
            "the screen changed during the capture: wait_for the new screen, then retry"
        )
    out = data if rects is None else paint(data, rects)  # paint also validates the PNG
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.tmp")
    try:
        with os.fdopen(
            os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
        ) as f:
            f.write(out)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return len(rects or [])


def run(st: dict, a) -> int:
    common.bind(st)
    pyatspi = patterns = None
    if not a.no_mask:
        try:
            import pyatspi  # after bind: it aborts without DISPLAY

            patterns = [re.compile(p, re.I) for p in a.mask_label]
        except ImportError as e:
            raise ShotError("python3-pyatspi missing (run: session.py check)") from e
        except re.error as e:
            raise ShotError(f"bad --mask-label regex: {e}") from e

    def find():
        windows = window_pids(ignore=[e[0] for e in st["procs"].values()])
        return secret_rects(pyatspi, set(a.mask_role), patterns, windows)

    try:
        masked = take(a.file, None if a.no_mask else find)
    except OSError as e:
        raise ShotError(str(e)) from e
    print(f"{a.file} masked={masked}")
    return 0
