"""Kalanlar dosyası yazıcısı (the "what is left" file writer, TALKREMAIN1).

write(state_dir, title, rows, now) -> Written(bytes) | Refused(reason); it never raises.
The target is <state_dir>/remaining.json, written atomically through a
remaining.json.<hex>.tmp file in the same directory. Text fields are cleaned
first, then checked; a value over a limit is refused, never cut. The module
reads only its own file (read_rows) and deletes nothing but its own temp file.
"""

import json
import math
import os
import re
import secrets
import time
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

NAME = "remaining.json"
MAX_BYTES = 64 * 1024
MAX_ROWS = 20
MAX_NOW = 4102444800
TONES = frozenset({"normal", "needs_you", "later"})
ROW_KEYS = frozenset({"part", "work", "status", "tone"})
LIMITS = {"part": (1, 40), "work": (0, 160), "status": (0, 24)}

_NEWLINES = re.compile("[\r\n\t\u2028\u2029]")
_DROP = re.compile("[\x00-\x1f\x7f-\x9f\u061c\u202a-\u202e\u2066-\u2069\u200e\u200f\u200b-\u200d\ufeff]")
_SPACES = re.compile(" {2,}")
_SURROGATE = re.compile("[\ud800-\udfff]")
_SHORT = re.compile(r"~\d")
_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"{p}{n}" for p in ("COM", "LPT") for n in range(1, 10)}


@dataclass(frozen=True)
class Written:
    bytes: int  # size of the file written


@dataclass(frozen=True)
class Refused:
    reason: str


def clean(text):
    """Newlines/tabs -> space, controls/bidi/zero-width and every format (Cf) char removed, spaces collapsed, ends stripped."""
    text = "".join(c for c in _DROP.sub("", _NEWLINES.sub(" ", text)) if unicodedata.category(c) != "Cf")
    return _SPACES.sub(" ", text).strip()


def _text(value, field, low, high):
    if type(value) is not str:
        return Refused(field)
    value = clean(value)
    # lone surrogates cannot be written as UTF-8: refused, not dropped
    if not low <= len(value) <= high or _SURROGATE.search(value):
        return Refused(field)
    return value


def _now(now):
    if type(now) is int:
        return now if 0 <= now <= MAX_NOW else None
    if type(now) is float and math.isfinite(now) and 0 <= now <= MAX_NOW:
        return int(now)
    return None


def _row(raw):
    if not isinstance(raw, Mapping):
        return Refused("row")
    try:
        row = dict(raw.items())
    except Exception:
        return Refused("row")
    if len(row) != len(ROW_KEYS) or any(type(k) is not str for k in row) or set(row) != ROW_KEYS:
        return Refused("row")
    out = {}
    for key, (low, high) in LIMITS.items():
        out[key] = _text(row[key], key, low, high)
        if isinstance(out[key], Refused):
            return out[key]
    tone = _text(row["tone"], "tone", 0, 16)
    if isinstance(tone, Refused) or tone not in TONES:
        return Refused("tone")
    out["tone"] = tone
    return out


def _directory(state_dir):
    """The resolved state directory, or None. Lexical checks run before any file system call."""
    if not isinstance(state_dir, (str, os.PathLike)):
        return None
    try:
        raw = os.fspath(state_dir)
        if type(raw) is not str or "\x00" in raw:
            return None
        path = Path(raw)
        if not (len(path.drive) == 2 and path.drive[1] == ":" and path.root) or ":" in raw[2:]:
            return None  # only X:\... paths: no UNC, device, \\?\ or drive-relative form
        if str(path) != raw or ".." in path.parts:
            return None  # canonical form only: no ".", "..", "/", doubled or trailing separator
        for part in path.parts[1:]:
            if _SHORT.search(part) or part[-1] in ". " or part.split(".")[0].upper().rstrip(" ") in _RESERVED:
                return None
        resolved = path.resolve(strict=True)
        if str(resolved).startswith(("\\\\", "//")) or not resolved.is_dir():
            return None
        return resolved if resolved.parts[-2:] == ("talk", "state") else None
    except Exception:  # a hostile __fspath__, a bad path, a loop: all refused as "path"
        return None


def _encode(title, rows, now):
    """The checked file bytes, or a Refused naming the first bad field."""
    updated = _now(now)
    if updated is None:
        return Refused("now")
    title = _text(title, "title", 1, 60)
    if isinstance(title, Refused):
        return title
    if type(rows) is not list:
        return Refused("rows")
    snapshot = list(rows)  # a row's items() may change the caller's list while it is checked
    if len(snapshot) > MAX_ROWS:
        return Refused("rows")
    cleaned = []
    for raw in snapshot:
        row = _row(raw)
        if isinstance(row, Refused):
            return row
        cleaned.append(row)
    if len(rows) != len(snapshot) or any(a is not b for a, b in zip(rows, snapshot)):
        return Refused("rows")  # the list changed during the check: refused, not written stale
    doc = {"v": 1, "title": title, "updated": updated, "rows": cleaned}
    data = (json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    return Refused("too_large") if len(data) > MAX_BYTES else data


_BUSY_RETRIES = 25
_BUSY_WAIT_SECONDS = 0.04


def _retry_busy(action):
    """A reader holding the target open makes os.replace raise PermissionError on Windows: wait and retry."""
    for attempt in range(_BUSY_RETRIES):
        try:
            return action()
        except PermissionError:
            if attempt == _BUSY_RETRIES - 1:
                raise
            time.sleep(_BUSY_WAIT_SECONDS)


def _replace(data, folder):
    tmp = folder / f"{NAME}.{secrets.token_hex(8)}.tmp"
    created = False
    try:
        with open(tmp, "xb") as handle:
            created = True
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        _retry_busy(lambda: os.replace(tmp, folder / NAME))
        return Written(len(data))
    except Exception:
        if created:
            try:
                os.remove(tmp)
            except OSError:
                pass
        return Refused("io")


def write(state_dir, title, rows, now):
    """Write <state_dir>/remaining.json atomically. Never raises."""
    try:
        data = _encode(title, rows, now)
        if isinstance(data, Refused):
            return data
        folder = _directory(state_dir)
        if folder is None:
            return Refused("path")
        return _replace(data, folder)
    except Exception:
        return Refused("io")


LOCK_NAME = NAME + ".lock"
_LOCK_TRIES = 125  # x _LOCK_WAIT_SECONDS: a bounded wait of about 5 s, then Refused("busy")
_LOCK_WAIT_SECONDS = 0.04
_REPARSE = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT
_REGULAR = 0o100000  # S_IFREG
_FORMAT = 0o170000  # S_IFMT


def _os_lock(fd, unlock=False):
    """One-byte OS lock on fd (the n6_lease pattern): raises OSError when another handle holds it."""
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, 0)
        msvcrt.locking(fd, msvcrt.LK_UNLCK if unlock else msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN if unlock else fcntl.LOCK_EX | fcntl.LOCK_NB)


def _plain(info):
    """A regular file that is not a link or reparse point (junction, symlink)."""
    return info.st_mode & _FORMAT == _REGULAR and not getattr(info, "st_file_attributes", 0) & _REPARSE


def with_lock(state_dir, action):
    """REMAININGADD1FIX2 F1: run action() holding the cross-process lock <state_dir>/remaining.json.lock.

    Every read-modify-write of remaining.json (the face's add/remove and scripts/remaining_set.py) runs
    here, so no writer overwrites another's row. Not reentrant: action must not call with_lock again.
    Returns action()'s result; Refused("path") for a bad folder, Refused("busy") after the bounded
    wait, Refused("io") when the lock file is not a plain file or action raises. Never raises.
    """
    try:
        folder = _directory(state_dir)
        if folder is None:
            return Refused("path")
        path = folder / LOCK_NAME
        try:
            if not _plain(os.lstat(path)):
                return Refused("io")
        except FileNotFoundError:
            pass
        fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except Exception:
        return Refused("io")
    try:
        info = os.fstat(fd)
        if info.st_mode & _FORMAT != _REGULAR:
            return Refused("io")
        after = os.lstat(path)  # FIX3 I7: a link planted between the lstat above and os.open
        if not _plain(after) or not os.path.samestat(info, after):
            return Refused("io")
        for attempt in range(_LOCK_TRIES):
            try:
                _os_lock(fd)
                break
            except OSError:
                if attempt == _LOCK_TRIES - 1:
                    return Refused("busy")
                time.sleep(_LOCK_WAIT_SECONDS)
        try:
            return action()
        except Exception:
            return Refused("io")
        finally:
            try:
                _os_lock(fd, unlock=True)
            except OSError:
                pass
    except Exception:
        return Refused("io")
    finally:
        os.close(fd)


DEFAULT_TITLE = "Kalanlar"


def _pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(key)
        out[key] = value
    return out


def _no_constant(name):
    raise ValueError(name)


def read_rows(state_dir):
    """REMAININGADD1: (title, rows) of the current file, strictly; (DEFAULT_TITLE, []) when missing.

    The size cap is checked before parsing; a corrupt, oversized or unknown-key file is
    Refused("list_corrupt") and is never rewritten. Never raises.
    """
    try:
        folder = _directory(state_dir)
        if folder is None or isinstance(folder, Refused):
            return Refused("path")
        try:
            # F4: a link or junction (even a dangling one) is corrupt, never followed or read as missing
            if not _plain(os.lstat(Path(folder) / NAME)):
                return Refused("list_corrupt")
            with open(Path(folder) / NAME, "rb") as handle:
                if os.fstat(handle.fileno()).st_size > MAX_BYTES:
                    return Refused("list_corrupt")
                data = handle.read(MAX_BYTES + 1)
        except FileNotFoundError:
            return DEFAULT_TITLE, []
        except OSError:
            return Refused("list_corrupt")
        if len(data) > MAX_BYTES:
            return Refused("list_corrupt")
        doc = json.loads(data.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_no_constant)
        if type(doc) is not dict or set(doc) != {"v", "title", "updated", "rows"} or type(doc["v"]) is not int or doc["v"] != 1:
            return Refused("list_corrupt")
        title, updated, rows = doc["title"], doc["updated"], doc["rows"]
        if _text(title, "title", 1, 60) != title:
            return Refused("list_corrupt")
        if not (type(updated) in (int, float) and math.isfinite(updated) and 0 <= updated <= MAX_NOW):
            return Refused("list_corrupt")
        if type(rows) is not list or len(rows) > MAX_ROWS or any(type(r) is not dict or _row(r) != r for r in rows):
            return Refused("list_corrupt")
        return title, list(rows)
    except Exception:
        return Refused("list_corrupt")
