"""CONVCTLREQ1 (K49): conveyor control request records.

One request per file, <talk_state>/conveyor_requests/<id>.json, at most 512 bytes. The service
process is the single writer and the only one that prunes expired files; the conveyor only reads,
through parse(), and never writes or deletes in that folder. Nothing public here raises: every
failure is a Refused(reason). There is no free-text field; every string is pattern bound.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import stat
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

VERSION = 1
TTL = 600
MAX_TTL = 86400
MAX_BYTES = 512
MAX_PENDING = 32
MAX_LANES = 12
MAX_TIME = 2**53
FOLDER = "conveyor_requests"
ACTIONS = frozenset({"pause", "resume", "set_lanes", "hold_slice", "release_slice", "stop_slice",
                     "prio_up", "prio_down"})
SLICE_ACTIONS = frozenset({"hold_slice", "release_slice", "stop_slice", "prio_up", "prio_down"})
ORIGINS = frozenset({"local", "remote"})
FIELDS = frozenset({"v", "id", "action", "slice", "n", "origin", "device", "created", "expires", "expect"})
_BOM = b"\xef\xbb\xbf"
_ID = re.compile("[0-9a-f]{32}")
_SLICE = re.compile("[A-Z0-9-]{1,64}")
_DEVICE = re.compile("[0-9a-f]{16}")  # the NETDEVICE1 device id shape (face devices registry)
_EXPECT = re.compile("[0-9TZ:. +-]{1,40}")  # the board "updated" stamp: ISO characters only
_NAME = re.compile("[0-9a-f]{32}\\.json")
_LOCK = threading.Lock()  # one write at a time in the writer process, across Writer instances


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Request:
    id: str
    action: str
    slice: str | None
    n: int | None
    origin: str
    device: str | None
    created: int
    expires: int
    expect: str


def _reject(_value):
    raise ValueError("not allowed")


def _pairs(pairs):
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate key")
    return dict(pairs)


def _int(value, low, high) -> bool:
    return type(value) is int and low <= value <= high


def _match(pattern, value) -> bool:
    return type(value) is str and pattern.fullmatch(value) is not None


def _clock(now) -> bool:
    return type(now) in (int, float) and 0 <= now < MAX_TIME  # NaN and inf fail the range


def _problem(record, ttl):
    """The first broken rule as a reason, or None when the record is exactly valid."""
    if type(record) is not dict or set(record) != FIELDS:
        return "schema"
    if not _int(record["v"], VERSION, VERSION):
        return "version"
    if not _match(_ID, record["id"]):
        return "id"
    action = record["action"]
    if type(action) is not str or action not in ACTIONS:
        return "action"
    if not (_match(_SLICE, record["slice"]) if action in SLICE_ACTIONS else record["slice"] is None):
        return "slice"
    if not (_int(record["n"], 0, MAX_LANES) if action == "set_lanes" else record["n"] is None):
        return "n"
    origin = record["origin"]
    if type(origin) is not str or origin not in ORIGINS:
        return "origin"
    if not (_match(_DEVICE, record["device"]) if origin == "remote" else record["device"] is None):
        return "device"
    if not _int(record["created"], 0, MAX_TIME - 1) or not _int(record["expires"], 0, MAX_TIME + MAX_TTL):
        return "time"
    span = record["expires"] - record["created"]
    if not (_int(span, 1, MAX_TTL) if ttl is None else span == ttl):  # None: the record's own ttl
        return "time"
    if not _match(_EXPECT, record["expect"]):
        return "expect"
    return None


def parse(raw, now, *, ttl=TTL):
    """Request | Refused for the bytes of one request file, judged at the injected clock now."""
    if not _clock(now):
        return Refused("clock")
    if not _int(ttl, 1, MAX_TTL):
        return Refused("ttl")
    return _parse(raw, now, ttl)


def _parse(raw, now, ttl):
    if type(raw) is not bytes:
        return Refused("not_bytes")
    if len(raw) > MAX_BYTES:
        return Refused("too_large")
    if raw.startswith(_BOM):
        return Refused("bom")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return Refused("encoding")
    try:
        record = json.loads(text, object_pairs_hook=_pairs, parse_float=_reject, parse_constant=_reject)
    except (ValueError, RecursionError):
        return Refused("malformed")
    reason = _problem(record, ttl)
    if reason is not None:
        return Refused(reason)
    if now >= record["expires"]:
        return Refused("expired")
    if now < record["created"]:
        return Refused("future")
    return Request(record["id"], record["action"], record["slice"], record["n"], record["origin"],
                   record["device"], record["created"], record["expires"], record["expect"])


def _plain(st) -> bool:
    """A regular file that is no reparse point (job_registry._not_plain, inverted)."""
    return stat.S_ISREG(st.st_mode) and not getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT


_READ_FLAGS = (os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
               | getattr(os, "O_NOFOLLOW", 0))  # O_NOFOLLOW is absent on Windows: the fstat check covers it


def _read(path):
    """The bytes of one request file, or None: a link, junction, directory or swapped file is never read.

    A link present at the lstat is refused before any open (no UNC network I/O).
    shortcut: a link swapped in after the lstat is opened, then refused by fstat (Windows has no O_NOFOLLOW).
    """
    try:
        before = os.lstat(path)
        if not _plain(before):
            return None
        with os.fdopen(os.open(path, _READ_FLAGS), "rb") as handle:
            st = os.fstat(handle.fileno())
            if not _plain(st) or (st.st_ino, st.st_dev) != (before.st_ino, before.st_dev):
                return None  # swapped between the lstat and the open
            raw = handle.read(MAX_BYTES + 1)
    except (OSError, ValueError):
        return None
    return raw if len(raw) <= MAX_BYTES else None


def _pending(folder, now, first) -> int:
    """Count live requests and prune expired ones; a file this writer cannot judge counts and stays.

    A stored record is judged by its own ttl (expires - created, at most MAX_TTL), so a ttl change
    between writers never strands old records. An expired record that cannot be deleted yet (a
    reader holds it open on Windows) does not count; a later submit retries the prune.
    """
    count = 0
    for path in folder.iterdir():
        if _NAME.fullmatch(path.name) is None:
            continue  # temp files and strangers are not requests
        raw = _read(path)
        verdict = _parse(raw, now, None) if raw is not None else Refused("unreadable")
        if verdict == Refused("expired"):
            if _moved(folder, first):
                break  # the caller refuses with "link"
            try:
                path.unlink(missing_ok=True)  # the only prune, and only by the single writer
            except OSError:
                pass
        else:
            count += 1
    return count


def _linked(st) -> bool:
    """True for a symlink or a reparse point (a Windows junction): such a folder is never followed."""
    reparse = getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    return stat.S_ISLNK(st.st_mode) or bool(reparse)


def _moved(folder, first) -> bool:
    """True when the folder was swapped after its first lstat (a link or another directory).

    shortcut: narrows the swap window but cannot close it on Windows (no dir_fd); fine for one writer.
    """
    st = folder.lstat()
    return _linked(st) or (st.st_dev, st.st_ino) != (first.st_dev, first.st_ino)


def _write(folder, target, data) -> None:
    fd, temp = tempfile.mkstemp(prefix=".", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


class Writer:
    """The single writer (the service process): builds, checks, writes and prunes request files.

    Local and remote commands go through the same submit(); the phone never writes here itself.
    """

    def __init__(self, talk_state, *, ttl=TTL, token=None) -> None:
        self._root = talk_state
        self._ttl = ttl
        self._token = token if token is not None else (lambda: secrets.token_hex(16))
        self._used = set()  # ids stay used after their file is pruned: single use

    def submit(self, action, *, slice=None, n=None, origin="local", device=None, expect=None, now=None):
        """Request (written) | Refused(reason). Never raises."""
        try:
            return self._submit(action, slice, n, origin, device, expect, now)
        except Exception:
            return Refused("io")

    def _submit(self, action, slice_, n, origin, device, expect, now):
        if not _clock(now):
            return Refused("clock")
        if not _int(self._ttl, 1, MAX_TTL):
            return Refused("ttl")
        created = int(now)
        rid = self._token()
        record = {"v": VERSION, "id": rid, "action": action, "slice": slice_, "n": n, "origin": origin,
                  "device": device, "created": created, "expires": created + self._ttl, "expect": expect}
        reason = _problem(record, self._ttl)
        if reason is not None:
            return Refused(reason)
        data = json.dumps(record, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")
        checked = parse(data, now, ttl=self._ttl)  # never write what the reader would refuse
        if isinstance(checked, Refused):
            return checked
        folder = Path(self._root) / FOLDER
        with _LOCK:
            if rid in self._used:
                return Refused("duplicate")
            try:
                folder.mkdir(parents=True)
            except FileExistsError:
                pass  # also a dangling link: the lstat below refuses it
            first = folder.lstat()
            if _linked(first):
                return Refused("link")  # before listing, pruning or writing
            target = folder / f"{rid}.json"
            if target.exists():
                self._used.add(rid)
                return Refused("duplicate")
            count = _pending(folder, now, first)
            if _moved(folder, first):
                return Refused("link")  # swapped while listing: nothing more is pruned or written
            if count >= MAX_PENDING:
                return Refused("busy")
            _write(folder, target, data)
            self._used.add(rid)
        return checked
