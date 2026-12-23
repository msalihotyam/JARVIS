# pyright: strict
"""Attention events from facts the app already has (E3EVENTS1, design decision C11).

Four sources, one function each: ended jobs (tier C), work runs that are blocked
or wait for a decision (B), the usage quota at its limit (B) and low free disk
space (tier attn_tiers.LOW_DISK_TIER). Money, security and a deadline within one
hour have no source in the app, so no event of that kind is ever made.

The tier comes only from attn_tiers.TABLE. Titles, step names and other
free text are never read, so a word like "urgent" in them changes nothing, and
no private text gets into an event. A missing, stale or malformed value makes a
Refusal, never an event: "not known" must not look like "fine" (None).

``Event.id`` is the key of the fact: the same fact gives the same id on every
call. raise_once() is the way to act on an event: it reserves the id first.

Nothing is sent or stored here: no I/O, no network, no clock read (``now`` is
integer epoch seconds). No Exception escapes; refusal texts are fixed ASCII and
never echo input. Not wired yet: E3RUN1 will be the caller.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, cast

from jarvis.attn_plan import ISTANBUL_OFFSET_S, MAX_TIME
from jarvis.attn_tiers import TABLE
from jarvis.job_registry import ENDED_STATES, KINDS, STATES, Job
from jarvis.work_ledger import RunState, WorkRun

# Not decided by Salih yet (S4 of build/reports/V2GAPE3.md): the map's proposal.
LOW_DISK_GB = 5.0  # 1e9-byte GB, as the free-disk reading
QUOTA_LIMIT_PCT = 95  # the limit line the board draws (board_view "limitPct")

MAX_ROWS = 10_000  # as job_registry.JOB_CAP
QUOTA_MAX_PCT = 200  # as face/board.py: a larger number is not a usage value
# The live conversation itself: Salih is there when these end.
QUIET_JOB_KINDS = frozenset({"speech", "dictation"})
_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")  # what attn_plan accepts

_JOB_EVENTS = {
    "done": "job_done",
    "failed": "job_failed",
    "stopped": "job_stopped",
    "unknown_outcome": "job_unknown_outcome",
}
_RUN_EVENTS = {
    RunState.BLOCKED_BUDGET: "run_blocked",
    RunState.NEEDS_INPUT: "run_decision",
    RunState.AWAITING_APPROVAL: "run_decision",
}
# The kinds made here, each with the tier of its row; a kind without a row fails at import.
TIER_OF = {kind: TABLE[kind].tier for kind in (
    *_JOB_EVENTS.values(), *_RUN_EVENTS.values(), "quota_limit", "low_disk")}

REASONS = {
    "bad_time": "time must be known and be epoch seconds in range",
    "bad_rows": "rows must be a list",
    "too_many": "too many rows",
    "bad_row": "row is not a record of the expected type",
    "bad_id": "record id has characters or a length that is not allowed",
    "bad_state": "record state is not known",
    "time_ahead": "fact is later than now",
    "no_number": "value is missing or not a number in range",
    "stale": "value is stale",
    "reset_passed": "quota reset time has passed, the value is old",
    "bad_event": "not an event of this module",
    "already_raised": "event was raised before",
    "claim_failed": "event could not be reserved, nothing was done",
    "not_raised": "action did not happen, the event may be raised again",
    "release_failed": "action did not happen, but the event stays reserved",
    "outcome_unknown": "nobody knows if the action happened, the event stays reserved",
    "internal": "events could not be computed",
}


@dataclass(frozen=True)
class Refusal:
    reason: str

    @property
    def message(self) -> str:
        return REASONS.get(self.reason, REASONS["internal"])


@dataclass(frozen=True)
class Event:
    """One fact worth telling; id, tier and at fit attn_plan.Alert."""
    id: str  # "<kind>:<key of the fact>"
    kind: str
    tier: str
    at: int


@dataclass(frozen=True)
class Refused:
    index: int  # position in the list the caller passed
    reason: str


@dataclass(frozen=True)
class Found:
    events: tuple[Event, ...]
    refused: tuple[Refused, ...]  # rows left out; the caller must show them


class Claims(Protocol):
    def claim(self, key: str) -> bool:
        """Reserve the key in one atomic step; False when it is taken already."""
        ...

    def release(self, key: str) -> object: ...


class _Refuse(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def job_events(jobs: object, now: object) -> Found | Refusal:
    """One C event per ended job (job_sources.Sources.jobs()); live voice jobs make none."""
    return _each(jobs, now, _job)


def run_events(runs: object, now: object) -> Found | Refusal:
    """One B event per work run that is blocked or waits for Salih's decision."""
    return _each(runs, now, _run)


def quota_event(usage_pct: object, reset_at: object, stale: object, now: object) -> Event | Refusal | None:
    """The quota is at its limit; the same id until the next reset. None = below the limit.

    The arguments are the board.Board fields of the same names.
    """
    try:
        now = _time(now)
        if stale is not False:
            raise _Refuse("stale")
        used = _number(usage_pct, QUOTA_MAX_PCT)
        if type(reset_at) is not datetime or reset_at.utcoffset() is None:
            raise _Refuse("bad_time")
        # nearest minute: a reset reported some seconds apart is the same reset
        reset = _time(int(reset_at.timestamp() + 30) // 60 * 60)
        if reset <= now:
            raise _Refuse("reset_passed")
        return _event("quota_limit", str(reset), now, now) if used >= QUOTA_LIMIT_PCT else None
    except _Refuse as stop:
        return Refusal(stop.reason)
    except Exception:  # hostile objects included
        return Refusal("internal")


def disk_event(free_disk_gb: object, now: object) -> Event | Refusal | None:
    """Free disk space is under LOW_DISK_GB; one id per Istanbul day. None = enough space."""
    try:
        now = _time(now)
        free = _number(free_disk_gb, 10**9)
        day = (now + ISTANBUL_OFFSET_S) // 86400
        return _event("low_disk", str(day), now, now) if free < LOW_DISK_GB else None
    except _Refuse as stop:
        return Refusal(stop.reason)
    except Exception:
        return Refusal("internal")


def raise_once(event: object, claims: Claims, act: Callable[[Event], object]) -> Event | Refusal:
    """Reserve event.id, then call act(event); at most one caller ever acts on an id.

    ``act`` returns True when it happened and False when it surely did not: only
    False gives the reservation back. After an exception or any other answer
    nobody knows, so the reservation stays.

    An Event does not say whether it is about Dora. ``act`` gets its words from
    attn_tiers.alert_for(event.kind, attn_tiers.dora_flag(what the caller knows)).
    """
    try:
        copy = _checked(event)
    except _Refuse as stop:
        return Refusal(stop.reason)
    except Exception:
        return Refusal("internal")
    try:
        got: object = claims.claim(copy.id)
    except Exception:
        return Refusal("claim_failed")
    if got is not True:
        return Refusal("already_raised" if got is False else "claim_failed")
    try:
        done = act(copy)
    except Exception:
        return Refusal("outcome_unknown")
    if done is True:
        return copy
    if done is not False:
        return Refusal("outcome_unknown")
    try:
        claims.release(copy.id)
    except Exception:
        return Refusal("release_failed")
    return Refusal("not_raised")


def _checked(raw: object) -> Event:
    if type(raw) is not Event:
        raise _Refuse("bad_event")
    # the annotations promise nothing at run time: read each field once, then check the copy
    eid, kind, tier, at = cast("tuple[object, ...]", (raw.id, raw.kind, raw.tier, raw.at))
    if type(kind) is not str or kind not in TIER_OF or type(tier) is not str or tier != TIER_OF[kind]:
        raise _Refuse("bad_event")
    if type(eid) is not str or not _ID.fullmatch(eid) or not eid.startswith(kind + ":"):
        raise _Refuse("bad_event")
    return Event(eid, kind, tier, _time(at))


def _time(value: object) -> int:
    if type(value) is not int or not 0 <= value <= MAX_TIME:
        raise _Refuse("bad_time")
    return value


def _number(value: object, top: int) -> int | float:
    if (type(value) is not int and type(value) is not float) or not 0 <= value <= top:  # NaN fails too
        raise _Refuse("no_number")
    return value


def _event(kind: str, key: str, at: int, now: int) -> Event:
    if at > now:
        raise _Refuse("time_ahead")
    eid = f"{kind}:{key}"
    if not _ID.fullmatch(eid):
        raise _Refuse("bad_id")
    return Event(eid, kind, TIER_OF[kind], at)


def _each(rows: object, now: object, make: Callable[[object, int], Event | None]) -> Found | Refusal:
    try:
        now = _time(now)
        if type(rows) is not list and type(rows) is not tuple:
            raise _Refuse("bad_rows")
        copy = list(cast("list[object]", rows))
        if len(copy) > MAX_ROWS:
            raise _Refuse("too_many")
        events: dict[str, Event] = {}  # the same fact twice is one event
        refused: list[Refused] = []
        for index, raw in enumerate(copy):
            try:
                event = make(raw, now)
            except _Refuse as stop:
                refused.append(Refused(index, stop.reason))
                continue
            except Exception:  # one hostile row never stops the others
                refused.append(Refused(index, "internal"))
                continue
            if event is not None:
                events[event.id] = event
        return Found(tuple(events.values()), tuple(refused))
    except _Refuse as stop:
        return Refusal(stop.reason)
    except Exception:
        return Refusal("internal")


def _job(raw: object, now: int) -> Event | None:
    if type(raw) is not Job:
        raise _Refuse("bad_row")
    jid, kind, state, ended = cast("tuple[object, ...]", (raw.id, raw.kind, raw.state, raw.ended))
    if type(state) is not str or state not in STATES or type(kind) is not str or kind not in KINDS:
        raise _Refuse("bad_state")
    if state not in ENDED_STATES or kind in QUIET_JOB_KINDS:
        return None
    if type(jid) is not str:
        raise _Refuse("bad_id")
    if type(ended) is not int:
        raise _Refuse("bad_time")
    # registry times are milliseconds
    return _event(_JOB_EVENTS[state], f"{jid}:{ended}", _time(ended // 1000), now)


def _run(raw: object, now: int) -> Event | None:
    if type(raw) is not WorkRun:
        raise _Refuse("bad_row")
    rid, state, since = cast("tuple[object, ...]", (raw.run_id, raw.state, raw.updated_at))
    if type(state) is not RunState:
        raise _Refuse("bad_state")
    if state not in _RUN_EVENTS:
        return None
    if type(rid) is not str:
        raise _Refuse("bad_id")
    if type(since) is not datetime or since.utcoffset() is None:
        raise _Refuse("bad_time")
    stamp = since.timestamp()
    # a run that waits again later is a new fact, so the time is part of the key
    return _event(_RUN_EVENTS[state], f"{rid}:{int(stamp * 1000)}", _time(int(stamp)), now)
