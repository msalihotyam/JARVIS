"""Turn-to-job links (TURNJOBLINK1).

BrainTurns appends {"turn","root"} to <talk_state>/turn_jobs.jsonl before the
brain call, under the JOBREG1 stop-mark file rules: plain file (no reparse
point, no hardlink, no swap), cross-process lock, fsync, a line of at most 128
bytes with its newline, the 4 MiB file cap, strict ASCII JSON. The reader maps
turn -> root (the last line of a turn wins); turn_state() tells recovery
whether a turn's job root was stopped. Before a line would pass the file cap the
file is written new without the rows of turns that ended more than KEEP_S ago; an
open or unknown turn keeps its rows (LONGCAPS1). A turn id is the record key K44
"in:pc:<id>": a window turn "<boot hex>-<n>", a phone turn "tg.<uid>".
No network, nothing sent. No public function raises: a failure is Refused.
"""

import json
import logging
import os
import re
import threading
import time

from jarvis import job_registry as jr
from jarvis import talk_boundary as tb
from jarvis import talk_recover
from jarvis.talk_remaining import _retry_busy

LINKS_FILE = "turn_jobs.jsonl"
LOCK_FILE = LINKS_FILE + ".lock"  # held by every writer: Windows replaces no open file, so its own lock cannot cover that
NEW_FILE = LINKS_FILE + ".new"
OLD_FILE = LINKS_FILE + ".old"  # a second name of the file while it is replaced, so that a late row is still found
RECORD_FILE = "pc_keyed.jsonl"  # the talk record beside <talk_state>, only read here
RECORD_CAP = 256 * 1024 * 1024  # a larger record is not read: then no turn counts as ended
RECORD_LINE = 12 * tb.REPLY_CAP + 1024  # a reply at its cap, each character as two \uXXXX, and the other fields
RENEW_TRIES = 3
KEEP_S = 30 * 24 * 3600
STOPPED = "stopped"
NOT_STOPPED = "not_stopped"
UNKNOWN = "unknown"
HALF = "half"
NOTE_KEY = "note:recover:"
Refused = jr.Refused
_TURN = re.compile(r"in:pc:[0-9a-z.-]{1,40}", re.ASCII)
_NAMED = re.compile(rb'"turn"\s*:\s*"(in:pc:[0-9a-z.-]{1,40})"')  # the turn a corrupt line still names
_REPLIED = re.compile(rb'"key"\s*:\s*"reply:([0-9a-z.-]{1,40})"')  # the turn a reply line past RECORD_LINE names
_NAME_SPAN = 128  # bytes kept from one part of such a line to the next: a name may lie across the cut
_CORRUPT = object()
_APPEND_LOCK = threading.Lock()
_log = logging.getLogger(__name__)


def turn_ok(value):
    return type(value) is str and _TURN.fullmatch(value) is not None


def _link(line):
    """(turn, root) of one stored line, or None when the line is corrupt."""
    if len(line) + 1 > jr.LINE_CAP:
        return None
    try:
        value = json.loads(line.decode("ascii"), object_pairs_hook=jr._no_dupes, parse_constant=jr._no_constant)
    except (ValueError, RecursionError):
        return None
    if type(value) is not dict or set(value) != {"turn", "root"}:
        return None
    if not turn_ok(value["turn"]) or not jr._id_ok(value["root"]):
        return None
    return value["turn"], value["root"]


def _whole(fd):
    """The bytes of a link file, at most one past the cap; OSError when it ends before its size."""
    left, parts = min(os.fstat(fd).st_size, jr.FILE_CAP + 1), []
    while left:
        part = os.read(fd, left)
        if not part:
            raise OSError("short read")
        parts.append(part)
        left -= len(part)
    return b"".join(parts)


class FileTurnLinks:
    """<talk_state>/turn_jobs.jsonl; constructing it does no I/O."""

    def __init__(self, talk_state, clock=time.time):
        self._dir, self._clock = talk_state, clock

    def _path(self, *name):
        return os.path.join(os.fspath(self._dir), *(name or (LINKS_FILE,)))

    def append(self, turn, root):
        """None once the link is durable, or Refused."""
        if not turn_ok(turn):
            return Refused("bad turn")
        if not jr._id_ok(root):
            return Refused("bad id")
        line = json.dumps({"turn": turn, "root": root}, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"
        if len(line) > jr.LINE_CAP:
            return Refused("line too long")
        try:
            with _APPEND_LOCK:  # threads of this process; the lock file covers other processes
                held = jr._open_plain(self._path(LOCK_FILE), os.O_RDWR | os.O_CREAT)
                if isinstance(held, Refused):
                    return held
                try:
                    jr._lock(held)
                    try:
                        self._drop(OLD_FILE)  # after a cut the file has two names, and no reader or writer takes it
                        out = self._write(line)
                        if out == Refused("too large") and self._renew():
                            out = self._write(line)
                        return out
                    finally:
                        jr._unlock(held)
                finally:
                    os.close(held)
        except Exception:
            return Refused("io")

    def _write(self, line):
        """None once line is durable at the end of the file, or Refused; the caller holds the lock file."""
        fd = jr._open_plain(self._path(), os.O_RDWR | os.O_APPEND | os.O_CREAT)
        if isinstance(fd, Refused):
            return fd
        try:
            jr._lock(fd)
            try:
                size = os.fstat(fd).st_size
                if size > 0:
                    os.lseek(fd, size - 1, os.SEEK_SET)
                    if os.read(fd, 1) != b"\n":
                        line = b"\xff\n" + line  # close a torn tail; it stays corrupt, never a live link
                if size + len(line) > jr.FILE_CAP:
                    return Refused("too large")
                if os.write(fd, line) != len(line):
                    return Refused("short write")
                os.fsync(fd)
                if os.fstat(fd).st_size != size + len(line):
                    return Refused("io")  # truncated by a writer that ignores the lock
            finally:
                jr._unlock(fd)
        finally:
            os.close(fd)
        return None

    def _renew(self):
        """True once the file is in place without the rows of long ended turns; False when no row may go.

        Every other row stays byte for byte and in order: a corrupt one, and each row of a turn a corrupt
        one names. The old file is whole until os.replace; a cut before that leaves only NEW_FILE, which the next call
        removes. A file that another writer changed since it was read is read again, RENEW_TRIES times in all.
        A row that comes even later, before the replace, is put behind the kept ones."""
        over = self._ended()  # the long read comes first, not between the read of the file and its replace
        for _ in range(RENEW_TRIES):
            raw = self._raw()
            if raw is None or len(raw) > jr.FILE_CAP:
                return False
            *lines, tail = raw.split(b"\n")
            rows = [(line, _link(line)) for line in lines]
            torn = [line for line, got in rows if got is None] + [tail]
            ended = over - {t.decode("ascii") for line in torn for t in _NAMED.findall(line)}
            kept = [line for line, got in rows if got is None or got[0] not in ended]
            if len(kept) == len(lines):
                return False
            if self._swap(raw, b"\n".join(kept + [tail])):
                return True
        return False

    def _raw(self):
        """The bytes of the link file, at most one past the cap; None when there is no plain file."""
        fd = jr._open_plain(self._path(), os.O_RDONLY)
        if fd is None or isinstance(fd, Refused):
            return None
        try:
            return _whole(fd)
        finally:
            os.close(fd)

    def _drop(self, name):
        try:
            os.unlink(self._path(name))
        except FileNotFoundError:
            pass

    def _swap(self, raw, data):
        """True once data is in the place of a file that still holds raw; False when it holds something else."""
        new = self._path(NEW_FILE)
        self._drop(NEW_FILE)  # what a cut left behind
        with open(new, "xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            if os.fstat(handle.fileno()).st_size != len(data):
                raise OSError("short write")

        def put():
            self._drop(OLD_FILE)  # of the try before
            if self._raw() != raw:
                return False
            os.link(self._path(), self._path(OLD_FILE))  # from here a new writer is refused: not a plain file
            os.replace(new, self._path())
            return True
        try:
            if not _retry_busy(put):
                os.unlink(new)
                return False
            with open(self._path(OLD_FILE), "rb") as handle:  # nobody has it open now: replace refuses an open file
                whole = handle.read(jr.FILE_CAP + 1)
            if len(whole) > jr.FILE_CAP:  # no writer of ours goes past the cap: never half a row
                raise OSError("late rows past the cap")
            late = whole[len(raw):]
            if late and self._write(late) is not None:
                raise OSError("late rows not written")
            return True
        finally:
            self._drop(OLD_FILE)

    def _ended(self):
        """The turns whose reply line in the talk record is older than KEEP_S; empty when it cannot be read.

        The time in a line past RECORD_LINE is not read: a turn that has such a reply is not ended."""
        fd = jr._open_plain(self._path(os.pardir, RECORD_FILE), os.O_RDONLY)
        if fd is None or isinstance(fd, Refused):
            return set()
        ends, undated = {}, set()
        with os.fdopen(fd, "rb") as handle:
            size = os.fstat(fd).st_size
            if size > RECORD_CAP:
                _log.warning("turn jobs: konuşma kaydı sınırdan büyük, okunmadı")
                return set()
            while raw := handle.readline(RECORD_LINE + 1):  # splits on b"\n" only
                if len(raw) > RECORD_LINE:
                    part = raw
                    while True:
                        undated.update("in:pc:" + name.decode("ascii") for name in _REPLIED.findall(part))
                        if not raw or raw.endswith(b"\n"):
                            break
                        raw = handle.readline(RECORD_LINE + 1)
                        part = part[-_NAME_SPAN:] + raw
                    continue
                try:
                    held = tb._line(json.loads(raw.decode("ascii"), object_pairs_hook=jr._no_dupes,
                                               parse_constant=jr._no_constant))
                except (ValueError, RecursionError):
                    continue
                if held is not None and held.key.startswith("reply:"):
                    turn = "in:pc:" + held.key[len("reply:"):]
                    ends[turn] = max(held.time, ends.get(turn, held.time))
            if handle.tell() < size:
                _log.warning("turn jobs: konuşma kaydı sonuna kadar okunamadı")
                return set()
        before = (self._clock() - KEEP_S) * 1000
        return {turn for turn, at in ends.items() if at < before} - undated

    def load(self):
        """({turn: root}, corrupt line count), or Refused."""
        got = self._read()
        return got if isinstance(got, Refused) else (got[0], got[2])

    def _read(self):
        """({turn: root}, turns whose last line is corrupt, corrupt line count), or Refused."""
        try:
            fd = jr._open_plain(self._path(), os.O_RDONLY)
            if fd is None:
                return {}, set(), 0
            if isinstance(fd, Refused):
                return fd
            try:
                if os.fstat(fd).st_size > jr.FILE_CAP:
                    return Refused("too large")
                raw = _whole(fd)
            finally:
                os.close(fd)
        except Exception:
            return Refused("io")
        if len(raw) > jr.FILE_CAP:
            return Refused("too large")
        *lines, tail = raw.split(b"\n")
        last, corrupt = {}, 0
        rows = [(line, _link(line)) for line in lines]
        if tail:
            rows.append((tail, None))  # a torn final line is corrupt even when it parses
        for line, got in rows:
            if got is None:
                corrupt += 1
                for turn in _NAMED.findall(line):
                    last[turn.decode("ascii")] = _CORRUPT
            else:
                last[got[0]] = got[1]
        links = {t: r for t, r in last.items() if r is not _CORRUPT}
        return links, {t for t, r in last.items() if r is _CORRUPT}, corrupt


def turn_state(talk_state, turn):
    """STOPPED, NOT_STOPPED or UNKNOWN for one turn; Refused("bad turn") for a bad id.

    UNKNOWN only on real corruption: the turn's own link line is corrupt, the link file is
    unreadable, or its root is unmarked while job_stops.jsonl is unreadable or has a corrupt
    line. A turn without a link line (older than the link) is NOT_STOPPED."""
    if not turn_ok(turn):
        return Refused("bad turn")
    try:
        got = FileTurnLinks(talk_state)._read()
        if isinstance(got, Refused):
            return UNKNOWN
        links, bad, _ = got
        if turn in bad:
            return UNKNOWN
        if turn not in links:
            return NOT_STOPPED
        marks = jr.FileStopMarkStore(talk_state).load_counted()
        if isinstance(marks, Refused):
            return UNKNOWN
        if links[turn] in marks[0]:
            return STOPPED
        return UNKNOWN if marks[1] else NOT_STOPPED
    except Exception:
        return UNKNOWN


def recover_at_start(log, inbox, talk_state, live, *, window=100, roots=None):
    """RECOVERWIRE1R: once at service start, before the core takes a command.

    Unanswered turns of the last `window` record turns: a stopped root or unreadable marks or
    link get a note and are never resent; others are re-put on the PC inbox with the same id
    only while live (a phone turn never: its answer would go to the phone), else a "half"
    note. The note is a system line {"key","who","note","turn","result"}: never a reply line,
    so the phone copy drops it; first-wins keys make a second start write nothing.
    [(turn, result)] for the notes written, or Refused; never raises.
    UNKVIS2R2: a dict `roots` also gets {turn: root} for each UNKNOWN turn whose own link
    line is readable; a turn without a readable link gets no entry (it stays a note)."""
    try:
        return _recover_at_start(log, inbox, talk_state, live, window, roots)
    except Exception:
        return Refused("io")


def _recover_at_start(log, inbox, talk_state, live, window, roots=None):
    raw = log.read()
    if type(raw) is not list or len(raw) > tb.LOG_CAP:
        return Refused("bad log")
    got = FileTurnLinks(talk_state)._read()
    links, bad = ({}, None) if isinstance(got, Refused) else got[:2]
    entries, turns, index = [], {}, {}
    for line in raw:
        n, held = len(entries), tb._line(line)
        if held is not None and held.key.startswith("in:pc:") and held.kind in ("text", "retry"):
            job = links.get(held.key)
            if job is not None and not talk_recover._job_ok(job):
                bad = None  # a root recovery cannot name: fail closed for every turn
                job = None
            entries.append({"id": n, "who": "salih", "kind": "text", "job": job})
            turns[n], index[held.key] = held, n
        elif held is not None and held.key.startswith("reply:") and "in:pc:" + held.key[6:] in index:
            entries.append({"id": n, "who": "jarvis", "kind": held.kind, "reply_to": index["in:pc:" + held.key[6:]]})
        elif type(line) is dict and line.get("note") == "recover" and type(line.get("turn")) is str \
                and line["turn"] in index:
            entries.append({"id": n, "who": "system", "kind": talk_recover.STOP_NOTE_KIND, "reply_to": index[line["turn"]]})
    stops = talk_recover.read_stops(jr.FileStopMarkStore(talk_state))
    found = talk_recover.recover(entries, [], 0, None, threshold=0, window=window, stops=stops)
    if not isinstance(found, talk_recover.Recovery):
        return Refused("recover")
    results = [(n, STOPPED if note == talk_recover.STOP_NOTE else UNKNOWN) for n, note in found.stop_notes]
    for n in found.brain_queue:
        held = turns[n]
        if bad is None or held.key in bad:
            results.append((n, UNKNOWN))
        elif live is True and turn_ok(held.key) and not held.key.startswith("in:pc:tg."):
            inbox.put({"id": held.key[6:], "kind": held.kind, "text": held.text})
        else:
            results.append((n, HALF))
    out = []
    for n, result in sorted(results):
        turn = turns[n].key
        key = NOTE_KEY + turn[6:]
        log.append(key, {"key": key, "who": "jarvis", "note": "recover", "turn": turn, "result": result})
        out.append((turn, result))
    if type(roots) is dict:
        roots.update(unknown_roots(talk_state, out))
    return out


def unknown_roots(talk_state, results):
    """UNKVIS2R2: {turn: root} for each UNKNOWN turn of recover_at_start's results whose own link
    line is readable; {} when the link file is unreadable or any root is one recovery cannot name."""
    try:
        got = FileTurnLinks(talk_state)._read()
        if isinstance(got, Refused) or type(results) is not list:
            return {}
        links, bad = got[:2]
        if not all(talk_recover._job_ok(root) for root in links.values()):
            return {}  # recovery fails closed for every turn here, so no row either
        return {t: links[t] for t, r in (i for i in results if type(i) is tuple and len(i) == 2)
                if r == UNKNOWN and turn_ok(t) and t not in bad and t in links}
    except Exception:
        return {}
