"""Day journal of jobs (AC9JOURNAL1).

One jsonl line per job state change, one file per local day of the write; only
today and yesterday are kept. The job list in memory holds the newest ended
jobs only, so the day summary needs its own record. Storage only: nothing here
starts, sends or schedules anything. No public function raises: every failure
is a typed Refused(reason).

What follows the last line end is a write that never finished (a power cut): a
read leaves it out, and the next append to that file cuts it off and logs it.
"""

import json
import logging
import os
import re
import threading
from pathlib import Path

from jarvis import day_summary, dora_screen
from jarvis import job_registry as jr

Refused = jr.Refused
_log = logging.getLogger(__name__)
_DAY_S = 86_400
_FILE = re.compile(r"job_day-(\d{4}-\d{2}-\d{2})\.jsonl", re.ASCII)
_KEYS = {"id", "kind", "title", "state", "started", "ended"}
_LOCK = threading.Lock()  # threads of this process; jr._lock covers other processes


def _days(wall):
    """(yesterday, today) as local "YYYY-MM-DD", or None on a bad clock value."""
    today = day_summary.local_day(wall)
    before = None if today is None else day_summary.local_day(wall - _DAY_S)
    return None if before is None else (before, today)


def _path(folder, day):
    if not Path(folder).is_absolute():  # "" and "C:" would follow the current directory
        raise ValueError("folder")
    return os.path.join(os.fspath(folder), f"job_day-{day}.jsonl")


def append(folder, job, wall):
    """Store the state job has now in the file of wall's local day (wall = clock seconds); None, or Refused.

    shortcut: the day is the clock's, so a clock set far ahead drops both kept days; keep a day log if that happens.
    """
    try:
        days = _days(wall)
        if days is None:
            return Refused("bad time")
        refusal = jr._job_refusal(job)
        if refusal:
            return refusal
        title = job.title if dora_screen.screen(job.title)[0] is True else ""  # an unreadable list refuses too
        row = {"id": job.id, "kind": job.kind, "title": title, "state": job.state,
               "started": job.started, "ended": job.ended}
        line = json.dumps(row, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"
        with jr._held(_LOCK):
            got = _write(_path(folder, days[1]), line)
            if got is None:
                _drop_old(folder, days[0])
            return got
    except Exception:
        return Refused("io")


def _write(path, line):
    fd = jr._open_plain(path, os.O_RDWR | os.O_APPEND | os.O_CREAT)
    if isinstance(fd, Refused):
        return fd
    try:
        jr._lock(fd)
        try:
            size = os.fstat(fd).st_size
            if size > jr.FILE_CAP:
                return Refused("too large")
            end = _whole(fd).rfind(b"\n") + 1
            if end + len(line) > jr.FILE_CAP:  # the tail goes, so it takes no room
                return Refused("too large")  # never grow past the cap load() accepts
            if end < size:
                os.ftruncate(fd, end)
                _log.warning("day journal: yarım kalan kayıt atıldı")
            stored = False
            try:
                if os.write(fd, line) == len(line):
                    os.fsync(fd)
                    stored = True
            finally:
                if not stored:
                    os.ftruncate(fd, end)  # no half line stays behind
            return None if stored else Refused("io")
        finally:
            jr._unlock(fd)
    finally:
        os.close(fd)


def _drop_old(folder, yesterday):
    """Best effort: the line is already durable, so a failure here never refuses; the next append tries again."""
    try:
        for name in os.listdir(folder):
            match = _FILE.fullmatch(name)
            if match and match[1] < yesterday:
                try:
                    os.unlink(os.path.join(folder, name))
                except OSError:
                    continue  # one held file must not keep the other old days
    except OSError:
        return


def load(folder, wall):
    """[(title, state, started ms, ended ms | None)], one per job of yesterday and today, or Refused.

    The rows fit day_summary.summarize_at. One doubtful line in either file refuses the whole read.
    A job is all its rows: the first start (when it is after the end, the last row's own), the first title that is not empty, the newest state
    and end.
    Newest is the line order inside one file. Between the files it is the later time, as a clock set back over
    midnight puts the newer row in the file read first; when the times do not tell, the later file wins.
    Job times can be whole seconds, so when today's file repeats yesterday's finish and then holds a line without an
    end, the job ran again and the line order decides, not the time.
    That time is the newest line's own: a job id can run again, and the first start would date the new run too early.
    One process writes (the service); two reads one after the other can differ by one line.
    """
    try:
        days = _days(wall)
        if days is None:
            return Refused("bad time")
        rows, repeated, again = {}, set(), set()
        with _LOCK:
            for day in days:
                lines = _read(_path(folder, day))
                if isinstance(lines, Refused):
                    return lines
                of_day = {}
                for line in lines:
                    got = _row(line)
                    if got is None:
                        return Refused("unreadable")
                    job_id, row = got
                    if row[3] is None:
                        if job_id in repeated:
                            again.add(job_id)
                    elif job_id in rows and rows[job_id][0][1::2] == row[1::2]:  # yesterday's state and end
                        repeated.add(job_id)
                    held = *row, row[2]
                    of_day[job_id] = _join(of_day.get(job_id, (held,))[0], held), _time(row)
                for job_id, (row, time) in of_day.items():
                    first, first_time = rows.get(job_id, (row, time))
                    older = row[1] != jr.UNKNOWN_OUTCOME and job_id not in again and time < first_time
                    rows[job_id] = _join(first, row, older), time
        return [(title, state, begun if ended is None or begun <= ended else own, ended)
                for (title, state, begun, ended, own), _ in rows.values()]
    except Exception:
        return Refused("io")


def _time(row):
    """The latest moment a row tells of; an end is newer than a start at the same moment."""
    return (row[2], 0) if row[3] is None else (row[3], 1)


def _join(first, row, older=False):
    """first and the row read after it as one row; older = row tells of an earlier state than first.

    A row is (title, state, first start, end, own start of the line that gave the state). An older row that began
    before first is the job's first start; so is an unknown_outcome one, which can come from either side.
    A clock set back can put the end before the first start: only load decides that, once all rows are joined.
    """
    last = first if older or first[1] == jr.UNKNOWN_OUTCOME else row  # unknown is final
    begun = min(first[2], row[2]) if older or row[1] == jr.UNKNOWN_OUTCOME else first[2]
    return first[0] or row[0], last[1], begun, last[3], last[4]


def _whole(fd):
    """The file's bytes, at most one more than the cap; raises OSError when it gives fewer than its size.

    One os.read may hand over less than was asked for, and the rest would then look like jobs that never were.
    """
    os.lseek(fd, 0, os.SEEK_SET)  # _lock moves the position
    left, parts = min(os.fstat(fd).st_size, jr.FILE_CAP + 1), []
    while left:
        part = os.read(fd, left)
        if not part:
            raise OSError("short read")
        parts.append(part)
        left -= len(part)
    return b"".join(parts)


def _read(path):
    """The lines of one day file ([] when absent), or Refused."""
    fd = jr._open_plain(path, os.O_RDONLY)
    if fd is None:
        return []
    if isinstance(fd, Refused):
        return fd
    try:
        jr._lock(fd)  # a reader without it could see a line half written
        try:
            raw = _whole(fd)
        finally:
            jr._unlock(fd)
    finally:
        os.close(fd)
    if len(raw) > jr.FILE_CAP:
        return Refused("too large")
    return raw.split(b"\n")[:-1]  # the last piece is empty, or a write that never finished


def _row(line):
    """(job id, summary row) of one stored line, or None when it is not exactly what append() writes."""
    try:
        value = json.loads(line.decode("ascii"), object_pairs_hook=jr._no_dupes)
    except (ValueError, RecursionError):
        return None  # NaN and Infinity parse to float, which no field accepts
    if type(value) is not dict or set(value) != _KEYS:
        return None
    title = value["kind"] if value["title"] == "" else value["title"]  # "" = screened; the rest must be a legal title
    job = jr.Job(value["id"], value["kind"], title, value["state"], None, False, value["started"], value["ended"])
    if jr._job_refusal(job):
        return None
    return job.id, (value["title"], job.state, job.started, job.ended)
