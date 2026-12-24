"""Job registry read model (JOBREG1).

Pure value layer: jobs are frozen records, the view is built from a list of
them, and a stop request only appends a root id to an injected durable store.
The service process is the single owner; windows only read the view. No
network, no model call, nothing is sent by itself. No public function raises:
every failure is a typed Refused(reason).
"""

import contextlib
import json
import os
import re
import stat
import threading
import time
import unicodedata
from dataclasses import dataclass
from typing import Protocol

KINDS = ("brain_turn", "speech", "dictation", "phone_media", "send_to_phone", "conveyor_slice", "work_run")
STATES = ("running", "scheduled", "done", "failed", "stopping", "stopped", "stop_failed", "queued",
          "unknown_outcome")  # AC2VIEW1 queued: accepted, waiting for a free slot; not "scheduled", which has a planned time
UNKNOWN_OUTCOME = "unknown_outcome"  # UNKVIS2R2: startup recovery only (make_unknown_outcome), never stoppable
ENDED_STATES = frozenset({"done", "failed", "stopped", UNKNOWN_OUTCOME})  # stop_failed: the stop failed, the job still runs
STOPPABLE_STATES = frozenset({"running", "stop_failed", "queued"})
SCHEDULING_KINDS = frozenset()  # no registered kind has a scheduling source yet (C6, K41)
TITLE_CAP = 120
DONE_LIMIT = 20
JOB_CAP = 10_000
LINE_CAP = 128  # bytes per jsonl line, newline included
FILE_CAP = 4 * 1024 * 1024
STOPS_FILE = "job_stops.jsonl"
_TIME_CAP = 2**63
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}", re.ASCII)
# Default-ignorable letters/marks that are not category C but still render invisibly.
_INVISIBLE = frozenset("\u034f\u115f\u1160\u17b4\u17b5\u3164\uffa0") | frozenset(
    chr(c) for c in (*range(0x180B, 0x1810), *range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0))
)
_REPARSE = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT
_LOCK_AT = FILE_CAP + LINE_CAP  # Windows byte-range locks are mandatory: keep the lock byte off any legal content
LOCK_WAIT_S = 30  # Windows lock wait deadline; LK_LOCK alone gives up after 10 one-second tries
_LOCK_POLL_S = 0.02
_APPEND_LOCK = threading.Lock()
try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None
    import fcntl


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Job:
    id: str
    kind: str
    title: str
    state: str
    parent: str | None
    stoppable: bool
    started: int
    ended: int | None


@dataclass(frozen=True)
class View:
    running: tuple  # Sürüyor: started ascending
    done: tuple  # Bitti: last DONE_LIMIT by ended descending
    scheduled: tuple  # Zamanlanmış: empty while no kind has a scheduling source
    scheduled_hidden: bool
    queued: tuple = ()  # Sırada (AC2VIEW1): started ascending, never in running


class StopMarkStore(Protocol):
    def append(self, root_id: str) -> "None | Refused": ...

    def load(self) -> "set | Refused": ...


def _id_ok(value):
    return type(value) is str and _ID.fullmatch(value) is not None


def _time_ok(value):
    return type(value) is int and 0 <= value < _TIME_CAP


def _title_ok(value):
    if type(value) is not str or not 0 < len(value) <= TITLE_CAP:
        return False
    if any(unicodedata.category(ch)[0] == "C" or ch in _INVISIBLE for ch in value):
        return False  # Cc, Cf (bidi, zero-width, BOM), Cs (lone surrogates), Co, Cn
    return True


def _job_refusal(job):
    if type(job) is not Job:
        return Refused("not a job")
    if not _id_ok(job.id):
        return Refused("bad id")
    if type(job.kind) is not str or job.kind not in KINDS:
        return Refused("unknown kind")
    if not _title_ok(job.title):
        return Refused("bad title")
    if type(job.state) is not str or job.state not in STATES:
        return Refused("unknown state")
    if job.state == "scheduled" and job.kind not in SCHEDULING_KINDS:
        return Refused("no scheduling source")
    if job.parent is not None and not _id_ok(job.parent):
        return Refused("bad parent")
    if job.parent == job.id:
        return Refused("cycle")
    if type(job.stoppable) is not bool or (job.state == UNKNOWN_OUTCOME and job.stoppable):
        return Refused("bad stoppable")
    if not _time_ok(job.started):
        return Refused("bad started")
    if job.state in ENDED_STATES:
        if not _time_ok(job.ended) or job.ended < job.started:
            return Refused("bad ended")
    elif job.ended is not None:
        return Refused("bad ended")
    return None


def make_job(id, kind, title, state, parent, stoppable, started, ended):
    """A validated Job, or Refused; "unknown_outcome" only through make_unknown_outcome."""
    if type(state) is str and state == UNKNOWN_OUTCOME:
        return Refused("recovery only")
    job = Job(id, kind, title, state, parent, stoppable, started, ended)
    return _job_refusal(job) or job


def make_unknown_outcome(id, kind, title, started, ended):
    """UNKVIS2R2: the recovery-only terminal record of a turn whose result is not known; Job or Refused."""
    job = Job(id, kind, title, UNKNOWN_OUTCOME, None, False, started, ended)
    return _job_refusal(job) or job


def _index(jobs):
    """{id: job} for a valid, acyclic, closed parent tree, or Refused."""
    try:
        items = tuple(jobs)
    except Exception:
        return Refused("not a job list")
    if len(items) > JOB_CAP:
        return Refused("too many jobs")
    by_id = {}
    for job in items:
        refusal = _job_refusal(job)
        if refusal:
            return refusal
        if job.id in by_id:
            return Refused("duplicate id")
        by_id[job.id] = job
    for job in items:
        seen = {job.id}
        node = job
        while node.parent is not None:
            if node.parent not in by_id:
                return Refused("missing parent")
            if node.parent in seen:
                return Refused("cycle")
            seen.add(node.parent)
            node = by_id[node.parent]
    return by_id


def build_view(jobs):
    """The read-only View of jobs, or Refused when any record or the tree is invalid."""
    by_id = _index(jobs)
    if isinstance(by_id, Refused):
        return by_id
    live = [j for j in by_id.values() if j.state not in ENDED_STATES and j.state not in ("scheduled", "queued")]
    queued = [j for j in by_id.values() if j.state == "queued"]
    ended = [j for j in by_id.values() if j.state in ENDED_STATES]
    return View(
        running=tuple(sorted(live, key=lambda j: (j.started, j.id))),
        done=tuple(sorted(ended, key=lambda j: (-j.ended, j.id))[:DONE_LIMIT]),
        scheduled=(),
        scheduled_hidden=not SCHEDULING_KINDS,
        queued=tuple(sorted(queued, key=lambda j: (j.started, j.id))),
    )


def request_stop(jobs, job_id, store):
    """Append the stop mark of job_id's root to store; the root id, or Refused."""
    by_id = _index(jobs)
    if isinstance(by_id, Refused):
        return by_id
    job = by_id.get(job_id) if _id_ok(job_id) else None
    if job is None:
        return Refused("unknown job")
    if not job.stoppable:
        return Refused("not stoppable")
    if job.state not in STOPPABLE_STATES:
        return Refused("not running")
    while job.parent is not None:
        job = by_id[job.parent]
    try:
        result = store.append(job.id)
    except Exception:
        return Refused("store failed")
    if result is not None:
        return result if isinstance(result, Refused) else Refused("store failed")
    return job.id


def _not_plain(st):
    return not stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & _REPARSE


def _open_plain(path, flags):
    """fd of the plain file at path; None when absent and flags lack O_CREAT; Refused when not plain or swapped."""
    for _ in range(2):
        try:
            before = os.lstat(path)
        except FileNotFoundError:
            before = None
        if before is None and not flags & os.O_CREAT:
            return None
        if before is not None and _not_plain(before):
            return Refused("not a plain file")
        # absent: O_EXCL fails on a link planted after the lstat instead of following it (O_NOFOLLOW is 0 on Windows)
        want = flags | os.O_EXCL if before is None else flags & ~os.O_CREAT
        want |= getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, want, 0o600)
        except FileExistsError:
            continue  # another writer created it first: re-check it as an existing file
        try:
            st = os.fstat(fd)
        except OSError:
            os.close(fd)
            raise
        swapped = before is not None and (st.st_ino, st.st_dev) != (before.st_ino, before.st_dev)
        if _not_plain(st) or swapped or st.st_nlink != 1:  # a hardlink would write into another file
            os.close(fd)
            return Refused("not a plain file")
        return fd
    return Refused("io")


_waits = threading.local()  # .end: time.monotonic() value at which this thread stops waiting for a journal lock


@contextlib.contextmanager
def _lock_deadline(end):
    """In this thread, no wait of _lock or _held inside the block goes past end (posix: _held only)."""
    before = getattr(_waits, "end", None)
    _waits.end = end
    try:
        yield
    finally:
        _waits.end = before


@contextlib.contextmanager
def _held(lock):
    """`with lock`, but TimeoutError when _lock_deadline ends first."""
    end = getattr(_waits, "end", None)
    if not lock.acquire(timeout=-1 if end is None else max(0.0, end - time.monotonic())):
        raise TimeoutError("lock")
    try:
        yield
    finally:
        lock.release()


def _lock(fd):
    """Cross-process exclusive lock; the Windows lock byte lies past FILE_CAP so reads and writes never touch it."""
    if msvcrt:
        deadline, end = time.monotonic() + LOCK_WAIT_S, getattr(_waits, "end", None)
        if end is not None:
            deadline = min(deadline, end)
        while True:
            os.lseek(fd, _LOCK_AT, os.SEEK_SET)  # locking() starts at the current position
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except PermissionError:  # EACCES = held by another process; any other OSError fails at once
                if time.monotonic() >= deadline:
                    raise
            time.sleep(_LOCK_POLL_S)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX)


def _unlock(fd):
    if msvcrt:
        try:
            os.lseek(fd, _LOCK_AT, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass  # close() releases it anyway; never turn a durable write into a refusal
    # flock is released by close


def _no_dupes(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key")
    return dict(pairs)


def _no_constant(name):
    raise ValueError(name)


def _mark(line):
    """The root id of one stored line, or None when the line is corrupt."""
    if len(line) + 1 > LINE_CAP:
        return None
    try:
        value = json.loads(line.decode("ascii"), object_pairs_hook=_no_dupes, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        return None
    if type(value) is not dict or set(value) != {"root"} or not _id_ok(value["root"]):
        return None
    return value["root"]


class FileStopMarkStore:
    """<talk_state>/job_stops.jsonl: append + fsync; corrupt lines are skipped and counted."""

    def __init__(self, talk_state):
        self._dir = talk_state
        self.corrupt = 0

    def _path(self):
        return os.path.join(os.fspath(self._dir), STOPS_FILE)

    def append(self, root_id):
        if not _id_ok(root_id):
            return Refused("bad id")
        line = json.dumps({"root": root_id}, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"
        if len(line) > LINE_CAP:
            return Refused("line too long")
        try:
            with _APPEND_LOCK:  # threads of this process; _lock covers other processes
                fd = _open_plain(self._path(), os.O_RDWR | os.O_APPEND | os.O_CREAT)
                if isinstance(fd, Refused):
                    return fd
                try:
                    _lock(fd)
                    try:
                        size = os.fstat(fd).st_size
                        if size > 0:
                            os.lseek(fd, size - 1, os.SEEK_SET)
                            if os.read(fd, 1) != b"\n":
                                # close a torn tail; the non-ASCII byte keeps it corrupt so it never becomes a live mark
                                line = b"\xff\n" + line
                        if size + len(line) > FILE_CAP:
                            return Refused("too large")  # never grow past the cap load() accepts
                        if os.write(fd, line) != len(line):
                            return Refused("short write")
                        os.fsync(fd)
                        if os.fstat(fd).st_size != size + len(line):
                            return Refused("io")  # truncated by a writer that ignores the lock
                    finally:
                        _unlock(fd)
                finally:
                    os.close(fd)
        except (OSError, TypeError, ValueError):
            return Refused("io")
        return None

    def load(self):
        """Marks, or Refused; self.corrupt is the corrupt line count of this read."""
        self.corrupt = 0
        result = self.load_counted()
        if isinstance(result, Refused):
            return result
        marks, self.corrupt = result
        return marks

    def load_counted(self):
        """(marks, corrupt line count) of one read, or Refused; shares no counter with other readers."""
        try:
            fd = _open_plain(self._path(), os.O_RDONLY)
            if fd is None:
                return set(), 0
            if isinstance(fd, Refused):
                return fd
            try:
                if os.fstat(fd).st_size > FILE_CAP:
                    return Refused("too large")
                raw = os.read(fd, FILE_CAP + 1)
            finally:
                os.close(fd)
        except (OSError, TypeError, ValueError):
            return Refused("io")
        if len(raw) > FILE_CAP:
            return Refused("too large")
        *lines, tail = raw.split(b"\n")
        marks, corrupt = set(), 0
        for line in lines:
            root = _mark(line)
            if root is None:
                corrupt += 1
            else:
                marks.add(root)
        if tail:
            corrupt += 1  # torn final line
        return marks, corrupt
