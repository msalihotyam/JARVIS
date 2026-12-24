"""Which window device holds which stored attachment, the conversation entry it went with, and its phone state.

Files live content-addressed under store_root (jarvis.talk_attach); this index is one append-only JSONL file,
one line per event (add, remove, bind, phone), replayed on load. The service is its single writer (one
instance per machine); a line another process appended is noticed by size and refused, never merged.
"""

import json
import math
import os
import re
import secrets
import stat
import threading
from dataclasses import dataclass, replace

from jarvis.talk_attach import DEFAULT_MAX_BYTES, AttachmentRefused, intake_attachment

MAX_PENDING = 4
MAX_DEVICE = 64
MAX_NAME = 255
MAX_ENTRY = 128
MAX_LINE = 4096
MAX_FILE = 16 * 1024 * 1024
ORIGINS = ("local", "remote", "telegram")
KINDS = ("txt", "md", "csv", "json", "xlsx", "docx", "pptx", "png", "jpg", "pdf", "webp")
PHONE_STATES = ("", "sending", "sent", "failed")
_NEXT = {"": ("sending",), "sending": ("sent", "failed"), "failed": ("sending",), "sent": ()}
COUNT_KEYS = ("written", "corrupt", "torn", "refused")
_ID = re.compile(r"att_[0-9a-f]{16}")
_SHA = re.compile(r"[0-9a-f]{64}")
_KEYS = {
    "add": {"e", "id", "sha", "n", "k", "name", "o", "d", "t"},
    "remove": {"e", "id", "d"},
    "bind": {"e", "d", "entry", "ids"},
    "phone": {"e", "id", "s"},
}


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class AttachRecord:
    attachment_id: str
    sha256: str
    bytes: int
    kind: str
    name: str
    rel_path: str
    origin: str
    device_id: str
    entry_id: str
    phone: str
    created: float


def _text_ok(value, cap):
    """Non-empty text up to cap characters, with no control character and no lone surrogate."""
    if type(value) is not str or not 0 < len(value) <= cap:
        return False
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _id_ok(value):
    return type(value) is str and _ID.fullmatch(value) is not None


def _time_ok(value):
    if type(value) is int:
        return 0 <= value <= 2**53  # a huge int would overflow math.isfinite
    return type(value) is float and math.isfinite(value) and value >= 0


def _no_dupes(pairs):
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate key")
    return dict(pairs)


def _no_constant(name):
    raise ValueError(name)


class AttachIndex:
    """Never raises from a public method: a refusal is a Refused, an unexpected failure Refused("internal")."""

    def __init__(self, store_root, index_path, clock, token=secrets.token_hex):
        self._root, self._path, self._clock, self._token = store_root, index_path, clock, token
        self._lock = threading.Lock()
        self._records = {}  # attachment_id -> AttachRecord, in add order; removed ones leave
        self._used = set()  # every id ever added, removed ones too: an id is never reused
        self._pend = {}  # device_id -> pending ids, oldest first
        self._counts = dict.fromkeys(COUNT_KEYS, 0)
        self._end, self._cut, self._broken = 0, None, None
        try:
            self._load()
        except Exception:
            self._records, self._used, self._pend, self._broken = {}, set(), {}, "load_failed"

    # -- reads ---------------------------------------------------------------------------------------------

    def pending(self, device_id):
        """That device's records not yet bound to an entry, oldest first (at most MAX_PENDING)."""
        with self._lock:
            if not _text_ok(device_id, MAX_DEVICE):
                return ()
            return self._pending(device_id)

    def get(self, attachment_id):
        with self._lock:
            return self._records.get(attachment_id) if _id_ok(attachment_id) else None

    def for_entry(self, entry_id):
        with self._lock:
            if not _text_ok(entry_id, MAX_ENTRY):
                return ()
            return tuple(r for r in self._records.values() if r.entry_id == entry_id)

    def counts(self):
        with self._lock:
            return dict(self._counts)

    def _pending(self, device_id):
        return tuple(self._records[i] for i in self._pend.get(device_id, ()))

    # -- writes --------------------------------------------------------------------------------------------

    def add(self, data, display_name, origin, device_id):
        """Store the bytes (content-addressed) and index them as device_id's pending attachment."""
        return self._call(self._add, data, display_name, origin, device_id)

    def remove(self, device_id, attachment_id):
        """Drop one of device_id's pending attachments from the index; the stored file stays (others may share it)."""
        return self._call(self._remove, device_id, attachment_id)

    def bind(self, device_id, entry_id):
        """Give all of device_id's pending attachments to entry_id; () and no line when none is pending."""
        return self._call(self._bind, device_id, entry_id)

    def mark_phone(self, attachment_id, state):
        """Move a bound attachment's phone send state: "" -> sending -> sent | failed, failed -> sending."""
        return self._call(self._mark_phone, attachment_id, state)

    def _call(self, fn, *args):
        with self._lock:
            if self._broken is not None:
                got = Refused(self._broken)
            else:
                try:
                    got = fn(*args)
                except Exception:
                    got = Refused("internal")
                if got is None:
                    got = Refused("internal")  # a written line memory would not take: cannot happen, never silent
            if type(got) is Refused:
                self._counts["refused"] += 1
            return got

    def _add(self, data, display_name, origin, device_id):
        if type(data) is not bytes or type(display_name) is not str or not 0 < len(display_name) <= 4 * MAX_NAME:
            return Refused("bad_args")
        if type(origin) is not str or origin not in ORIGINS:
            return Refused("bad_origin")
        if not _text_ok(device_id, MAX_DEVICE):
            return Refused("bad_device")
        if len(self._pend.get(device_id, ())) >= MAX_PENDING:
            return Refused("too_many")
        try:  # a file stored before a later refusal stays: content-addressed, so it is reused, never wrong
            stored = intake_attachment(self._root, display_name, data)
        except AttachmentRefused as exc:
            return Refused(exc.code)
        if not _text_ok(stored.display_name, MAX_NAME):
            return Refused("bad_name")
        created = self._clock()
        if not _time_ok(created):
            return Refused("bad_clock")
        for _ in range(8):
            got = self._token(8)
            aid = "att_" + got if type(got) is str else ""
            if _id_ok(aid) and aid not in self._used:
                break
        else:
            return Refused("id_failed")
        return self._write({"e": "add", "id": aid, "sha": stored.sha256, "n": stored.bytes, "k": stored.kind,
                            "name": stored.display_name, "o": origin, "d": device_id, "t": created})

    def _remove(self, device_id, attachment_id):
        if not _text_ok(device_id, MAX_DEVICE) or not _id_ok(attachment_id):
            return Refused("bad_args")
        record = self._records.get(attachment_id)
        if record is None:
            return Refused("not_found")
        if record.device_id != device_id:
            return Refused("not_yours")
        if record.entry_id:
            return Refused("not_pending")
        return self._write({"e": "remove", "id": attachment_id, "d": device_id})

    def _bind(self, device_id, entry_id):
        if not _text_ok(device_id, MAX_DEVICE) or not _text_ok(entry_id, MAX_ENTRY):
            return Refused("bad_args")
        ids = list(self._pend.get(device_id, ()))
        if not ids:
            return ()
        return self._write({"e": "bind", "d": device_id, "entry": entry_id, "ids": ids})

    def _mark_phone(self, attachment_id, state):
        if not _id_ok(attachment_id) or type(state) is not str or state not in PHONE_STATES:
            return Refused("bad_args")
        record = self._records.get(attachment_id)
        if record is None:
            return Refused("not_found")
        if not record.entry_id:
            return Refused("not_bound")  # an attachment never goes to the phone without its message
        if state not in _NEXT[record.phone]:
            return Refused("bad_transition")
        return self._write({"e": "phone", "id": attachment_id, "s": state})

    # -- the file ------------------------------------------------------------------------------------------

    def _write(self, line):
        """Append one line durably, then fold it into memory; Refused leaves file and memory as they were."""
        data = json.dumps(line, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("ascii") + b"\n"
        if len(data) > MAX_LINE:
            return Refused("too_long")  # a reload would skip it: never write what cannot be read back
        if (self._end if self._cut is None else self._cut) + len(data) > MAX_FILE:
            return Refused("file_full")
        try:
            f = open(_open(self._path, os.O_WRONLY | os.O_APPEND | os.O_CREAT), "ab", buffering=0)
        except OSError:
            return Refused("write_failed")
        try:
            refused = self._append(f, data)
        finally:
            try:
                f.close()
            except OSError:  # the line is fsynced or cut off already; the handle is not trusted: refuse until reload
                self._broken = "write_failed"
        if refused is not None:
            return refused
        self._counts["written"] += 1
        return self._apply(line)

    def _append(self, f, data):
        if os.fstat(f.fileno()).st_size != self._end:
            self._broken = "file_changed"  # another writer touched the file: this view is stale until reload
            return Refused("file_changed")
        try:
            if self._cut is not None:  # a torn last line from a crash: cut it so this line starts clean
                os.ftruncate(f.fileno(), self._cut)
                os.fsync(f.fileno())
                self._end, self._cut = self._cut, None
            if f.write(data) != len(data):
                raise OSError("short write")
            os.fsync(f.fileno())
        except OSError:
            try:  # a part may have landed: cut it off, so the file holds only what memory holds
                target = self._end if self._cut is None else self._cut
                os.ftruncate(f.fileno(), target)
                self._end, self._cut = target, None  # size is now target, so the next fstat check holds
                os.fsync(f.fileno())
            except OSError:
                self._broken = "write_failed"
            return Refused("write_failed")
        self._end += len(data)
        return None

    def _load(self):
        try:
            f = open(_open(self._path, os.O_RDONLY), "rb")
        except FileNotFoundError:
            return  # first run: an empty index
        with f:
            if os.fstat(f.fileno()).st_size > MAX_FILE:
                raise ValueError("index too large")
            raw = f.read(MAX_FILE + 1)
        if len(raw) > MAX_FILE:
            raise ValueError("index too large")
        *lines, tail = raw.split(b"\n")
        for chunk in lines:
            line = self._decode(chunk)
            if line is None or self._apply(line) is None:
                self._counts["corrupt"] += 1
        if tail:  # no newline at the end: a crash cut the last write; it is ignored and cut by the next write
            self._counts["torn"] += 1
            self._cut = len(raw) - len(tail)
        self._end = len(raw)

    def _decode(self, chunk):
        """A line's JSON object with exactly its event's keys, each well formed, else None."""
        if not chunk or len(chunk) > MAX_LINE:
            return None
        try:
            line = json.loads(chunk.decode("utf-8"), object_pairs_hook=_no_dupes, parse_constant=_no_constant)
        except (ValueError, RecursionError):
            return None
        if type(line) is not dict or type(line.get("e")) is not str or set(line) != _KEYS.get(line["e"]):
            return None
        event = line["e"]
        if event == "add":
            ok = (_id_ok(line["id"]) and type(line["sha"]) is str and _SHA.fullmatch(line["sha"])
                  and type(line["n"]) is int and 0 < line["n"] <= DEFAULT_MAX_BYTES
                  and type(line["k"]) is str and line["k"] in KINDS and _text_ok(line["name"], MAX_NAME)
                  and type(line["o"]) is str and line["o"] in ORIGINS and _text_ok(line["d"], MAX_DEVICE)
                  and _time_ok(line["t"]))
        elif event == "remove":
            ok = _id_ok(line["id"]) and _text_ok(line["d"], MAX_DEVICE)
        elif event == "bind":
            ids = line["ids"]
            ok = (_text_ok(line["d"], MAX_DEVICE) and _text_ok(line["entry"], MAX_ENTRY) and type(ids) is list
                  and 0 < len(ids) <= MAX_PENDING and all(_id_ok(i) for i in ids))
        else:
            ok = _id_ok(line["id"]) and type(line["s"]) is str and line["s"] in PHONE_STATES[1:]
        return line if ok else None

    def _apply(self, line):
        """Fold one checked line into memory: the result it stands for, or None when it does not follow."""
        event = line["e"]
        if event == "add":
            aid, device = line["id"], line["d"]
            if aid in self._used or len(self._pend.get(device, ())) >= MAX_PENDING:
                return None
            record = AttachRecord(aid, line["sha"], line["n"], line["k"], line["name"], line["sha"] + "." + line["k"],
                                  line["o"], device, "", "", line["t"])
            self._used.add(aid)
            self._records[aid] = record
            self._pend.setdefault(device, []).append(aid)
            return record
        if event == "bind":
            ids = self._pend.get(line["d"], [])
            if not ids or line["ids"] != ids:
                return None
            out = tuple(replace(self._records[i], entry_id=line["entry"]) for i in ids)
            self._records.update((r.attachment_id, r) for r in out)
            del self._pend[line["d"]]
            return out
        record = self._records.get(line["id"])
        if event == "remove":
            if record is None or record.device_id != line["d"] or record.entry_id:
                return None
            del self._records[record.attachment_id]
            self._pend[record.device_id].remove(record.attachment_id)
            return record
        if record is None or not record.entry_id or line["s"] not in _NEXT[record.phone]:
            return None
        record = replace(record, phone=line["s"])
        self._records[record.attachment_id] = record
        return record


_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _open(path, flags):
    """A descriptor for the index file; OSError unless what is at the path is a plain regular file (no link)."""
    try:
        seen = os.lstat(path)
    except FileNotFoundError:
        seen = None
    if seen is not None and (not stat.S_ISREG(seen.st_mode) or getattr(seen, "st_file_attributes", 0) & _REPARSE):
        raise OSError("index path is not a plain file")
    for name in ("O_BINARY", "O_NOINHERIT", "O_NOFOLLOW"):
        flags |= getattr(os, name, 0)
    return os.open(path, flags, 0o600)
