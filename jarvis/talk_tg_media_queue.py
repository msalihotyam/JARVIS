"""TGMEDIAQ1: the durable queue for inbound phone media (voice, photo, document), keyed by update_id.

TgInbox puts a media update here and lets its offset pass (queued = processed), so the poll loop never
waits on a download. A later worker moves each entry queued -> fetching -> transcribing (voice only) ->
done(item) | failed(reason) and feeds done items to the inbox merge as a third raw source.

The file is append-only JSONL under talk/state, one line per transition, replayed when the service
restarts. A torn last line (a crash mid-write) is ignored and counted; any other unreadable line is skipped
and counted. No public method raises: a refusal is Refused(reason) with one ASCII reason word.
"""
from __future__ import annotations

import json
import os
import re
import stat
import threading
from dataclasses import dataclass
from pathlib import Path

from jarvis import telegram_wire as wire

QUEUE_NAME = "telegram_media.jsonl"
MAX_OPEN = 200  # entries not yet done or failed
MAX_UID = 2**63 - 1
MAX_TEXT = 4000  # the inbox text cap
MAX_STR = 4096
MAX_LINE = 256 * 1024  # escaped worst case: three 4096-char astral fields at 12 bytes a char
MAX_FILE = 64 * 1024 * 1024  # shortcut: no compaction, past this the queue is "unreadable"; compact when it grows
STATES = ("queued", "fetching", "transcribing", "done", "failed")
OPEN = ("queued", "fetching", "transcribing")
COUNT_KEYS = ("written", "corrupt", "torn", "refused")
_NEXT = {"queued": ("fetching", "failed"), "fetching": ("transcribing", "done", "failed"),
         "transcribing": ("done", "failed")}
_INT, _STR, _OPT = "int", "str", "opt"
_BASE = (("chat_id", "sint"), ("message_id", _INT), ("date", _INT))
_KINDS = {
    "voice": (wire.VoiceNote, _BASE + (("file_id", _STR), ("duration", _INT), ("mime_type", _OPT))),
    "photo": (wire.Photo, _BASE + (("file_id", _STR), ("file_size", "optint"), ("mime_type", None),
                                   ("caption", _OPT))),
    "document": (wire.Document, _BASE + (("file_id", _STR), ("file_size", "optint"), ("mime_type", _OPT),
                                         ("caption", _OPT))),
}
_REASON = re.compile(r"[a-z0-9_]{1,40}", re.ASCII)


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Entry:
    update_id: int
    kind: str  # voice | photo | document
    state: str
    descriptor: object  # the telegram_wire record put
    text: str | None = None  # done only
    reason: str | None = None  # failed only

    @property
    def item(self):
        """The inbox raw item of a done entry (a new dict each call), else None."""
        if self.state != "done":
            return None
        return {"id": "tg.%d" % self.update_id, "kind": "text", "text": self.text}


def _text_ok(v, cap):
    if type(v) is not str or len(v) > cap or "\x00" in v:
        return False
    try:
        v.encode("utf-8")  # no lone surrogate
    except UnicodeEncodeError:
        return False
    return True


def _int_ok(v, low=-(2**63)):
    return type(v) is int and low <= v < 2**63


def _uid_ok(v):
    return _int_ok(v, 0)


def _field_ok(v, rule):
    if rule is None:
        return v is None
    if rule == "sint":
        return _int_ok(v)
    if rule == _INT:
        return _int_ok(v, 0)
    if rule == "optint":
        return v is None or _int_ok(v, 0)
    if rule == _OPT and v is None:
        return True
    return _text_ok(v, MAX_STR) and (rule == _OPT or v != "")


def _fields(kind, record):
    """The record's fields as a JSON dict when they all fit the kind's shape, else None."""
    rules = _KINDS[kind][1]
    got = {name: getattr(record, name, None) for name, _ in rules}
    if any(not _field_ok(got[name], rule) for name, rule in rules):
        return None
    if got["chat_id"] == 0:
        return None
    return got


def _no_dupes(pairs):
    d = dict(pairs)
    if len(d) != len(pairs):
        raise ValueError("duplicate key")
    return d


def _no_constant(_):
    raise ValueError("non-JSON constant")


class MediaQueue:
    """The queue file at path (talk/state/QUEUE_NAME in the service); thread-safe, never raises."""

    def __init__(self, path):
        self._lock = threading.Lock()
        self._entries = {}  # update_id -> Entry, in put order
        self._open = 0
        self._fresh_line = False  # the file ends mid-line: the next append starts a new one
        self._counts = dict.fromkeys(COUNT_KEYS, 0)
        self._broken = None
        try:
            self._path = Path(path)
            self._load()
        except Exception:  # noqa: BLE001 - no exception text: it could carry anything
            self._entries, self._open, self._broken = {}, 0, "unreadable"

    @property
    def counts(self):
        """Fixed keys only (COUNT_KEYS), never message text."""
        with self._lock:
            return dict(self._counts)

    def put(self, update_id, descriptor):
        """Queue a VoiceNote, Photo or Document under update_id; the same update_id again is a no-op."""
        return self._call(self._put, update_id, descriptor)

    def move(self, update_id, state, *, text=None, reason=None):
        """One forward step: done needs text, failed needs an [a-z0-9_] reason, nothing else takes either."""
        return self._call(self._move, update_id, state, text, reason)

    def pending(self, limit):
        """Up to limit queued entries, oldest put first."""
        return self._call(self._pending, limit)

    def get(self, update_id):
        """The entry for update_id, or Refused("unknown")."""
        return self._call(self._get, update_id)

    def _call(self, fn, *args):
        try:
            with self._lock:
                if self._broken:
                    got = Refused(self._broken)
                else:
                    got = fn(*args)
                if type(got) is Refused:
                    self._counts["refused"] += 1
                return got
        except Exception:  # noqa: BLE001 - the caller keeps going; no exception text
            return Refused("internal")

    def _put(self, uid, descriptor):
        if not _uid_ok(uid):
            return Refused("update_id")
        kind = next((k for k, (cls, _) in _KINDS.items() if type(descriptor) is cls), None)
        fields = _fields(kind, descriptor) if kind else None
        if fields is None:
            return Refused("descriptor")
        if uid in self._entries:
            return self._entries[uid]
        if self._open >= MAX_OPEN:
            return Refused("queue_full")
        return self._write({"u": uid, "s": "queued", "k": kind, "d": fields})

    def _move(self, uid, state, text, reason):
        if not _uid_ok(uid):
            return Refused("update_id")
        if type(state) is not str or state not in STATES:
            return Refused("state")
        entry = self._entries.get(uid)
        if entry is None:
            return Refused("unknown")
        if state not in _NEXT.get(entry.state, ()) or (state == "transcribing" and entry.kind != "voice"):
            return Refused("transition")
        if (text is not None) != (state == "done") or (text is not None and not _text_ok(text, MAX_TEXT)):
            return Refused("text")
        if (reason is not None) != (state == "failed") or (
                reason is not None and (type(reason) is not str or not _REASON.fullmatch(reason))):
            return Refused("reason")
        line = {"u": uid, "s": state}
        if text is not None:
            line["t"] = text
        if reason is not None:
            line["r"] = reason
        return self._write(line)

    def _pending(self, limit):
        if type(limit) is not int or limit < 0:
            return Refused("limit")
        return [e for e in self._entries.values() if e.state == "queued"][:limit]

    def _get(self, uid):
        return self._entries.get(uid, Refused("unknown")) if _uid_ok(uid) else Refused("update_id")

    def _write(self, line):
        data = json.dumps(line, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        if len(data) > MAX_LINE:
            return Refused("too_long")  # a reload would skip it: never write what cannot be read back
        data += b"\n"
        if self._fresh_line:
            data = b"\n" + data
        try:
            self._regular_or_missing()
            with open(self._path, "ab") as f:
                if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                    raise OSError("queue file is not a regular file")
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
        except OSError:
            self._fresh_line = True  # a part may have landed: never glue the next line onto it
            return Refused("write_failed")
        self._fresh_line = False
        self._counts["written"] += 1
        return self._apply(line)

    def _regular_or_missing(self):
        try:
            mode = os.lstat(self._path).st_mode
        except FileNotFoundError:
            return
        if not stat.S_ISREG(mode):
            raise OSError("queue file is not a regular file")

    def _load(self):
        try:
            self._regular_or_missing()
            with open(self._path, "rb") as f:
                if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                    raise OSError("queue file is not a regular file")
                raw = f.read(MAX_FILE + 1)
        except FileNotFoundError:
            return  # first run: empty queue
        if len(raw) > MAX_FILE:
            raise ValueError("queue file too large")
        lines = raw.split(b"\n")
        tail = lines.pop()
        if tail:  # no newline at the end: a crash cut the last write; the next append starts a new line
            self._fresh_line = True
        for raw_line in lines:
            if not raw_line:
                continue  # the newline a fresh line starts with, after a crash or a failed write
            line = self._decode(raw_line)
            if line is None or self._apply(line) is None:
                self._counts["corrupt"] += 1
        if tail:
            line = self._decode(tail)  # whole but for its newline: kept, as it is once the next append ends it
            if line is None or self._apply(line) is None:
                self._counts["torn"] += 1

    def _decode(self, raw_line):
        """A line's JSON object with exactly the keys its state needs, else None."""
        if not raw_line or len(raw_line) > MAX_LINE:
            return None
        try:
            line = json.loads(raw_line.decode("utf-8"), object_pairs_hook=_no_dupes,
                              parse_constant=_no_constant)
        except (ValueError, RecursionError):
            return None
        if type(line) is not dict or not _uid_ok(line.get("u")) or line.get("s") not in STATES:
            return None
        state = line["s"]
        need = {"u", "s"} | {"queued": {"k", "d"}, "done": {"t"}, "failed": {"r"}}.get(state, set())
        if set(line) != need:
            return None
        if state == "queued":
            if type(line["k"]) is not str or line["k"] not in _KINDS or type(line["d"]) is not dict:
                return None
            if set(line["d"]) != {name for name, _ in _KINDS[line["k"]][1]}:
                return None
        if state == "done" and not _text_ok(line["t"], MAX_TEXT):
            return None
        if state == "failed" and not (type(line["r"]) is str and _REASON.fullmatch(line["r"])):
            return None
        return line

    def _apply(self, line):
        """Fold one checked line into memory: the new Entry, or None when it does not follow."""
        uid, state = line["u"], line["s"]
        old = self._entries.get(uid)
        if state == "queued":
            if old is not None:
                return None
            cls, _ = _KINDS[line["k"]]
            record = cls(**line["d"])
            if _fields(line["k"], record) is None:
                return None
            entry = Entry(uid, line["k"], "queued", record)
            self._open += 1
        else:
            if old is None or state not in _NEXT.get(old.state, ()):
                return None
            if state == "transcribing" and old.kind != "voice":
                return None
            entry = Entry(uid, old.kind, state, old.descriptor, line.get("t"), line.get("r"))
            if state not in OPEN:
                self._open -= 1
        self._entries[uid] = entry
        return entry
