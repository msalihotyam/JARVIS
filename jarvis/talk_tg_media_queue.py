"""TGMEDIAQ1: the durable queue for inbound phone media (voice, photo, document), keyed by update_id.

TgInbox puts a media update here and lets its offset pass (queued = processed), so the poll loop never
waits on a download. A later worker moves each entry queued -> fetching -> transcribing (voice only) ->
done(item) | failed(reason) and feeds done items to the inbox merge as a third raw source.

The file is append-only JSONL under talk/state, one line per transition, replayed when the service
restarts. A torn last line (a crash mid-write) is ignored and counted; any other unreadable line (a blank one
too) is skipped and counted. After a restart the worker resumes unfinished(), and the core pages finished()
by update_id to offer each done item again (it dedupes by item id). When an append no longer fits MAX_FILE,
the file is first rewritten with the same lines in the same order, non-ASCII text as UTF-8 bytes instead of
escapes; the rewrite replaces the file in one step, so a crash leaves the old one whole. When the append still does
not fit, one more rewrite leaves out the lines of the oldest done entries (_old_done): never an open or failed
entry, one the core has not taken, one of the KEEP_DONE last finished or one younger than KEEP_S. Single writer (K33): one open MediaQueue
per path holds an OS lock on <path>.lock until close(); a second one is refused queue_busy. No public method
raises: a refusal is Refused(reason) with one ASCII reason word.
"""
from __future__ import annotations

import heapq
import json
import logging
import os
import re
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from jarvis import app_home, telegram_wire as wire

if os.name == "nt":
    import msvcrt
else:
    import fcntl

QUEUE_NAME = "telegram_media.jsonl"
MAX_OPEN = 200  # entries not yet done or failed
MAX_UID = 2**63 - 1
MAX_TEXT = 4000  # the inbox text cap
MAX_STR = 4096
MAX_LINE = 256 * 1024  # escaped worst case: three 4096-char astral fields at 12 bytes a char
MAX_FILE = 64 * 1024 * 1024  # an append that does not fit even after a compaction is refused "file_full"
KEEP_DONE = 1000  # the last finished done entries never go: the dedupe by update_id needs them
KEEP_S = 30 * 24 * 3600  # nor does one younger than this
DROP_RESERVE = 1024 * 1024  # freed past what the append lacks, so the next ones need no rewrite
STATES = ("queued", "fetching", "transcribing", "done", "failed")
OPEN = ("queued", "fetching", "transcribing")
COUNT_KEYS = ("written", "corrupt", "torn", "refused")
_NEXT = {"queued": ("fetching", "failed"), "fetching": ("transcribing", "done", "failed"),
         "transcribing": ("done", "failed")}
_INT, _STR, _OPT = "int", "str", "opt"
_BASE = (("chat_id", "sint"), ("message_id", _INT), ("date", "date"))
_KINDS = {
    "voice": (wire.VoiceNote, _BASE + (("file_id", _STR), ("duration", _INT), ("mime_type", _OPT))),
    "photo": (wire.Photo, _BASE + (("file_id", _STR), ("file_size", "optint"), ("mime_type", None),
                                   ("caption", _OPT), ("media_group_id", "group"))),
    "document": (wire.Document, _BASE + (("file_id", _STR), ("file_size", "optint"), ("mime_type", _OPT),
                                         ("caption", _OPT), ("file_name", _OPT),
                                         ("media_group_id", "group"))),
}
_LATER = frozenset(("file_name", "media_group_id"))  # keys added after the first lines: written only when set, absent reads as None
_REASON = re.compile(r"[a-z0-9_]{1,40}", re.ASCII)
# One entry's longest finish (fetching, transcribing, done with every text char escaped to 12 bytes): a put
# keeps this much room per open entry, so an accepted entry can always finish.
_RESERVE = 12 * MAX_TEXT + 256
_JUNCTION = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)
_log = logging.getLogger(__name__)
_LOCK = threading.Lock()  # shared by every instance: two objects on one file never interleave a write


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
    if rule == "date":
        return _int_ok(v, 1)  # the wire parser's floor
    if rule == _INT:
        return _int_ok(v, 0)
    if rule == "optint":
        return v is None or _int_ok(v, 0)
    if rule == "group":  # an album id: None, or the wire's short text of digits
        return v is None or wire._group_id(v) is not None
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
    return {name: v for name, v in got.items() if v is not None or name not in _LATER}


def _follows(kind, old, new):
    """new is one forward step from old: transcribing is voice-only and a voice is done only after it."""
    if new not in _NEXT.get(old, ()):
        return False
    return not (old == "fetching" and new == "done") if kind == "voice" else new != "transcribing"


def _no_dupes(pairs):
    d = dict(pairs)
    if len(d) != len(pairs):
        raise ValueError("duplicate key")
    return d


def _no_constant(_):
    raise ValueError("non-JSON constant")


def _lock_writer(path):
    """The sidecar <path>.lock opened and locked (K33: one writer per path, across processes and objects).

    The locked fd, or None at once, never a wait, when another handle holds it; OSError when the lock file
    cannot be opened. The OS drops the lock when its holder's handle or process goes, so a lock file left
    behind by a crash never blocks; the file itself is never deleted. The name comes from the resolved path,
    so every name of one queue file (an 8.3 short name, another case) meets the same lock.
    """
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
    fd = os.open(os.path.realpath(path) + ".lock", flags, 0o600)
    try:
        if os.name == "nt":
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # byte 0; the position never moves
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


def _checked(path):
    """lstat of the absolute queue path (None when no file is there yet); OSError when a parent is a symlink
    or junction, a parent is missing, or something other than a regular file sits at the path."""
    for parent in Path(path).parents:
        got = os.lstat(parent)
        if stat.S_ISLNK(got.st_mode) or getattr(got, "st_reparse_tag", 0) == _JUNCTION:
            raise OSError("queue path goes through a link")
    try:
        seen = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(seen.st_mode):
        raise OSError("queue file is not a regular file")
    return seen


def _unlock_writer(fd):
    try:
        if os.name == "nt":
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    except OSError:
        pass  # closing the handle releases it too
    try:
        os.close(fd)
    except OSError:
        pass  # the write before it stands; only the lock handle failed


def _sync_dir(path):
    """Make a new directory entry durable where the platform can (Windows opens no directory)."""
    try:
        d = os.open(os.path.dirname(path), os.O_RDONLY)
        try:
            os.fsync(d)
        finally:
            os.close(d)
    except OSError:
        pass


class MediaQueue:
    """The queue file at path (talk/state/QUEUE_NAME in the service); thread-safe, never raises.

    One MediaQueue per path (K33): it holds the OS lock on <path>.lock from open until close(), so a second
    MediaQueue on the path, in this process or another, refuses every call as queue_busy until the first is
    closed. The path is made absolute once and checked before the lock file opens; a path whose folder is
    missing, or whose lock file cannot be opened, is refused unreadable at open. A write that still finds the file at another size than this object last left it (a foreign raw
    append) is refused as file_changed and the object refuses until it is closed and reopened. Usable as a
    context manager; after close() every call is Refused("closed"). clock gives the unix time in seconds.
    taken(update_id) is True once a saved cursor says the core took the item (MediaSource.taken); without it no
    record is ever dropped. It runs under this queue's lock, so it must take no lock and call no queue method.
    """

    def __init__(self, path, clock=time.time, taken=None):
        self._clock = clock
        self._taken = taken
        self._lock = _LOCK
        self._held = None  # the writer-lock fd, held until close()
        self._entries = {}  # update_id -> Entry, in put order
        self._open = 0
        self._end = 0  # the file size this object last read or wrote
        self._fresh_line = False  # the file ends mid-line: the next append starts a new one
        self._cut = None  # where an unusable torn tail starts: the next write cuts it off
        self._packed = 0  # the size the last compaction pass reached: only what is past it can still be freed
        self._counts = dict.fromkeys(COUNT_KEYS, 0)
        self._broken = None
        with self._lock:
            try:
                text = os.path.join(os.getcwd(), path)
                self._path = Path(os.path.abspath(text))  # bound once: a later cwd change moves nothing
                if os.name == "nt" and not app_home.plain_local(text):  # the text: abspath drops a ".."
                    self._broken = "path"  # maybe a share: never contacted, no lock file opened
                    return
                _checked(self._path)  # before the lock file: a refused path leaves nothing behind
                self._held = _lock_writer(self._path)  # any OSError (folder missing...) refuses the open
                if self._held is None:
                    self._broken = "queue_busy"  # another MediaQueue holds this path
                    return
                self._load()
            except Exception:  # noqa: BLE001 - no exception text: it could carry anything
                self._release()
                self._entries, self._open, self._broken = {}, 0, "unreadable"

    def close(self):
        """Release the writer lock; idempotent, never raises. Every later call is Refused("closed")."""
        try:
            with self._lock:
                self._release()
                self._broken = "closed"
        except Exception:  # noqa: BLE001 - close never raises
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _release(self):
        held, self._held = self._held, None
        if held is not None:
            _unlock_writer(held)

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
        return self._call(self._listed, limit, ("queued",))

    def unfinished(self, limit):
        """Up to limit entries started but not finished (fetching, transcribing), oldest put first: resume these."""
        return self._call(self._listed, limit, ("fetching", "transcribing"))

    def finished(self, after, limit):
        """Up to limit done or failed entries with update_id above after (-1 from the start), lowest first.

        The paging cursor is the last update_id a page returned; restart recovery pages to the end.
        """
        return self._call(self._finished, after, limit)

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
        return self._write({"u": uid, "s": "queued", "k": kind, "d": fields}, (self._open + 1) * _RESERVE)

    def _move(self, uid, state, text, reason):
        if not _uid_ok(uid):
            return Refused("update_id")
        if type(state) is not str or state not in STATES:
            return Refused("state")
        entry = self._entries.get(uid)
        if entry is None:
            return Refused("unknown")
        if not _follows(entry.kind, entry.state, state):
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

    def _listed(self, limit, states):
        if type(limit) is not int or limit < 0:
            return Refused("limit")
        return [e for e in self._entries.values() if e.state in states][:limit]

    def _finished(self, after, limit):
        if type(after) is not int or not (after == -1 or _uid_ok(after)):
            return Refused("after")
        if type(limit) is not int or not 0 <= limit <= MAX_OPEN:  # one page is bounded; the cursor reaches the rest
            return Refused("limit")
        uids = heapq.nsmallest(limit, (u for u, e in self._entries.items() if u > after and e.state not in OPEN))
        return [self._entries[u] for u in uids]

    def _get(self, uid):
        return self._entries.get(uid, Refused("unknown")) if _uid_ok(uid) else Refused("update_id")

    def _write(self, line, room=0):
        """Append one line; room is the space past it that must stay free (a put keeps its finishes' room)."""
        data = json.dumps(line, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        if len(data) > MAX_LINE:
            return Refused("too_long")  # a reload would skip it: never write what cannot be read back
        refused = self._append_once(data + b"\n", room)
        if refused == Refused("file_full") and self._broken is None:
            over = self._end + self._fresh_line + len(data) + 1 + room - MAX_FILE  # what the line lacks
            try:
                if self._compact(over):
                    refused = self._append_once(data + b"\n", room)
                if refused == Refused("file_full") and self._broken is None:
                    over = self._end + self._fresh_line + len(data) + 1 + room - MAX_FILE
                    gone = self._old_done(over)
                    if gone and self._compact(over, gone):
                        refused = self._append_once(data + b"\n", room)
            except OSError:
                return Refused("write_failed")  # the old file stands; the caller may try again
        if refused is not None:
            return refused
        self._counts["written"] += 1
        return self._apply(line)  # durable, so memory holds it even when close failed

    def _append_once(self, data, room):
        try:
            f, st = self._opened(True)
        except OSError:
            return Refused("write_failed")  # nothing landed
        try:
            return self._append(f, st, data, room)
        finally:
            try:
                f.close()
            except OSError:  # the line is fsynced or rolled back already; the handle is not trusted: refuse until reload
                self._broken = "write_failed"

    def _was_taken(self, uid):
        try:
            return self._taken is not None and self._taken(uid) is True
        except Exception:  # noqa: BLE001 - an unsure check keeps the record
            return False

    def _old_done(self, over):
        """The update_ids of the oldest done entries the core has taken, whose lines free over plus DROP_RESERVE
        bytes with what the rewrite saves on the other lines, or as many as may go when those still free over, else
        none. OSError when the file is not the one memory holds.

        A line carries no write time: a done entry is as young as its message or the newest message queued
        before its done line, whichever is later (a message dated past the clock says nothing on others).
        """
        now = self._clock()
        cutoff = now - KEEP_S
        if not any(e.state == "done" and e.descriptor.date <= cutoff and self._was_taken(e.update_id)
                   for e in self._entries.values()):
            return frozenset()  # without reading the file: a full queue answers every put this way
        size, steps, done, newest, read, spare, inside = {}, {}, {}, 0, 0, 0, False
        src, _ = self._opened(False)
        with src:
            while piece := src.readline(MAX_LINE + 1):
                read += len(piece)
                if read > self._end:
                    raise OSError("queue file grew while read")
                line = None if inside else self._decode(piece.removesuffix(b"\n"))
                inside = not piece.endswith(b"\n")
                if line is None:
                    continue
                uid, state = line["u"], line["s"]
                dense = len(self._dense(piece))  # what the rewrite would write for it
                spare += len(piece) - dense
                if state == "queued" and type(line["d"]["date"]) is int and newest < line["d"]["date"] <= now:
                    newest = line["d"]["date"]
                entry = self._entries.get(uid)
                if entry is None or entry.state != "done":
                    continue
                size[uid] = size.get(uid, 0) + dense
                if state == "queued":
                    steps.setdefault(uid, state)
                elif _follows(entry.kind, steps.get(uid), state):  # a line the replay ignored finishes nothing
                    steps[uid] = state
                    if state == "done":
                        done[uid] = newest  # in the order they finished
        gone, freed = set(), spare
        for uid in list(done)[:max(0, len(done) - KEEP_DONE)]:
            if max(done[uid], self._entries[uid].descriptor.date) > cutoff or not self._was_taken(uid):
                continue
            gone.add(uid)
            freed += size[uid]
            if freed >= over + DROP_RESERVE:
                break
        return frozenset(gone) if freed >= over else frozenset()  # none gone: the plain rewrite had its turn

    def _compact(self, over, gone=frozenset()):
        """Rewrite the file denser: True once replaced, False when too little would be gained (over always is enough).

        Every line stays, in order, but those of the update_ids in gone (_old_done), which memory forgets too; one
        this reader cannot read is copied byte for byte. OSError leaves the old file in place. Runs under the
        writer lock with no handle open (Windows replaces no open file).
        """
        least = min(MAX_FILE // 64, over)  # near the cap room for the one pending line is worth a rewrite too
        if not gone and self._end - self._packed < least:  # new lines free at most their own size
            return False
        path = os.path.realpath(self._path)  # an 8.3 alias would become the new file's name
        tmp = path + ".compact"
        try:
            os.unlink(tmp)  # left by a crash
        except FileNotFoundError:
            pass
        flags = getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NOINHERIT", 0)
        src, st = self._opened(False)
        with src:
            fd = os.open(tmp, flags | os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                read = written = 0
                inside = False  # in a line longer than one piece: its pieces are no lines of their own
                try:
                    out = open(fd, "wb", buffering=-1)
                except BaseException:
                    os.close(fd)
                    raise
                with out:
                    while piece := src.readline(MAX_LINE + 1):
                        read += len(piece)
                        if read > self._end:
                            raise OSError("queue file grew while read")
                        kept = piece if inside else self._dense(piece)
                        if gone and not inside and (self._decode(piece.removesuffix(b"\n")) or {}).get("u") in gone:
                            kept = b""
                        inside = not piece.endswith(b"\n")
                        out.write(kept)
                        written += len(kept)
                    if read != self._end:  # shortened under the copy, even if it is whole again by now
                        raise OSError("queue file shrank while read")
                    if self._end - written < least:
                        self._packed = written
                        return False
                    out.flush()
                    os.fsync(out.fileno())
                src.close()
                now = os.lstat(path)
                if now.st_size != self._end or not os.path.samestat(now, st):
                    raise OSError("queue file changed while compacted")
                os.replace(tmp, path)
            finally:
                try:
                    os.unlink(tmp)  # gone already after the replace
                except OSError:
                    pass
        _sync_dir(path)
        self._end = self._packed = written
        for uid in gone:
            del self._entries[uid]
        if gone:
            _log.warning("phone media queue full: %d old done records dropped", len(gone))
        return True

    def _dense(self, piece):
        """piece with its escapes as UTF-8, or piece itself unless that reads back as the same line."""
        if b"\\u" not in piece:
            return piece
        body = piece.removesuffix(b"\n")
        line = self._decode(body)
        if line is None:
            return piece
        try:
            dense = json.dumps(line, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except ValueError:  # a lone surrogate has no UTF-8 form
            return piece
        return dense + piece[len(body):] if self._decode(dense) == line else piece

    def _append(self, f, st, data, room):
        """None once data is durable at the end of f, else Refused with the file as memory holds it."""
        if st.st_size != self._end:
            self._broken = "file_changed"  # another writer appended: this object's view is stale until reload
            return Refused("file_changed")
        if self._cut is not None:  # a crash's unusable tail would eat the room kept for retries: cut it off
            try:
                os.ftruncate(f.fileno(), self._cut)
                os.fsync(f.fileno())
            except OSError:
                self._broken = "write_failed"  # the tail may be cut or not: refuse until reload
                return Refused("write_failed")
            self._end, self._cut, self._fresh_line = self._cut, None, False
        if self._fresh_line:
            data = b"\n" + data
        if self._end + len(data) + room > MAX_FILE:
            return Refused("file_full")  # past MAX_FILE the file would no longer load
        try:
            if f.write(data) != len(data):
                raise OSError("short write")
            os.fsync(f.fileno())
        except OSError:
            try:  # a part may have landed: cut it off, so the file holds only what memory holds
                os.ftruncate(f.fileno(), self._end)
                os.fsync(f.fileno())
            except OSError:
                self._broken = "write_failed"  # the file may hold a line memory lacks: refuse until reload
            return Refused("write_failed")
        self._end += len(data)
        self._fresh_line = False
        return None

    def _opened(self, write):
        """The queue file opened (append or read), and its fstat; OSError unless it is the one regular file
        lstat saw at the path, reached through no symlink or junction, with no other hard link."""
        path = str(self._path)
        seen = _checked(path)
        created = write and seen is None
        flags = getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NOINHERIT", 0)
        if write:
            flags |= os.O_WRONLY | os.O_APPEND | (os.O_CREAT | os.O_EXCL if created else 0)
        fd = os.open(path, flags, 0o600)
        try:
            f = open(fd, "ab" if write else "rb", buffering=0 if write else -1)
        except BaseException:
            os.close(fd)
            raise
        try:
            got = os.fstat(f.fileno())
            seen = seen or os.lstat(path)
            if not (stat.S_ISREG(got.st_mode) and os.path.samestat(got, seen) and got.st_nlink == 1):
                raise OSError("queue file changed under its path, or has another hard link")
        except BaseException:
            f.close()
            raise
        if created:
            _sync_dir(path)
        return f, got

    def _load(self):
        try:
            f, st = self._opened(False)
        except FileNotFoundError:
            return  # first run: empty queue
        with f:
            if st.st_size > MAX_FILE:
                raise ValueError("queue file too large")
            read, skip, chunk, start = 0, False, b"", 0
            while True:
                chunk = f.readline(MAX_LINE + 1)
                read += len(chunk)
                if read > MAX_FILE:
                    raise ValueError("queue file too large")
                if not chunk.endswith(b"\n"):
                    if len(chunk) > MAX_LINE:
                        skip = True  # an overlong line: drop its pieces up to its newline
                        continue
                    break  # end of file; chunk is a tail without its newline, or empty
                if skip:
                    self._counts["corrupt"] += 1
                    skip = False
                else:  # a blank line too: this writer never makes one
                    self._fold(chunk[:-1], "corrupt")
                start = read
        self._end = read
        if skip or chunk:  # no newline at the end: a crash cut the last write; the next append starts a new line
            self._fresh_line = True
            if skip:
                self._counts["torn"] += 1
                self._cut = start
            elif not self._fold(chunk, "torn"):  # whole but for its newline: kept, as it is once the next append ends it
                self._cut = start  # unusable: the next write cuts it off, under the writer lock

    def _fold(self, raw_line, key):
        line = self._decode(raw_line)
        if line is None or self._apply(line) is None:
            self._counts[key] += 1
            return False
        return True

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
            names = {name for name, _ in _KINDS[line["k"]][1]}
            if not names - _LATER <= set(line["d"]) <= names:
                return None  # each later key is there or not on its own; an unknown key is no line
            if any(line["d"][name] is None for name in _LATER & set(line["d"])):
                return None  # one form a line: a name that is not set has no key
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
            if old is not None or self._open >= MAX_OPEN:
                return None
            cls, _ = _KINDS[line["k"]]
            record = cls(**line["d"])
            if _fields(line["k"], record) is None:
                return None
            entry = Entry(uid, line["k"], "queued", record)
            self._open += 1
        else:
            if old is None or not _follows(old.kind, old.state, state):
                return None
            entry = Entry(uid, old.kind, state, old.descriptor, line.get("t"), line.get("r"))
            if state not in OPEN:
                self._open -= 1
        self._entries[uid] = entry
        return entry
