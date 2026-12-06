"""Turn-to-job links (TURNJOBLINK1).

BrainTurns appends {"turn","root"} to <talk_state>/turn_jobs.jsonl before the
brain call, under the JOBREG1 stop-mark file rules: plain file (no reparse
point, no hardlink, no swap), cross-process lock, fsync, a line of at most 128
bytes with its newline, the 4 MiB file cap, strict ASCII JSON. The reader maps
turn -> root (the last line of a turn wins); turn_state() tells recovery
whether a turn's job root was stopped. A turn id is the record key K44
"in:pc:<id>": a window turn "<boot hex>-<n>", a phone turn "tg.<uid>".
No network, nothing sent. No public function raises: a failure is Refused.
"""

import json
import os
import re
import threading

from jarvis import job_registry as jr

LINKS_FILE = "turn_jobs.jsonl"
STOPPED = "stopped"
NOT_STOPPED = "not_stopped"
UNKNOWN = "unknown"
Refused = jr.Refused
_TURN = re.compile(r"in:pc:[0-9a-z.-]{1,40}", re.ASCII)
_NAMED = re.compile(rb'"turn"\s*:\s*"(in:pc:[0-9a-z.-]{1,40})"')  # the turn a corrupt line still names
_CORRUPT = object()
_APPEND_LOCK = threading.Lock()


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


class FileTurnLinks:
    """<talk_state>/turn_jobs.jsonl; constructing it does no I/O."""

    def __init__(self, talk_state):
        self._dir = talk_state

    def _path(self):
        return os.path.join(os.fspath(self._dir), LINKS_FILE)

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
            with _APPEND_LOCK:  # threads of this process; jr._lock covers other processes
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
        except Exception:
            return Refused("io")
        return None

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
                raw = os.read(fd, jr.FILE_CAP + 1)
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
