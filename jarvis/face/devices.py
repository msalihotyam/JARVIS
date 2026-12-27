"""FACEDEV1: remote-window device registry and one-time pairing codes.

Pure logic over one state file, <root>/talk/state/devices.json; no network. A device pairs
once with an 8-digit code and gets a 32-byte key back, once. The code's hash lives only in
this Registry's memory, so only the serving process can issue it; the CLI only lists and revokes.
Only SHA-256 hashes of keys are stored; every check re-reads the file, so a CLI revoke is seen.
A missing file means no devices; an unreadable or malformed file refuses every call.
A revoke that could not be written is never reported as done, and this Registry refuses that device from then on.
Writers take an OS lock on devices.writer.lock, which the system frees with the process that holds it; the file
itself is never deleted and its existence means nothing. For the time of a write they also hold devices.lock, by
its existence, as older builds do. A lock that cannot be used at all refuses pair and
revoke; a check still gives the true answer from the file and only leaves its last_seen note out.
Keys and codes never reach a log, a repr, an exception message or the file.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import tempfile
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None
    import fcntl

CODE_TTL = 300
MAX_ATTEMPTS = 5
MAX_DEVICES = 4  # live (not revoked) devices
MAX_RECORDS = 16  # revoked records kept for list(); pair drops the oldest revoked past this
SEEN_EVERY = 60
MAX_NAME = 40
MAX_FILE_BYTES = 64 * 1024
MAX_TIME = 2**53
LOCK_WAIT = 2.0
LOCK_STALE = 30.0  # the age at which older builds take devices.lock for left behind
REPLACE_WAIT = 1.0  # below LOCK_WAIT, so a writer that retries does not time out the one waiting for its lock
SEEN_WAIT = 0.05  # the last_seen write: tried again SEEN_EVERY later, so it never holds the lock for long
READ_WAIT = 0.25
RETRY = 0.002
VERSION = 1
FIELDS = {"id", "name", "key_hash", "created", "last_seen", "revoked"}
_ID = re.compile("[0-9a-f]{16}")
_HASH = re.compile("[0-9a-f]{64}")
_CODE = re.compile("[0-9]{8}")
_KEY = re.compile("[A-Z2-7]{52}")  # base32 of 32 bytes, padding stripped


@dataclass(frozen=True)
class Refusal:
    reason: str


@dataclass(frozen=True)
class Device:
    id: str
    name: str
    created: int
    last_seen: int
    revoked: bool


@dataclass(frozen=True)
class Paired:
    device: Device
    key: str = field(repr=False)


@dataclass
class _Code:
    digest: str = field(repr=False)
    issued: float
    attempts: int = 0
    latest: float = 0.0  # the latest now seen for this code; a smaller one later burns it


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def _now(now) -> float:
    if type(now) not in (int, float) or not 0 <= now < MAX_TIME:  # NaN and inf fail the range
        raise ValueError("clock value out of range")
    return now


def clean_name(name) -> str:
    """Printable label: no control/format/surrogate/private chars, whitespace collapsed."""
    if type(name) is not str:
        return ""
    kept = "".join(" " if ch.isspace() else ch for ch in name[: MAX_NAME * 4]
                   if ch.isspace() or unicodedata.category(ch)[0] != "C")
    # filter before NFC: dropping a format char between a letter and its mark would leave a non-NFC label
    return " ".join(unicodedata.normalize("NFC", kept).split())[:MAX_NAME].strip()


def _reject(_value):
    raise ValueError("not allowed")


def _pairs(pairs):
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate key")
    return dict(pairs)


def _time_ok(value) -> bool:
    return type(value) is int and 0 <= value < MAX_TIME


def _valid(record) -> bool:
    return (type(record) is dict and set(record) == FIELDS
            and type(record["id"]) is str and _ID.fullmatch(record["id"]) is not None
            and type(record["key_hash"]) is str and _HASH.fullmatch(record["key_hash"]) is not None
            and type(record["name"]) is str and record["name"] != "" and clean_name(record["name"]) == record["name"]
            and _time_ok(record["created"]) and _time_ok(record["last_seen"])
            and type(record["revoked"]) is bool)


def _parse(raw: bytes):
    """The device list, or None when the bytes are not exactly a valid registry."""
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs,
                          parse_float=_reject, parse_constant=_reject)
    except (ValueError, RecursionError, UnicodeDecodeError):
        return None
    if type(data) is not dict or set(data) != {"version", "devices"} or type(data["version"]) is not int \
            or data["version"] != VERSION or type(data["devices"]) is not list:
        return None
    records = data["devices"]
    if len(records) > MAX_RECORDS or not all(_valid(r) for r in records):
        return None
    if len({r["id"] for r in records}) != len(records) or len({r["key_hash"] for r in records}) != len(records):
        return None
    if sum(not r["revoked"] for r in records) > MAX_DEVICES:
        return None
    return records


def _device(record) -> Device:
    return Device(record["id"], record["name"], record["created"], record["last_seen"], record["revoked"])


_FILE = threading.Lock()  # one open or replace at a time in this process; a leaf: nothing is taken while it is held


def _patient(action, wait):
    """action(), tried again for wait seconds: Windows refuses to replace a file while anyone has it open, and to
    open one that is being replaced. _FILE keeps this process's threads apart, the retry is for other processes."""
    deadline = time.monotonic() + wait
    while True:
        try:
            with _FILE:
                return action()
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(RETRY)


class RegistryBusy(TimeoutError):
    """A living writer held the registry for LOCK_WAIT. Temporary: ask again; it says nothing about a key."""


class LockUnusable(OSError):
    """A lock file cannot be made, opened or locked at all: no sign of a living writer, and no safe write either."""


def _take(fd):
    """Lock the first byte of the open file, or PermissionError (Windows) / BlockingIOError while another handle has it."""
    if msvcrt:
        os.lseek(fd, 0, os.SEEK_SET)  # locking() starts at the current position
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _release(fd):
    with contextlib.suppress(OSError):  # close() frees it anyway; finished work must not look failed
        if msvcrt:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def _older_lock(path, deadline):
    """Hold devices.lock as older builds do: made by its existence, broken after LOCK_STALE, removed after. An older
    service can run beside this one for a moment in an update. This second lock can go once no older build can run."""
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            break
        except (FileExistsError, PermissionError) as error:  # Windows: PermissionError while it is being deleted
            with contextlib.suppress(OSError):
                seen = path.stat()  # never opened: an open reader would make the older holder's unlink fail
                # older builds leave it empty; with a byte it is of this build, whose writer is dead: we hold its lock
                if seen.st_size or time.time() - seen.st_mtime > LOCK_STALE:
                    path.unlink()
                    continue
            if time.monotonic() >= deadline:
                try:
                    shut = path.is_dir() or not os.access(path, os.W_OK) and (
                        path.exists() or isinstance(error, PermissionError))
                except OSError:  # even its stat is denied, e.g. a link into a folder without access
                    shut = True
                if shut:
                    raise LockUnusable("registry lock unusable") from error  # read-only, no access, or a folder
                raise RegistryBusy("registry busy") from None
            time.sleep(0.01)
        except OSError as error:
            raise LockUnusable("registry lock unusable") from error
    try:
        with contextlib.suppress(OSError):
            os.write(fd, b"1")
        yield
    finally:
        os.close(fd)
        with contextlib.suppress(OSError):  # finished work must not look failed
            path.unlink(missing_ok=True)


_DENIED: dict = {}  # registry file -> ids a revoke was asked for in this process, whichever Registry was asked


class Registry:
    """Who may open a remote window. The file is re-read on every call, so a revoke elsewhere holds."""

    def __init__(self, root) -> None:
        self.path = Path(root) / "talk" / "state" / "devices.json"
        self._code: _Code | None = None
        self._mutex = threading.Lock()  # one pair/issue at a time, so parallel guesses cannot pass the attempt cap
        # never released, so a revoke that failed still refuses here; one set per file for every Registry on it
        self._denied = _DENIED.setdefault(os.path.realpath(self.path), set())
        self._tried = {}  # device id -> now of its last_seen write that failed or found no usable lock
        self._on_revoke = []  # VIEWDEV1C: every Server sharing this registry forgets a revoked device's state

    def __repr__(self) -> str:
        return f"Registry({str(self.path)!r})"

    @contextlib.contextmanager
    def _locked(self):
        """One writer at a time across processes, so a stale read-modify-write never undoes a revoke.
        RegistryBusy when a living writer kept it for LOCK_WAIT, LockUnusable when it cannot be taken at all;
        then nothing was read or written."""
        lock = self.path.with_name("devices.writer.lock")
        deadline = time.monotonic() + LOCK_WAIT
        fd = None
        try:
            while True:
                try:
                    if fd is None:
                        lock.parent.mkdir(parents=True, exist_ok=True)
                        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
                    _take(fd)
                    break
                except (PermissionError, BlockingIOError) as error:  # held; any other OSError fails at once
                    if time.monotonic() >= deadline:
                        if fd is None:  # the file never opened (read-only, a folder): broken, not a living writer
                            raise LockUnusable("registry lock unusable") from error
                        raise RegistryBusy("registry busy") from None
                    time.sleep(0.01)
                except OSError as error:  # no byte lock on this drive, no folder to put it in
                    raise LockUnusable("registry lock unusable") from error
            try:
                with _older_lock(self.path.with_name("devices.lock"), deadline):
                    yield
            finally:
                _release(fd)
        finally:
            if fd is not None:
                os.close(fd)

    def lock_refusal(self):
        """None when a write could take the lock now, else the Refusal it would meet. Writes no record."""
        try:
            with self._locked():
                return None
        except RegistryBusy:
            return Refusal("registry_busy")
        except OSError:
            return Refusal("registry_unreadable")

    def _read(self) -> bytes:
        with open(self.path, "rb") as handle:  # one read, then closed: an open reader blocks the writer's replace
            return handle.read(MAX_FILE_BYTES + 1)

    def _load(self):
        try:
            raw = _patient(self._read, READ_WAIT)
        except FileNotFoundError:
            return []
        except OSError:
            return None
        return None if len(raw) > MAX_FILE_BYTES else _parse(raw)

    def _due(self, record, now) -> bool:
        """last_seen is old. A failed write counts too, or every poll would take the lock while the file is held."""
        return now - max(record["last_seen"], self._tried.get(record["id"], 0)) >= SEEN_EVERY

    def _write(self, records, wait=SEEN_WAIT) -> None:
        text = json.dumps({"version": VERSION, "devices": records}, ensure_ascii=True, allow_nan=False, indent=1)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix=".devices-", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="ascii") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            _patient(lambda: os.replace(temp, self.path), wait)
        except BaseException:
            Path(temp).unlink(missing_ok=True)
            raise

    def issue_code(self, now) -> str:
        """A fresh 8-digit code; any older code dies. Only its hash stays, in memory."""
        now = _now(now)
        code = f"{secrets.randbelow(10**8):08d}"
        with self._mutex:
            self._code = _Code(_digest(code), now, latest=now)
        return code

    def pair(self, code, name, now):
        """Paired(device, key) once, or Refusal. The attempt is counted before the comparison."""
        now = _now(now)
        with self._mutex:
            live = self._code
            if live is None:
                return Refusal("no_code")
            if not live.latest <= now < live.issued + CODE_TTL:  # a clock that went back, even below a later try, expires
                self._code = None
                return Refusal("expired")
            live.latest = now  # every attempt counts, even one that times out on the lock or is refused below
            try:
                with self._locked():
                    return self._pair(live, code, name, now)
            except LockUnusable:
                return Refusal("registry_unreadable")

    def _pair(self, live, code, name, now):
        label = clean_name(name)
        if not label or clean_name(label) != label:  # never write a name the loader would reject
            return Refusal("bad_name")
        records = self._load()
        if records is None:
            return Refusal("registry_unreadable")
        if sum(not r["revoked"] for r in records) >= MAX_DEVICES:
            return Refusal("too_many_devices")
        live.attempts += 1
        ok = type(code) is str and _CODE.fullmatch(code) is not None \
            and hmac.compare_digest(_digest(code), live.digest)
        if not ok:
            if live.attempts >= MAX_ATTEMPTS:
                self._code = None
            return Refusal("wrong_code")
        self._code = None
        key = base64.b32encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")
        stamp = int(now)
        record = {"id": secrets.token_hex(8), "name": label, "key_hash": _digest(key),
                  "created": stamp, "last_seen": stamp, "revoked": False}
        revoked = [r for r in records if r["revoked"]]
        drop = {id(r) for r in sorted(revoked, key=lambda r: r["created"])[:max(0, len(records) + 1 - MAX_RECORDS)]}
        self._write([r for r in records if id(r) not in drop] + [record], REPLACE_WAIT)
        return Paired(_device(record), key)

    def check(self, key, now):
        """The device id for a valid key, or Refusal. Shape first, then a constant-time hash compare."""
        now = _now(now)
        if type(key) is not str or _KEY.fullmatch(key) is None:
            return Refusal("bad_key")
        records = self._load()
        if records is None:
            return Refusal("registry_unreadable")
        digest = _digest(key)
        found = None
        for record in records:  # no early exit: every hash is compared
            if hmac.compare_digest(record["key_hash"], digest):
                found = record
        if found is None:
            return Refusal("unknown_key")
        if found["revoked"] or found["id"] in self._denied:
            return Refusal("revoked")
        if self._due(found, now):
            try:
                with self._locked():  # re-read under the lock: only last_seen changes, a fresh revoke stays
                    fresh, record = self._reread(found["id"])
                    if type(record) is Refusal:
                        return record
                    # re-check on the fresh record: a racing check may have written a later now
                    if self._due(record, now):
                        record["last_seen"] = int(now)
                        try:
                            self._write(fresh)
                        except OSError:  # bookkeeping: must not lock a valid device out
                            self._tried[found["id"]] = now
            except RegistryBusy:
                # no lock, no answer: a revoke may be in progress; one asked for here is known. Temporary, not a bad key
                return Refusal("revoked" if found["id"] in self._denied else "registry_busy")
            except OSError:  # no usable lock: the note is left out and not tried again on every poll
                self._tried[found["id"]] = now
                _fresh, record = self._reread(found["id"])  # the try may have waited; the answer is of now
                if type(record) is Refusal:
                    return record
        return found["id"]

    def _reread(self, device_id):
        """(records, its record) from the file as it is now; the record is a Refusal when the device may not go on."""
        records = self._load()
        if records is None:
            # readable a moment ago: temporary, so answered like a busy registry and the client keeps its key
            return None, Refusal("revoked" if device_id in self._denied else "registry_busy")
        record = next((r for r in records if r["id"] == device_id), None)
        if record is None or record["revoked"] or device_id in self._denied:
            return records, Refusal("revoked")  # while this check waited for the lock
        return records, record

    def revoke(self, device_id):
        """Mark device_id revoked; then (VIEWDEV1C) every on_revoke callback hears it, outside the file lock.
        A Device means it is on disk. Refusal (registry_unreadable: also no usable lock) or RegistryBusy means it is
        not; check() here refuses it."""
        if type(device_id) is str:
            self._denied.add(device_id)  # before the lock and the write, and kept whatever they do
        try:
            with self._locked():
                records = self._load()
                if records is None:
                    return Refusal("registry_unreadable")
                found = next((r for r in records if type(device_id) is str and r["id"] == device_id), None)
                if found is None:
                    return Refusal("unknown_device")
                found["revoked"] = True
                try:
                    self._write(records, REPLACE_WAIT)
                except OSError:
                    return Refusal("write_failed")
        except LockUnusable:
            return Refusal("registry_unreadable")
        self.gone(device_id)
        return _device(found)

    def on_revoke(self, callback):
        """VIEWDEV1C: callback(device_id) runs on each revoke through this object and on each gone()."""
        self._on_revoke.append(callback)

    def gone(self, device_id):
        """Tell every on_revoke callback device_id is no longer paired. A raising callback never stops the rest."""
        for callback in tuple(self._on_revoke):
            with contextlib.suppress(Exception):
                callback(device_id)

    def list(self):
        records = self._load()
        return Refusal("registry_unreadable") if records is None else tuple(_device(r) for r in records)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m jarvis.face.devices")
    parser.add_argument("--root", required=True, help="folder that holds talk/state/devices.json")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")  # no pairing-code command: a code issued here could never pair with the server
    sub.add_parser("revoke").add_argument("id")
    args = parser.parse_args(argv)
    registry = Registry(args.root)
    try:
        result = registry.list() if args.command == "list" else registry.revoke(args.id)
    except RegistryBusy:
        result = Refusal("registry_busy")
    except OSError:
        result = Refusal("write_failed")
    if isinstance(result, Refusal):
        print(f"refused: {result.reason}", file=sys.stderr)
        return 1
    for device in (result,) if isinstance(result, Device) else result:
        print(f"{device.id}  {device.name}  created={device.created}  last_seen={device.last_seen}"
              f"  {'revoked' if device.revoked else 'active'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
