"""Turn-to-job links (TURNJOBLINK1).

BrainTurns appends {"turn","root"} to <talk_state>/turn_jobs.jsonl before the
brain call, under the JOBREG1 stop-mark file rules: plain file (no reparse
point, no hardlink, no swap), cross-process lock, fsync, a line of at most 128
bytes with its newline, the 4 MiB file cap, strict ASCII JSON. The reader maps
turn -> root (the last line of a turn wins); turn_state() tells recovery
whether a turn's job root was stopped. Before a line would pass the file cap the
file is written new without the rows of turns that ended more than KEEP_S ago; an
open or unknown turn keeps its rows (LONGCAPS1). The full file stays as OLD_FILE until
every row of it that the new one lacks is durable there; a reader takes both files as
one, and the next writer finishes what a cut left (PK5JOBS1FIX); when that does not fit, it first leaves out the
rows of ended turns there too (PK6JOBS1). A turn id is the record key K44
"in:pc:<id>": a window turn "<boot hex>-<n>", a phone turn "tg.<uid>".
No network, nothing sent. No public function raises: a failure is Refused.
"""

import json
import logging
import os
import re
import threading
import time
from bisect import bisect_left
from collections import Counter, defaultdict
from contextlib import contextmanager

from jarvis import job_registry as jr
from jarvis import talk_boundary as tb
from jarvis import talk_recover
from jarvis.talk_remaining import _retry_busy

LINKS_FILE = "turn_jobs.jsonl"
LOCK_FILE = LINKS_FILE + ".lock"  # held by every writer: Windows replaces no open file, so its own lock cannot cover that
NEW_FILE = LINKS_FILE + ".new"
OLD_FILE = LINKS_FILE + ".old"  # a second name of the file while it is replaced; it goes only when no row is in it alone
RECORD_FILE = "pc_keyed.jsonl"  # the talk record beside <talk_state>, only read here
RECORD_CAP = 256 * 1024 * 1024  # a larger record is not read: then no turn counts as ended
RECORD_LINE = 12 * tb.REPLY_CAP + 1024  # a reply at its cap, each character as two \uXXXX, and the other fields
RENEW_TRIES = 3
READ_TRIES = 8  # of a reader whose files were replaced while it read them
KEEP_S = 30 * 24 * 3600
STOPPED = "stopped"
NOT_STOPPED = "not_stopped"
UNKNOWN = "unknown"
HALF = "half"
NOTE_KEY = "note:recover:"
Refused = jr.Refused
_TURN = re.compile(r"in:pc:[0-9a-z.-]{1,40}", re.ASCII)
_NAMED = re.compile(rb'"turn"\s*:\s*"(in:pc:[0-9a-z.-]{1,40})"')  # the turn a corrupt line still names
_MARK = re.compile(rb'["{}\[\],:]')
_TEXT = re.compile(rb'(?:[^"\\]|\\.)*+', re.DOTALL)  # inside a JSON string, up to its end or a last lone backslash
_NAME_CAP = 1024  # bytes kept of one string: a reply key is under 50 characters, each at most six bytes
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


def _whole(fd, cap):
    """The bytes of a link file, at most one past the cap; OSError when it ends before its size."""
    left, parts = min(os.fstat(fd).st_size, cap + 1), []
    while left:
        part = os.read(fd, left)
        if not part:
            raise OSError("short read")
        parts.append(part)
        left -= len(part)
    return b"".join(parts)


def _lines(raw):
    """The lines of a link file; a torn last one ends in the byte that _write closes it with."""
    *lines, tail = raw.split(b"\n")
    return lines + [tail + b"\xff"] if tail else lines


def _less(lines, other):
    """The lines that other does not hold, in order; a line that is there twice must be in other twice."""
    left, out = Counter(other), []
    for line in lines:
        if left[line]:
            left[line] -= 1
        else:
            out.append(line)
    return out


def _roots(lines):
    """{turn: its roots in order} of the lines that are whole."""
    out = defaultdict(list)
    for got in filter(None, map(_link, lines)):
        out[got[0]].append(got[1])
    return out


def _lacks(old, live):
    """(the lines of old that live still lacks, in order; the turns that have a newer row in live).

    live took over every row of a turn or none, and a replay writes them in order: so its rows of a turn are
    the first ones of old, or one of them came later and then live alone counts for that turn."""
    had, has = _roots(old), _roots(live)
    newer = {turn for turn, roots in has.items() if had.get(turn, [])[:len(roots)] != roots}
    junk, seen, out = Counter(line for line in live if _link(line) is None), Counter(), []
    for line in old:
        got = _link(line)
        if got is None:
            if junk[line]:
                junk[line] -= 1
            else:
                out.append(line)
        elif got[0] not in newer:
            seen[got[0]] += 1
            if seen[got[0]] > len(has.get(got[0], ())):
                out.append(line)
    return out, newer


def _joined(old, live):
    """The lines of both files as one, the last row of a turn being its newest.

    A line that a cut replay left half written is the start of a row that live lacks: the whole row counts."""
    lacks, newer = _lacks(old, live)
    junk = _less([line for line in live if _link(line) is None], old)
    whole = sorted(line for line in lacks if _link(line) is not None)
    torn = []
    for line in junk:
        at = bisect_left(whole, line[:-1])
        if line.endswith(b"\xff") and at < len(whole) and whole[at].startswith(line[:-1]):
            torn.append(line)
    # a turn that lacks nothing but has a corrupt line in live alone: what stands last in live counts
    newer |= _named(_less(junk, torn)) - set(_roots(lacks)) - _named(lacks)
    known = [line for line in live if (got := _link(line)) is not None and got[0] not in newer]
    return torn + old + _less(live, known + torn + [line for line in old if _link(line) is None])


def _named(lines):
    """The turns that the corrupt ones of these lines name."""
    return {t.decode("ascii") for line in lines if _link(line) is None for t in _NAMED.findall(line)}


class _KeyScan:
    """The turns that the own "key" field of one long JSON line names, the line fed in parts."""

    def __init__(self):
        self.turns = set()
        self._depth, self._name, self._last = 0, None, None
        self._text, self._slash = None, False  # the string that is open, and whether a part ended in its backslash

    def feed(self, part):
        at = 0
        while at < len(part):
            if self._text is None:
                mark = _MARK.search(part, at)
                if mark is None:
                    return
                at = mark.end()
                self._sign(mark.group())
                continue
            if self._slash:
                got, self._slash = part[at:at + 1], False
                at += 1
            else:
                body = _TEXT.match(part, at)
                got, at = body.group(), body.end()
                if part[at:at + 1] == b"\\":
                    got, self._slash = got + b"\\", True
                    at += 1
                elif at < len(part):
                    self._keep(got)
                    self._string()
                    at += 1
                    continue
            self._keep(got)

    def _keep(self, got):
        if len(self._text) <= _NAME_CAP:
            self._text += got[:_NAME_CAP + 1]

    def _sign(self, mark):
        if mark == b'"':
            self._text = b""
        elif mark in (b"{", b"["):
            self._depth += 1
        elif mark in (b"}", b"]"):
            self._depth -= 1
        elif self._depth == 1:
            self._name = self._last if mark == b":" else None

    def _string(self):
        raw, self._text = self._text, None
        if self._depth != 1:
            return
        try:
            value = json.loads(b'"%s"' % raw) if len(raw) <= _NAME_CAP else ""
        except ValueError:
            value = ""
        if self._name is None:
            self._last = value
        elif self._name == "key" and value.startswith("reply:"):
            self.turns.add("in:pc:" + value[len("reply:"):])


class FileTurnLinks:
    """<talk_state>/turn_jobs.jsonl; constructing it does no I/O."""

    def __init__(self, talk_state, clock=time.time):
        self._dir, self._clock = talk_state, clock
        self._held = None  # the locked link file while _locked is open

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
                        out = self._recover()  # what a cut left behind
                        if out is not None:
                            return out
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
        with self._locked() as fd:
            if isinstance(fd, Refused):
                return fd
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
        return None

    @contextmanager
    def _locked(self):
        """fd of the link file under its own lock, which older builds take too, or Refused; inside it, the same fd.

        Only under _APPEND_LOCK and the lock file."""
        if self._held is not None:
            yield self._held
            return
        fd = jr._open_plain(self._path(), os.O_RDWR | os.O_APPEND | os.O_CREAT)
        if isinstance(fd, Refused):
            yield fd
            return
        try:
            jr._lock(fd)
            self._held = fd
            try:
                yield fd
            finally:
                self._held = None
                jr._unlock(fd)
        finally:
            os.close(fd)

    def _renew(self):
        """True once the file is in place without the rows of long ended turns; False when no row may go.

        Every other row stays byte for byte and in order: a corrupt one, and each row of a turn a corrupt
        one names. The old file is whole until os.replace; a cut before that leaves only NEW_FILE, which the next call
        removes. A file that another writer changed since it was read is read again, RENEW_TRIES times in all.
        A row that comes even later, before the replace, is put behind the kept ones by _recover."""
        over = self._ended()  # the long read comes first, not between the read of the file and its replace
        for _ in range(RENEW_TRIES):
            raw = self._raw()
            if raw is None:
                return False
            *lines, tail = raw.split(b"\n")
            rows = [(line, _link(line)) for line in lines]
            torn = [line for line, got in rows if got is None] + [tail]
            ended = over - {t.decode("ascii") for line in torn for t in _NAMED.findall(line)}
            kept = [line for line, got in rows if got is None or got[0] not in ended]
            if len(kept) == len(lines):
                return False
            if self._swap(raw, b"\n".join(kept + [tail]), over):
                return True
        return False

    def _raw(self):
        """The bytes of the link file; None when there is no plain file within the cap."""
        raw = self._bytes(LINKS_FILE, jr.FILE_CAP)
        return None if isinstance(raw, Refused) else raw

    def _bytes(self, name, cap, twin=False):
        """The bytes of a file of this folder, None when it is absent, or Refused; twin: it has its two names."""
        fd = self._open_twin() if twin else jr._open_plain(self._path(name), os.O_RDONLY)
        if fd is None or isinstance(fd, Refused):
            return fd
        try:
            raw = _whole(fd, cap)
        finally:
            os.close(fd)
        return Refused("too large") if len(raw) > cap else raw

    def _open_twin(self):
        """fd, only to read, of the link file while OLD_FILE is its one other name; Refused when it is not."""
        flags = getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self._path(), os.O_RDONLY | flags)
        try:
            st = os.fstat(fd)
            if not jr._not_plain(st) and st.st_nlink == 2 and self._names() == ((st.st_ino, st.st_dev),) * 2:
                return fd
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)
        return Refused("not a plain file")

    def _names(self):
        """Which file the link file and OLD_FILE are now, None for one that is not there."""
        out = []
        for name in (LINKS_FILE, OLD_FILE):
            try:
                st = os.lstat(self._path(name))
                out.append((st.st_ino, st.st_dev))
            except FileNotFoundError:
                out.append(None)
        return tuple(out)

    def _twin(self):
        live, old = self._names()
        return old is not None and live == old

    def _drop(self, name):
        try:
            os.unlink(self._path(name))
        except FileNotFoundError:
            pass

    def _recover(self, over=None):
        """None once no row is in OLD_FILE alone and it is gone, or Refused and it stays for the next call.

        The caller holds the lock file. A row that only OLD_FILE holds came while the file was replaced, or it
        is of a turn that ended long ago (over) and was left out: that one is not brought back. A row of a turn
        that has a newer row in the link file is not either, the last row of a turn counts."""
        live, old = self._names()
        if old is not None and live != old:
            over = self._ended() if over is None else over  # the long read comes before the lock
            with self._locked() as fd:  # one lock from the read to the replay: no older build gets a row in between
                out = fd if isinstance(fd, Refused) else self._replay(fd, over)
            if out is not None:
                return out
        _retry_busy(lambda: self._drop(OLD_FILE))  # a reader may have it open
        return None

    def _replay(self, fd, over):
        """None once every row that only OLD_FILE holds is durable in the locked link file fd, or Refused."""
        old = self._bytes(OLD_FILE, 2 * jr.FILE_CAP)  # full, and what a writer that ignores the cap put behind it
        if old is None or isinstance(old, Refused):
            return old
        os.lseek(fd, 0, os.SEEK_SET)
        live = _whole(fd, jr.FILE_CAP)
        if len(live) > jr.FILE_CAP:
            return Refused("too large")
        old, live = _lines(old), _lines(live)
        lacks, _ = _lacks(old, live)
        over = over - _named(old + live)
        rows = [line for line in lacks if (got := _link(line)) is None or got[0] not in over]
        if not rows:
            os.fsync(fd)  # they were found there, but a writer that was cut may not have synced them
            return None
        out = self._write(b"\n".join(rows) + b"\n")
        if out != Refused("too large"):
            return out
        rows = [line for line in live if (got := _link(line)) is None or got[0] not in over] + rows
        data = b"\n".join(rows) + b"\n"
        if len(data) > jr.FILE_CAP:
            return out
        made = self._make(data)

        def put():
            self._check(made)
            os.replace(self._path(NEW_FILE), self._path(OLD_FILE))
        _retry_busy(put)
        os.ftruncate(fd, 0)  # OLD_FILE holds every row now; a cut from here on is an unfinished replay
        return self._write(data)

    def _make(self, data):
        """The stat of NEW_FILE, written new with data and synced."""
        self._drop(NEW_FILE)  # what a cut left behind
        with open(self._path(NEW_FILE), "xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            made = os.fstat(handle.fileno())
        if made.st_size != len(data):
            raise OSError("short write")
        return made

    def _check(self, made):
        """OSError when NEW_FILE is not the file that _make wrote."""
        fd = jr._open_plain(self._path(NEW_FILE), os.O_RDONLY)
        if fd is None or isinstance(fd, Refused):
            raise OSError("new file is gone or not plain")
        try:
            st = os.fstat(fd)
        finally:
            os.close(fd)
        if (st.st_ino, st.st_dev, st.st_size) != (made.st_ino, made.st_dev, made.st_size):
            raise OSError("not the file that was written")

    def _swap(self, raw, data, over):
        """True once data is in the place of a file that still holds raw; False when it holds something else."""
        new, made = self._path(NEW_FILE), self._make(data)

        def put():
            if self._twin():
                self._drop(OLD_FILE)  # of the try before
            if self._raw() != raw:
                return False
            self._check(made)
            os.link(self._path(), self._path(OLD_FILE))  # from here a new writer is refused: not a plain file
            os.replace(new, self._path())
            return True
        try:
            if not _retry_busy(put):
                os.unlink(new)
                return False
        finally:
            if self._twin():  # not replaced: no row is in OLD_FILE alone
                _retry_busy(lambda: self._drop(OLD_FILE))
        if self._recover(over) is not None:
            raise OSError("late rows not written")
        return True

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
                    scan = _KeyScan()
                    while raw:
                        scan.feed(raw)
                        raw = b"" if raw.endswith(b"\n") else handle.readline(RECORD_LINE + 1)
                    undated |= scan.turns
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
            for _ in range(READ_TRIES):
                try:
                    names = self._names()
                    got = self._both(names)
                    if self._names() == names:
                        break
                except OSError:
                    got = Refused("io")
        except Exception:
            return Refused("io")
        if isinstance(got, Refused):
            return got
        last, corrupt = {}, 0
        for line in got:
            row = _link(line)
            if row is None:
                corrupt += 1
                for turn in _NAMED.findall(line):
                    last[turn.decode("ascii")] = _CORRUPT
            else:
                last[row[0]] = row[1]
        links = {t: r for t, r in last.items() if r is not _CORRUPT}
        return links, {t for t, r in last.items() if r is _CORRUPT}, corrupt

    def _both(self, names):
        """The lines of OLD_FILE, when it is there, and those that only the link file holds, or Refused."""
        twin = names[1] is not None and names[0] == names[1]  # a cut between the two names, or a replace now
        old = None if names[1] is None or twin else self._bytes(OLD_FILE, 2 * jr.FILE_CAP)
        if isinstance(old, Refused):
            return old
        live = self._bytes(LINKS_FILE, jr.FILE_CAP, twin)
        if isinstance(live, Refused):
            return live
        return _joined(_lines(old or b""), _lines(live or b""))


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
