"""SHOTCAP1: a PNG of ONE target window for the job process; never the whole screen.

Window state comes from injected queries, checked before and again after the grab, so
a window that lost focus or got covered meanwhile is not written. The PNG goes only
under job_dir/shots/ with a unique name; prune() removes shots older than 7 days there.
Qt is imported lazily and only here. Public functions never raise: they return Refused.
"""
from __future__ import annotations

import dataclasses
import os
import re
import uuid
from pathlib import Path

KEEP_SECONDS = 7 * 24 * 3600
SHOTS_DIR = "shots"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_MAX_HWND = 2**31  # shiboken passes a WId as a 4-byte signed long; HWND values fit in it
_MAX_AT = 1e12  # seconds; keeps the stamp in the file name to at most 15 digits
_NAME = re.compile(r"shot-([0-9]{1,15})-[0-9a-f]{32}\.png")
_QUERIES = ("is_window", "is_minimized", "is_visible", "is_foreground", "is_covered")


@dataclasses.dataclass(frozen=True)
class Shot:
    path: str
    w: int
    h: int
    at: float


@dataclasses.dataclass(frozen=True)
class Refused:
    reason: str


_INTERNAL_ERROR = Refused("internal_error")  # prebuilt: the except path makes no call


def capture(hwnd, job_dir, clock, *, is_window, is_minimized, is_visible, is_foreground,
            is_covered, grab=None) -> Shot | Refused:
    """Each is_*(hwnd) returns a bool; grab(hwnd) returns a QImage or QPixmap of that window."""
    try:
        return _capture(hwnd, job_dir, clock, grab if grab is not None else _qt_grab_window, {
            "is_window": is_window, "is_minimized": is_minimized, "is_visible": is_visible,
            "is_foreground": is_foreground, "is_covered": is_covered})
    except Exception:  # RecursionError included; nothing escapes
        return _INTERNAL_ERROR


def prune(job_dir, clock) -> int | Refused:
    """Delete this module's shots older than KEEP_SECONDS in job_dir/shots only; returns the count."""
    try:
        return _prune(job_dir, clock)
    except Exception:
        return _INTERNAL_ERROR


def _is_hwnd(hwnd) -> bool:
    return type(hwnd) is int and 0 < hwnd < _MAX_HWND


def _qt_grab_window(hwnd):
    """The real grabber: one target window's handle only, never 0 (the whole screen); else None."""
    if not _is_hwnd(hwnd):
        return None
    try:
        from PySide6.QtGui import QGuiApplication

        screen = QGuiApplication.primaryScreen() if QGuiApplication.instance() else None
        return None if screen is None else screen.grabWindow(hwnd)
    except Exception:
        return None


def _capture(hwnd, job_dir, clock, grab, queries) -> Shot | Refused:
    if not _is_hwnd(hwnd):
        return Refused("bad_hwnd")
    if not all(callable(f) for f in (clock, grab, *queries.values())):
        return Refused("bad_collaborator")
    root = _job_dir(job_dir)
    if isinstance(root, Refused):
        return root
    at = _now(clock)
    if isinstance(at, Refused):
        return at
    refused = _window_refusal(hwnd, queries)
    if refused is not None:
        return refused
    try:
        image = grab(hwnd)
    except Exception:
        return Refused("grab_failed")
    refused = _window_refusal(hwnd, queries)  # it may have changed during the grab
    if refused is not None:
        return refused
    encoded = _encode(image)
    if isinstance(encoded, Refused):
        return encoded
    data, w, h = encoded
    shots = _shots_dir(root, create=True)
    if isinstance(shots, Refused):
        return shots
    path = shots / f"shot-{int(at * 1000)}-{uuid.uuid4().hex}.png"
    try:
        fh = open(path, "xb")  # exclusive create: never overwrites
    except OSError:
        return Refused("write_failed")
    try:
        with fh:
            fh.write(data)
    except OSError:
        try:
            path.unlink()  # only a file this call created
        except OSError:
            pass
        return Refused("write_failed")
    return Shot(str(path), w, h, at)


def _window_refusal(hwnd, queries) -> Refused | None:
    answers = {}
    for name in _QUERIES:
        try:
            value = queries[name](hwnd)
        except Exception:
            return Refused("query_failed")
        if type(value) is not bool:
            return Refused("bad_query")
        answers[name] = value
    if not answers["is_window"]:
        return Refused("invalid_window")
    if answers["is_minimized"]:
        return Refused("minimized")
    if not answers["is_visible"]:
        return Refused("invisible")
    if not answers["is_foreground"]:
        return Refused("not_foreground")
    if answers["is_covered"]:
        return Refused("covered")
    return None


def _now(clock) -> float | Refused:
    try:
        raw = clock()
        if type(raw) not in (int, float):
            return Refused("bad_clock")
        at = float(raw)  # OverflowError on a huge int
    except Exception:
        return Refused("bad_clock")
    if not 0 <= at < _MAX_AT:  # NaN fails every comparison
        return Refused("bad_clock")
    return at


def _job_dir(job_dir) -> Path | Refused:
    """An absolute, existing, canonical folder: no '..', no link or junction, no 8.3 alias."""
    if not isinstance(job_dir, (str, os.PathLike)):
        return Refused("bad_job_dir")
    text = os.fspath(job_dir)
    if type(text) is not str or not text or "\x00" in text or text[:2] in ("\\\\", "//", "\\/", "/\\"):
        return Refused("bad_job_dir")
    if ".." in re.split(r"[\\/]", text):
        return Refused("bad_job_dir")
    path = Path(text)
    if not path.is_absolute():
        return Refused("bad_job_dir")
    try:
        real = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return Refused("no_job_dir")
    # resolve() follows links and expands short names; any difference means the path is not canonical
    if os.path.normcase(str(real)) != os.path.normcase(os.path.abspath(text)) or not real.is_dir():
        return Refused("bad_job_dir")
    return real


def _shots_dir(root: Path, create: bool) -> Path | Refused | None:
    shots = root / SHOTS_DIR
    if create:
        try:
            shots.mkdir()
        except FileExistsError:
            pass
        except OSError:
            return Refused("write_failed")
    elif not os.path.lexists(shots):
        return None
    if shots.is_symlink() or shots.is_junction() or not shots.is_dir():
        return Refused("bad_shots_dir")
    return shots


def _encode(image) -> tuple[bytes, int, int] | Refused:
    try:
        from PySide6.QtCore import QBuffer, QIODevice
        from PySide6.QtGui import QImage, QPixmap
    except Exception:
        return Refused("no_qt")
    if not isinstance(image, (QImage, QPixmap)) or image.isNull():
        return Refused("empty_image")
    buffer = QBuffer()
    if not buffer.open(QIODevice.OpenModeFlag.WriteOnly) or not image.save(buffer, "PNG"):
        return Refused("encode_failed")
    data = bytes(buffer.data())
    if not data.startswith(PNG_MAGIC):
        return Refused("encode_failed")
    return data, image.width(), image.height()


def _prune(job_dir, clock) -> int | Refused:
    if not callable(clock):
        return Refused("bad_collaborator")
    root = _job_dir(job_dir)
    if isinstance(root, Refused):
        return root
    now = _now(clock)
    if isinstance(now, Refused):
        return now
    shots = _shots_dir(root, create=False)
    if shots is None:
        return 0
    if isinstance(shots, Refused):
        return shots
    removed = 0
    with os.scandir(shots) as entries:  # this folder only; no recursion
        for entry in entries:
            match = _NAME.fullmatch(entry.name)
            if match is None or not entry.is_file(follow_symlinks=False):
                continue
            # age from the stamp capture() put in the name, so one injected clock decides
            if now - int(match.group(1)) / 1000 > KEEP_SECONDS:
                try:
                    os.unlink(entry.path)
                    removed += 1
                except OSError:
                    pass
    return removed
