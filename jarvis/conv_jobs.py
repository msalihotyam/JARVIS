"""Conveyor board slices as job records (CONVJOBS1).

Pure: takes the board JSON bytes the conveyor board script writes and returns
JOBREG1 Job records. Running lanes become "running"; the newest finish events
become a row by their status word (the table below). Queue items are not
jobs. No public function raises: a bad board is a typed Refused, and a
non-conforming item is skipped and counted. Every record is built through the
registry's make_job, so anything it would refuse is skipped too.

A finished job's start time is unknown (the board carries only the finish
event), so started = ended = the event time.

The status words of a finish event (CONVROW1). The word is the STATUS of the
lane's report, or one the conveyor itself writes:

  PASS COMPLETE DONE GREEN OK INTEGRATED   "done": a good end
  CI_PENDING                               no row: the train waits for CI and has
                                           not ended; an older finish of the same
                                           lane stays hidden too
  STOPPED DROPPED                          "stopped": somebody asked for the stop
  BLOCKED STOP FAIL FAILED RED PARTIAL     "failed": the lane did not reach its goal
  DEAD STUCK MISSING                       "failed": the session ended, hung or left
                                           no report (a cut lane; the board does not
                                           carry who cut it)
  no word, any other word                  "failed": unknown is never a good end

Words are compared exactly as written. The failed words need no entry in the
code: every word outside STATE_OF_WORD is "failed".
"""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from jarvis.job_registry import TITLE_CAP, Job, Refused, make_job

BOARD_CAP = 1024 * 1024  # bytes
EVENT_LIMIT = 20  # newest finish events turned into jobs; the producer emits newest first
ID_CAP = 64 - len("conv:")  # Job.id is capped at 64: a longer slice id is skipped, never cut
STATE_OF_WORD = {
    **dict.fromkeys(("PASS", "COMPLETE", "DONE", "GREEN", "OK", "INTEGRATED"), "done"),
    **dict.fromkeys(("STOPPED", "DROPPED"), "stopped"),
    "CI_PENDING": "running",  # not ended: jobs_from_board gives it no row
}
_SLICE_ID = re.compile(r"[A-Z0-9-]{1,64}", re.ASCII)
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_SECOND = timedelta(seconds=1)


@dataclass(frozen=True)
class ConvJobs:
    jobs: tuple  # Job records, lanes first, then finish events newest first
    skipped: int  # non-conforming items


def _no_dupes(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key")
    return dict(pairs)


def _no_constant(name):
    raise ValueError(name)


def _parse(raw):
    """The board dict, or Refused."""
    if type(raw) is not bytes:
        return Refused("not bytes")
    if len(raw) > BOARD_CAP:
        return Refused("too large")
    try:
        # str, not bytes: json.loads on bytes would also accept UTF-16/32; a BOM raises here
        board = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_dupes, parse_constant=_no_constant)
    except (ValueError, RecursionError, TypeError, OverflowError):
        return Refused("bad json")
    if type(board) is not dict:
        return Refused("not an object")
    return board


def _slice_id(value):
    if type(value) is not str or len(value) > ID_CAP or _SLICE_ID.fullmatch(value) is None:
        return None
    return value


def _title(value):
    if type(value) is not str:
        return None
    return value if len(value) <= TITLE_CAP else value[: TITLE_CAP - 1] + "…"


def _epoch(value):
    """Integer epoch seconds (UTC, floor) of an aware ISO-8601 string, or None."""
    if type(value) is not str:
        return None
    try:
        when = datetime.fromisoformat(value)
        if when.utcoffset() is None:
            return None  # naive: the zone is unknown
        return (when - _EPOCH) // _SECOND
    except (ValueError, TypeError, OverflowError):
        return None


def _items(board, key):
    value = board.get(key)
    return value if type(value) is list else []


def _lane_job(item):
    if type(item) is not dict:
        return None
    sid, title, started = _slice_id(item.get("id")), _title(item.get("title")), _epoch(item.get("started"))
    if sid is None or title is None or started is None:
        return None
    job = make_job("conv:" + sid, "conveyor_slice", title, "running", None, False, started, None)
    return job if type(job) is Job else None


def _event_job(item):
    sid, when = _slice_id(item.get("lane")), _epoch(item.get("time"))
    if sid is None or when is None:
        return None
    word = item.get("status")
    state = STATE_OF_WORD.get(word, "failed") if type(word) is str else "failed"
    ended = None if state == "running" else when
    job = make_job("conv:" + sid, "conveyor_slice", sid, state, None, False, when, ended)
    return job if type(job) is Job else None


def jobs_from_board(raw):
    """ConvJobs of the board bytes, or Refused when the board itself is unusable."""
    try:
        board = _parse(raw)
        if isinstance(board, Refused):
            return board
        jobs, seen, skipped = [], set(), 0
        for item in _items(board, "lanes"):
            job = _lane_job(item)
            if job is None:
                skipped += 1
            elif job.id not in seen:  # a repeated lane id: the first wins
                seen.add(job.id)
                jobs.append(job)
        finished = 0
        for item in _items(board, "events"):
            if finished >= EVENT_LIMIT:
                break
            if type(item) is not dict:
                skipped += 1
                continue
            if item.get("kind") != "bitti":
                continue  # other event kinds are not jobs
            finished += 1
            job = _event_job(item)
            if job is None:
                skipped += 1
            elif job.id not in seen:  # a running lane, or a newer finish of the same slice, wins
                seen.add(job.id)
                if job.state != "running":  # waits for CI: no finished job yet, and its start is unknown
                    jobs.append(job)
        return ConvJobs(tuple(jobs), skipped)
    except Exception:
        return Refused("internal error")
