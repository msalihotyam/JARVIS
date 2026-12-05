"""Job registry read model (JOBREG1).

Pure value layer: jobs are frozen records, the view is built from a list of
them, and a stop request only appends a root id to an injected durable store.
The service process is the single owner; windows only read the view. No
network, no model call, nothing is sent by itself. No public function raises:
every failure is a typed Refused(reason).
"""

import json
import os
import re
import stat
import unicodedata
from dataclasses import dataclass
from typing import Protocol

KINDS = ("brain_turn", "speech", "dictation", "phone_media", "send_to_phone", "conveyor_slice")
STATES = ("running", "scheduled", "done", "failed", "stopping", "stopped", "stop_failed")
ENDED_STATES = frozenset({"done", "failed", "stopped"})  # stop_failed: the stop failed, the job still runs
STOPPABLE_STATES = frozenset({"running", "stop_failed"})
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
    chr(c) for c in (*range(0x180B, 0x1810), *range(0xFE00, 0xFE10))
)
_REPARSE = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT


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
    if type(job.stoppable) is not bool:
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
    """A validated Job, or Refused."""
    job = Job(id, kind, title, state, parent, stoppable, started, ended)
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
    live = [j for j in by_id.values() if j.state not in ENDED_STATES and j.state != "scheduled"]
    ended = [j for j in by_id.values() if j.state in ENDED_STATES]
    return View(
        running=tuple(sorted(live, key=lambda j: (j.started, j.id))),
        done=tuple(sorted(ended, key=lambda j: (-j.ended, j.id))[:DONE_LIMIT]),
        scheduled=(),
        scheduled_hidden=not SCHEDULING_KINDS,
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


def _plain_or_missing(path):
    """True when path is a plain file, False when absent, Refused otherwise."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & _REPARSE:
        return Refused("not a plain file")
    return True


def _open(path, flags):
    flags |= getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0) | getattr(os, "O_NOFOLLOW", 0)
    return os.open(path, flags, 0o600)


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
            path = self._path()
            if isinstance(_plain_or_missing(path), Refused):
                return Refused("not a plain file")
            fd = _open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT)
            try:
                if os.fstat(fd).st_size > FILE_CAP:
                    return Refused("too large")
                if os.lseek(fd, 0, os.SEEK_END) > 0:
                    os.lseek(fd, -1, os.SEEK_END)
                    if os.read(fd, 1) != b"\n":
                        line = b"\n" + line  # close a torn tail so it cannot swallow this mark
                if os.write(fd, line) != len(line):
                    return Refused("short write")
                os.fsync(fd)
            finally:
                os.close(fd)
        except (OSError, TypeError, ValueError):
            return Refused("io")
        return None

    def load(self):
        self.corrupt = 0
        try:
            path = self._path()
            kind = _plain_or_missing(path)
            if kind is False:
                return set()
            if isinstance(kind, Refused):
                return kind
            fd = _open(path, os.O_RDONLY)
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
        marks = set()
        for line in lines:
            root = _mark(line)
            if root is None:
                self.corrupt += 1
            else:
                marks.add(root)
        if tail:
            self.corrupt += 1  # torn final line
        return marks
