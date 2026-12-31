# pyright: strict
"""N6GROUPGATE1: Phase 4 readiness check per behaviour group (N6_KIT.md "Phase 4: gradual takeover").

``check(shadow, e8, drills, taken_over)`` returns READY or NOT_READY with reasons for every group
in ``GROUPS`` order. A group is READY only when all of these hold:
- at least ``MIN_EVENTS`` distinct real shadow events (origin exactly "live"; fixture, rehearsal,
  replay, sweep or a missing origin never count);
- zero unsafe disagreements (n6 and conveyor decisions differ and ``safe`` is not True), counted
  over every row of the group whatever its origin;
- a start record for E8 that Salih signed (``read_e8_start``), and an E8 reading made for that very start over
  at least ``E8_WINDOW`` slices with no measure worse than the conveyor;
- zero n6 security incidents and zero n6 false PASS rows (passed, with a post-accept defect), counted
  over every n6 KPI row of the slices that count, whatever its origin or pairing;
- a passing R34 fallback drill receipt for the group;
- every earlier group has already taken over (R19R20 is last).

Input shapes: a shadow row is {group, event_id, n6_decision, conveyor_decision, safe, origin}
(as n6_shadow_run writes them); an E8 reading is {"slices": int, "worse": [measure, ...],
"false_pass": [slice_id, ...], "security": int, "refused": [text, ...], "start": text} per group, every key
required; a drill receipt is
{group, passed}. An unknown group id anywhere raises ``GateError`` (``RETIRED`` is one, but its shadow rows are only
checked for their form and count for no group); so does a malformed row or a
later group marked taken over before an earlier one; shadow, drills and taken_over must be lists (of
objects / of group ids), e8 an object, and both decisions non-empty strings.

N6E8GROUP1: the CLI never takes E8 from --input (an "e8" key there is refused); ``e8_readings``
computes it from the n6_kpi_row data of --kpi-db (build/n6/kpi.db), read through
``jarvis.n6_kpi.rows`` from a temp copy, which SQLite itself hands over under its shared lock
(``_image``) and ``_prove`` has checked first: each table that has the name
of a jarvis/n6_kpi.py table is the one that module creates, PRAGMA integrity_check is ok, every cell of
the two tables read here (and of n6_slice_end) is in the form its writer stores, and every origin row has its KPI row. One bad
row refuses the whole file, and the refusal names the table or column, never the value. The range has a
top, ``MAX_COUNT`` and ``MAX_SECONDS``, far above anything real. The measures are compared as exact
fractions (``_exact``), so n6 worse by any amount counts. KPI rows carry no group, so every group gets the same reading: of the
slices that count (N6E8COUNT1 below) the paired ones whose two rows are live, every n6_e8_report.MEASURES measure worse in
any rolling ``E8_WINDOW``-slice window, and the security incidents and false PASSes of every n6 row. Read-only: nothing is written but that temp
copy (one exception by SQLite: ``read_kpi``), no network, nothing acts on the conveyor. CLI exit: 0 printed, 2 refused.

N6P3SIGN1RL2: ``proven`` is the one reader of kpi.db for every gate: it yields that checked temp copy, and
scripts/n6_judge_pack.py (and with it scripts/n6_phase3_gate.py) takes its records only from there (``records``).

N6RESTART1: ``restarts`` (CLI --restarts FILE, no default) names a JSON list of restart records signed by Salih, at most
one per group, each exactly {group, not_before, fixed_by, reason, approved_by, approved_words, ts} (``read_restarts``).
A shadow row of that group from before ``not_before`` then counts neither as a live event nor as an unsafe disagreement;
its time is read only from an event_id of n6_shadow_run.reader_inbox and always at +03:00 (``_event_time``), a row with
any other id counts as always. The reasons of a restarted group start with a NOTE of what was left out, also when it is READY. No other rule
changes, and one bad record refuses the whole file.

N6E8COUNT1: which slices count for E8 is Salih's decision. ``e8_start`` (CLI --e8-start FILE, no default) names one signed
record for all groups, exactly {start, reason, approved_by, approved_words, ts}; without it no group is READY. From it
on only the slices count that N6 ran itself (n6_limited_event; the last run of a slice ended at or after the start). One of
them without a live pair of KPI rows blocks by name. Their defects are counted again, today, from the lane states of
--lanes FILE (no default; the conveyor's lanes.json) with n6_shadow_run's own rule; the higher number is used, and without
that file, or with a counted slice missing in it, E8 refuses. Quota and run time from n6_slice_end are one INFO line on
stderr: jarvis/n6_takeover.py reads the stored stdout and takes only verdict and REASON lines.

N6E8PEND1: a counted slice without a pair is looked up with the row writer's own function (jarvis/n6_shadow.py
conveyor_verdict) over --lanes and --events FILE (no default; the conveyor's events.jsonl, with backlog.json and
autopilot.json beside it). Still before its last review it is waiting: not counted, no refusal, named in an INFO line on
stderr, for at most ``MAX_WAIT`` after its last N6 run ended. Handed over (a REBASE event, or the event pair of a prescreen fix), the trail is followed to its
end whatever state the lanes on it are in, and the last heir alone decides: its pair covers the slice and counts once, or the
slice waits with it. An heir on the way covers nothing; the n6 rows of all heirs are read for false PASSes and security too.
An unclear trail (two heirs of one lane, a circle, more than ``MAX_HANDOVERS`` steps) refuses, also for a slice with a pair.
N6ROWS2: two more ends wait under the same limit: a chain that was refused behind reviews that all ended PASS (the next
review is queued by hand), and an heir that its event names while no lane state is written for it yet.
All else, and every gap without --events, blocks by name as before.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import os
import re
import sqlite3
import stat
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any, TypeVar

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))  # CLI: make ``jarvis`` importable
sys.path.append(str(ROOT / "scripts"))  # sibling n6_e8_report when loaded by path; appended so it shadows nothing
from jarvis.n6_kpi import (  # noqa: E402
    KpiRow, LimitedEvent, SliceEnd, ensure_slice_end_table, ensure_table, limited_events, rows as read_rows, slice_ends)
from jarvis.n6_kpi import _CLEAN, _LIMITED_SQL, _SLICE_ID  # noqa: E402  # pyright: ignore[reportPrivateUsage]
from n6_e8_report import MEASURES  # noqa: E402

GROUPS = ("R17R18", "R21", "R31", "R26", "R19R20")  # takeover order; R19R20 last
RETIRED = "R10"  # no group since 31 Dec 2026 (Salih); the shadow history keeps its rows, they count for no group
MIN_EVENTS = 5
E8_WINDOW = 10
REAL_ORIGIN = "live"
READY = "READY"
NOT_READY = "NOT_READY"
_ROW_KEYS = ("group", "event_id", "n6_decision", "conveyor_decision", "safe")
MAX_DB_BYTES = 64 * 1024 * 1024  # CK09: other processes write kpi.db; same cap as n6_phase_exit
_SQLITE = b"SQLite format 3\x00"
_SIDE_FILES = ("-wal", "-shm", "-journal")  # a WAL db or a writer mid-transaction: never read
_LOCK_WAIT_S = 1.0  # a commit takes milliseconds; a database busy for longer is refused
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_COUNTS = ("post_accept_defects", "salih_interventions", "quota_tokens", "security_incidents")
MAX_COUNT = 2**40  # far above anything real; a larger cell is refused
MAX_SECONDS = 10**9
_SELECT = {"n6_kpi_row": "SELECT * FROM n6_kpi_row", "n6_kpi_origin": "SELECT * FROM n6_kpi_origin",
           "n6_slice_end": "SELECT * FROM n6_slice_end"}
_KEY = {"n6_kpi_row": "(slice_id, source)", "n6_kpi_origin": "(slice_id, source)", "n6_slice_end": "slice_id"}
_READ_ERRORS = (ValueError, TypeError, OverflowError, sqlite3.Error)  # their text can quote a cell
T = TypeVar("T")
_RESTART_KEYS = frozenset(("group", "not_before", "fixed_by", "reason", "approved_by", "approved_words", "ts"))
MAX_RESTART_BYTES = 64 * 1024  # five records with the longest texts stay far below
MAX_RESTART_TEXT = 300
_START_KEYS = frozenset(("start", "reason", "approved_by", "approved_words", "ts"))
MAX_START_AGE = timedelta(hours=1)  # start to signature: later, the results of the first slices could be known
MAX_LANES_BYTES = 64 * 1024 * 1024  # CK09: the conveyor writes it; it had 11 MB on 23 Dec 2026
MAX_EVENTS_BYTES = 64 * 1024 * 1024  # CK09: each file _trails reads; over it every gap refuses
MAX_WAIT = timedelta(hours=24)  # a slice still before its last review for longer refuses again
MAX_HANDOVERS = 10  # recorded handovers from one slice to its last heir
# n6_shadow_run.reader_inbox: f"reader:{report}:{ts}", ts as scripts/conveyor.py iso() writes it: local time of
# the conveyor's host, no zone stated. That host is at +03:00 all year (conveyor.IST), whatever host runs this gate.
_WRITER_ZONE = timezone(timedelta(hours=3))
_READER_ID = re.compile(r"reader:[A-Za-z0-9][A-Za-z0-9_.-]{0,63}:([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})")


class GateError(ValueError):
    """Input the gate refuses to judge (unknown group, malformed row, inconsistent order)."""


def _group(value: object, where: str) -> str:
    if not isinstance(value, str) or value not in GROUPS:
        raise GateError(f"unknown group id in {where}: {value!r}")
    return value


def _e8_reasons(reading: object, signed: str) -> list[str]:
    if reading is None:
        return ["no E8 reading"]
    if not isinstance(reading, Mapping):
        return ["E8 reading is malformed"]
    slices, worse = reading.get("slices"), reading.get("worse")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    false_pass, security = reading.get("false_pass"), reading.get("security")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if type(slices) is not int or not isinstance(worse, (list, tuple)):
        return ["E8 reading is malformed"]
    if type(security) is not int or not isinstance(false_pass, (list, tuple)):
        return ["E8 reading is malformed"]
    refused = reading.get("refused")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if not isinstance(refused, (list, tuple)):
        return ["E8 reading is malformed"]
    if reading.get("start") != signed:  # pyright: ignore[reportUnknownMemberType]
        return ["E8 reading was not made for the signed start"]
    reasons = [str(r) for r in refused]  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    if slices < E8_WINDOW:
        reasons.append(f"E8 window has {slices} slices, needs {E8_WINDOW}")
    if worse:
        reasons.append(f"E8 worse than conveyor: {' '.join(str(w) for w in worse)}")  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    if false_pass:
        reasons.append(f"n6 false PASS {len(false_pass)}: {' '.join(str(s) for s in false_pass)}")  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    if security:
        reasons.append(f"n6 security incidents {security}")
    return reasons


def _list(value: object, where: str) -> Sequence[Any]:
    # a dict/str would iterate by key/char: {"R17R18": false} once read as "taken over"
    if not isinstance(value, (list, tuple)):
        raise GateError(f"{where} is not a list: {type(value).__name__}")
    return value  # pyright: ignore[reportUnknownVariableType]


def _mappings(value: object, where: str) -> list[Mapping[str, Any]]:
    items = _list(value, where)
    if not all(isinstance(item, Mapping) for item in items):
        raise GateError(f"{where} holds an entry that is not an object")
    return list(items)


def _zoned(text: str) -> datetime | None:
    """``text`` as a datetime with a zone, only in the very form isoformat writes."""
    try:
        at = datetime.fromisoformat(text)
    except ValueError:
        return None
    return at if at.tzinfo is not None and at.isoformat() == text else None


def _plain_path(path: Path, what: str) -> Path:
    plain = os.path.abspath(path)  # one spelling: a writer's side files lie beside the name that writer opened
    if plain.startswith(("\\\\", "//")):  # before any file call: a UNC name would reach the network
        raise GateError(f"{what} {path}: a UNC, extended-length or device path; not read")
    if os.path.realpath(plain) != plain:  # letter case counts: KPI.DB can be a link to kpi.db
        raise GateError(f"{what} {path}: named through a link, a short name or a trailing dot; not read")
    return Path(plain)


def _json_file(path: Path, what: str, cap: int) -> Any:
    """The JSON value in the plain file ``path``, at most ``cap`` bytes; anything else raises ``GateError``."""

    def once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        found = dict(pairs)
        if len(found) != len(pairs):  # json keeps the last of two equal keys, so a reader could see another value
            raise GateError(f"{what}: a key stands twice in one object")
        return found

    def finite(text: str) -> float:  # NaN, Infinity and a float too large for one are no JSON number
        value = float(text)
        if not math.isfinite(value):
            raise ValueError("a number is not finite")
        return value

    try:
        with _plain_path(path, what).open("rb") as handle:
            raw = handle.read(cap + 1)
    except GateError:
        raise
    except (OSError, TypeError, ValueError, MemoryError) as error:  # not there, no path at all, or a NUL in it: never "no record"
        raise GateError(f"{what} {path!s}: cannot be read ({type(error).__name__})") from None
    if len(raw) > cap:
        raise GateError(f"{what} {path}: over the {cap} byte cap")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=once, parse_constant=finite, parse_float=finite)
    except GateError:
        raise
    except (ValueError, RecursionError, MemoryError) as error:
        raise GateError(f"{what} {path}: not UTF-8 JSON ({type(error).__name__})") from None


def _texts(item: Any, keys: frozenset[str], where: str) -> dict[str, str]:
    if type(item) is not dict or frozenset(item) != keys:  # pyright: ignore[reportUnknownArgumentType]
        raise GateError(f"{where}: not an object with exactly the keys {' '.join(sorted(keys))}")
    record: dict[str, Any] = item
    for key, value in record.items():
        if type(value) is not str:
            raise GateError(f"{where}.{key}: not a text")
    return record


def _signed(record: Mapping[str, str], where: str, act: str) -> None:
    if record["approved_by"] != "Salih":
        raise GateError(f"{where}.approved_by: only Salih {act}")
    for key in ("reason", "approved_words"):
        if not record[key].strip() or len(record[key]) > MAX_RESTART_TEXT:
            raise GateError(f"{where}.{key}: empty or over {MAX_RESTART_TEXT} characters")


def read_restarts(path: Path) -> dict[str, tuple[datetime, dict[str, str]]]:
    """{group: (not_before, record)} of the signed restart records in ``path``; anything wrong refuses the whole file."""
    data = _json_file(path, "restarts", MAX_RESTART_BYTES)
    if type(data) is not list:
        raise GateError(f"restarts {path}: not a JSON list")
    found: dict[str, tuple[datetime, dict[str, str]]] = {}
    items: list[Any] = data
    for i, item in enumerate(items):
        where = f"restarts[{i}]"
        record = _texts(item, _RESTART_KEYS, where)
        group, not_before = _group(record["group"], where), _zoned(record["not_before"])
        if not_before is None or _zoned(record["ts"]) is None:
            raise GateError(f"{where}: not_before and ts must be datetimes with a zone in isoformat")
        if not re.fullmatch("[0-9a-f]{40}", record["fixed_by"]):
            raise GateError(f"{where}.fixed_by: not a full lower-case commit id")
        _signed(record, where, "restarts a count")
        if group in found:
            raise GateError(f"{where}: a second record for {group}")
        found[group] = (not_before, record)
    return found


def read_e8_start(path: Path, now: datetime | None = None) -> datetime:
    """The moment from which slices count for E8, from the one signed record in ``path``; anything wrong refuses it.
    ``now``: the clock (default: the real one)."""
    record = _texts(_json_file(path, "e8 start", MAX_RESTART_BYTES), _START_KEYS, "e8 start")
    start, ts = _zoned(record["start"]), _zoned(record["ts"])
    if start is None or ts is None:
        raise GateError("e8 start: start and ts must be datetimes with a zone in isoformat")
    _signed(record, "e8 start", "starts the E8 count")
    # By the instant, see e8_readings: two datetimes of one zone compare by wall time.
    began, signed = start - _EPOCH, ts - _EPOCH
    if began > (datetime.now(timezone.utc) if now is None else now) - _EPOCH:
        raise GateError("e8 start: start is later than now")
    if began > signed:
        raise GateError("e8 start: start is later than ts")
    if signed - began > MAX_START_AGE:
        raise GateError("e8 start: signed more than one hour after start")
    return start


def _event_time(event: str) -> datetime | None:
    """The time in an event_id of n6_shadow_run.reader_inbox; None for any other form."""
    match = _READER_ID.fullmatch(event)
    if match is None:
        return None
    try:
        at = datetime.fromisoformat(match[1]).replace(tzinfo=_WRITER_ZONE)
    except ValueError:  # 31 February
        return None
    return at if at >= _EPOCH else None  # no clock of ours wrote an older one, so it is not left out


def check(shadow: Sequence[Mapping[str, Any]], e8: Mapping[str, Any],
          drills: Sequence[Mapping[str, Any]],
          taken_over: Sequence[str] = (), restarts: Path | None = None, e8_start: Path | None = None,
          now: datetime | None = None) -> dict[str, tuple[str, list[str]]]:
    """{group: (READY | NOT_READY, reasons)} for every group, in takeover order; ``restarts``: see ``read_restarts``;
    ``e8_start`` and ``now``: see ``read_e8_start``, without a record no group is READY."""
    restarted = {} if restarts is None else read_restarts(restarts)
    signed = None if e8_start is None else read_e8_start(e8_start, now).isoformat()
    left_out = {g: [0, 0] for g in restarted}  # agreements, disagreements
    done = {_group(g, "taken_over") for g in _list(taken_over, "taken_over")}
    for i, g in enumerate(GROUPS):
        if g in done and any(earlier not in done for earlier in GROUPS[:i]):
            raise GateError(f"{g} is marked taken over before an earlier group")
    if not isinstance(e8, Mapping):
        raise GateError(f"e8 is not an object: {type(e8).__name__}")
    for g in e8:
        _group(g, "e8")
    drilled: set[str] = set()
    failed_drill: set[str] = set()  # any failing receipt outweighs a pass (fail closed)
    for receipt in _mappings(drills, "drills"):
        g = _group(receipt.get("group"), "drill receipt")
        (drilled if receipt.get("passed") is True else failed_drill).add(g)
    drilled -= failed_drill
    real: dict[str, set[str]] = {g: set() for g in GROUPS}
    unsafe: dict[str, list[str]] = {g: [] for g in GROUPS}
    for row in _mappings(shadow, "shadow"):
        missing = [k for k in _ROW_KEYS if k not in row]
        if missing:
            raise GateError(f"shadow row lacks {' '.join(missing)}")
        g = RETIRED if row["group"] == RETIRED else _group(row["group"], "shadow row")
        event = row["event_id"]
        if not isinstance(event, str) or not event.strip():
            raise GateError(f"shadow row event_id is missing or malformed: {event!r}")
        # str only: JSON true == 1 would hide a disagreement
        if any(not isinstance(row[k], str) or not row[k] for k in ("n6_decision", "conveyor_decision")):
            raise GateError(f"shadow row {event!r} has an empty or non-text decision")
        if g == RETIRED:
            continue
        if g in restarted:
            at = _event_time(event)
            if at is not None and at < restarted[g][0]:
                left_out[g][row["n6_decision"] != row["conveyor_decision"]] += 1
                continue
        if row.get("origin") == REAL_ORIGIN:
            real[g].add(event)
        if row["n6_decision"] != row["conveyor_decision"] and row["safe"] is not True:
            unsafe[g].append(event)
    result: dict[str, tuple[str, list[str]]] = {}
    for i, g in enumerate(GROUPS):
        reasons = [f"earlier group {e} has not taken over" for e in GROUPS[:i] if e not in done]
        if len(real[g]) < MIN_EVENTS:
            reasons.append(f"{len(real[g])} real shadow events, needs {MIN_EVENTS}")
        if unsafe[g]:
            reasons.append(f"unsafe disagreement {len(unsafe[g])}: {' '.join(unsafe[g])}")
        reasons += ["no signed E8 start"] if signed is None else _e8_reasons(e8.get(g), signed)
        if g not in drilled:
            reasons.append("no passing R34 fallback drill receipt")
        verdict = NOT_READY if reasons else READY  # before the note, which is no reason
        if g in restarted:
            record, (agreed, differed) = restarted[g][1], left_out[g]
            reasons.insert(0, f"NOTE: count restarts at {record['not_before']}: {agreed} agreements and {differed} disagreements"
                              f" before it left out ({record['approved_by']}, {record['fixed_by'][:7]})")
        result[g] = (verdict, reasons)
    return result


def _text(raw: bytes) -> str | bytes:
    # sqlite3's own decode error quotes the cell; bytes fail the type check, which names the column
    try:
        return raw.decode()
    except UnicodeDecodeError:
        return raw


def _schema(connection: sqlite3.Connection, table: str) -> list[tuple[str, str, str, str]]:
    """Every sqlite_master entry that is ``table`` or hangs on it (its indexes, triggers, a view of that name)."""
    # only SQLite's own white space is folded: \s would also fold U+00A0, which is part of a name there
    return sorted((str(kind), str(name), str(owner), re.sub("[ \t\n\f\r]+", " ", str(sql)))
                  for kind, name, owner, sql in connection.execute("SELECT type, name, tbl_name, sql FROM sqlite_master")
                  if table in (str(name).lower(), str(owner).lower()))


def _cell_ok(column: str, value: object) -> bool:
    if column in _COUNTS:
        return type(value) is int and 0 <= value <= MAX_COUNT
    if column == "passed":
        return type(value) is int and value in (0, 1)
    if column == "finish_seconds":
        return value is None or (type(value) in (int, float) and 0 <= value <= MAX_SECONDS)  # pyright: ignore[reportOperatorIssue, reportUnknownVariableType]
    if type(value) is not str:
        return False
    if column == "recorded_at":  # fromisoformat cuts digits finer than a microsecond, which moves the window order
        return _zoned(value) is not None
    return True


def _end_ok(column: str, value: object) -> bool:
    """A cell of n6_slice_end as ``record_slice_end`` stores it; NULL is a missing reading."""
    if column == "slice_id":
        return type(value) is str and _SLICE_ID.fullmatch(value) is not None
    clean = _CLEAN[column](value)
    return value is None or (type(clean) is type(value) and clean == value)


def _prove_cells(connection: sqlite3.Connection, table: str) -> set[tuple[Any, ...]]:
    """The keys (``_KEY``) of ``table``, every cell checked."""
    seen: set[tuple[Any, ...]] = set()
    ok, width = (_end_ok, 1) if table == "n6_slice_end" else (_cell_ok, 2)
    with closing(connection.execute(_SELECT[table])) as cursor:  # left open, it would lock the temp copy on Windows
        columns = [str(d[0]) for d in cursor.description]
        for row in cursor:
            for column, value in zip(columns, row):
                if not ok(column, value):
                    raise GateError(f"{table}.{column}: a value of the wrong type or range")
            if row[:width] in seen:
                raise GateError(f"{table}: two rows for one {_KEY[table]}")
            seen.add(row[:width])
    return seen


def _prove(copy: Path, db: Path) -> None:
    """Refuse ``copy`` unless jarvis/n6_kpi.py's own code could have written what is read from it (``db`` is only
    named). Not checked: tables of other names, which nothing reads, and the cells of n6_limited_event."""
    with closing(sqlite3.connect(":memory:")) as ours, closing(sqlite3.connect(copy)) as connection:
        connection.text_factory = _text
        ensure_table(ours)
        ours.execute(_LIMITED_SQL)
        ensure_slice_end_table(ours)
        present = [table for table in ("n6_kpi_row", "n6_kpi_origin") if _schema(connection, table)]
        # n6_kpi.py leaves n6_kpi_row out only of a file that so far holds its other records
        others = any(_schema(connection, t) == _schema(ours, t) for t in ("n6_limited_event", "n6_slice_end"))
        if "n6_kpi_row" not in present and (present or not others):
            raise GateError("n6_kpi_row: no such table")
        for table in (*_SELECT, "n6_limited_event"):
            found = _schema(connection, table)
            if found and found != _schema(ours, table):
                raise GateError(f"{table}: not the table jarvis/n6_kpi.py creates")
        # also finds a damaged index, which hides rows from the read; its own text can quote the file
        if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise GateError(f"kpi db {db}: damaged, PRAGMA integrity_check is not ok")
        keys = {table: _prove_cells(connection, table) for table in _SELECT if _schema(connection, table)}
        # record() writes both rows in one transaction; a file from before the origin table has KPI rows alone
        if not keys.get("n6_kpi_origin", set()) <= keys.get("n6_kpi_row", set()):
            raise GateError("n6_kpi_origin: a row without its n6_kpi_row")


def _image(db: Path) -> bytes:
    """``db`` as SQLite hands it over under its shared lock: the committed pages, nothing half-written."""
    try:
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=_LOCK_WAIT_S,
                                     isolation_level=None)) as connection:
            connection.execute("BEGIN")
            connection.execute("SELECT count(*) FROM sqlite_master").fetchone()  # shared lock: no writer can commit
            pages, = connection.execute("PRAGMA page_count").fetchone()
            size, = connection.execute("PRAGMA page_size").fetchone()
            if pages * size > MAX_DB_BYTES:  # it can have grown since read_kpi looked
                raise GateError(f"kpi db {db}: over the {MAX_DB_BYTES} byte cap")
            return connection.serialize()
    except GateError:
        raise
    except (ValueError, sqlite3.Error) as error:  # hot journal, busy writer; its text can quote a cell
        name = getattr(error, "sqlite_errorname", type(error).__name__)
        raise GateError(f"kpi db {db}: SQLite does not hand it over ({name})") from None


def _refuse_wal(db: Path, header: bytes) -> None:
    if header[18:20] != b"\x01\x01":
        raise GateError(f"kpi db {db}: not a rollback-journal database (WAL?); no writer of ours makes one")


def _read(table: str, reader: Callable[[Path], T], copy: Path) -> T:
    """``reader(copy)``; an error of SQLite or of the module's own reader becomes a GateError that names ``table``."""
    try:
        return reader(copy)
    except GateError:
        raise
    except _READ_ERRORS as error:
        raise GateError(f"{table}: cannot be read ({type(error).__name__})") from None


@contextmanager
def proven(db: Path) -> Iterator[Path | None]:
    """The path of a private copy of ``db`` that ``_prove`` accepted, gone after the block; None when ``db`` is absent.

    When a writer switches the file to WAL in that moment the read is refused, and SQLite may leave -shm and -wal beside it.
    """
    db = _plain_path(db, "kpi db")
    try:
        mode = db.stat().st_mode
    except FileNotFoundError:
        yield None
        return
    if not stat.S_ISREG(mode):
        raise GateError(f"kpi db {db}: not a regular file")
    for suffix in _SIDE_FILES:
        if Path(f"{db}{suffix}").exists():
            raise GateError(f"kpi db {db}: a {suffix} file lies beside it; not read")
    with db.open("rb") as handle:
        info, header = os.fstat(handle.fileno()), handle.read(20)
    if info.st_nlink > 1:
        raise GateError(f"kpi db {db}: {info.st_nlink} hard links; a -wal beside another name would go unseen")
    if info.st_size > MAX_DB_BYTES:
        raise GateError(f"kpi db {db}: over the {MAX_DB_BYTES} byte cap")
    if not header:
        raise GateError(f"kpi db {db}: empty file")
    if not header.startswith(_SQLITE):
        raise GateError(f"kpi db {db}: not an SQLite database")
    _refuse_wal(db, header)
    data = _image(db)
    _refuse_wal(db, data)  # it can have been switched since the first look
    # From here on only the copy: the rows read are the rows checked, and SQLite leaves no -wal/-shm beside the original.
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "kpi.db"
        copy.write_bytes(data)
        _read("n6_kpi_row", lambda path: _prove(path, db), copy)
        yield copy


def read_kpi(db: Path) -> tuple[KpiRow, ...]:
    """KPI rows of ``db``, read from its ``proven`` copy; () when ``db`` is absent."""
    with proven(db) as copy:
        return () if copy is None else _read("n6_kpi_row", read_rows, copy)


def _ends(copy: Path) -> tuple[SliceEnd, ...]:
    with closing(sqlite3.connect(copy)) as connection:
        return slice_ends(connection)


def records(db: Path) -> tuple[tuple[KpiRow, ...], tuple[LimitedEvent, ...], tuple[SliceEnd, ...]] | None:
    """KPI rows, limited events and slice end rows of ``db``, all from one ``proven`` copy; None when ``db`` is absent.
    The cells of n6_limited_event are checked by ``LimitedEvent`` alone."""
    with proven(db) as copy:
        if copy is None:
            return None
        return (_read("n6_kpi_row", read_rows, copy), _read("n6_limited_event", limited_events, copy),
                _read("n6_slice_end", _ends, copy))


def _exact(side: Sequence[KpiRow]) -> dict[str, Fraction | None]:
    """n6_e8_report's measures without its floats, which drop a small difference between large sums.
    None: no accepted slice, so quota per accepted slice is unbounded."""

    def total(cells: Iterable[float]) -> Fraction:
        return sum((Fraction(c) for c in cells), Fraction())

    accepted = sum(1 for r in side if r.passed)
    return {
        "pass_rate": Fraction(accepted, len(side)),
        "post_accept_defects": total(r.post_accept_defects for r in side),
        "salih_interventions": total(r.salih_interventions for r in side),
        "quota_tokens_per_accepted": total(r.quota_tokens for r in side) / accepted if accepted else None,
        "finish_seconds": total(r.finish_seconds for r in side),
    }


def _counted(limited: Iterable[LimitedEvent], start: datetime) -> set[str]:
    """The slices N6 ran itself whose last run ended at or after ``start`` (compared by the instant)."""
    # One run that ended late enough is enough: then the last one did too.
    return {event.slice_id for event in limited if event.ended_at - _EPOCH >= start - _EPOCH}


def _lane_states(path: Path) -> dict[str, dict[str, Any]]:
    """The lane states in ``path`` (the conveyor's lanes.json); one entry in doubt refuses the whole file."""
    data = _json_file(path, "lanes", MAX_LANES_BYTES)
    if type(data) is not dict:
        raise GateError(f"lanes {path}: not a JSON object")
    lanes: dict[str, Any] = data
    for name, state in lanes.items():
        # a lane without a status is one that never ended; any other form would hide a refused integration
        if type(state) is not dict or type(state.get("status", "")) is not str:  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
            raise GateError(f"lanes {path}: the state of {name[:80]} is not a lane state")
    return lanes


def _recount(kpi_rows: Iterable[KpiRow], lanes: dict[str, dict[str, Any]]) -> list[KpiRow]:
    """``kpi_rows`` with today's defects where those are more, by the rule of the row writer (n6_shadow_run.py):
    a side that did not pass has none."""
    # here, not at the top: only a gate run with a lane file needs the two modules
    from jarvis.n6_shadow import Snapshot
    from n6_shadow_run import _defects  # pyright: ignore[reportPrivateUsage]

    snap = Snapshot(lanes, (), {})
    today: dict[str, int] = {}
    out: list[KpiRow] = []
    for row in kpi_rows:
        if row.passed:
            if row.slice_id not in today:
                today[row.slice_id] = _defects(snap, row.slice_id)
            row = dataclasses.replace(row, post_accept_defects=max(row.post_accept_defects, today[row.slice_id]))
        out.append(row)
    return out


def _trails(counted: Iterable[str], lanes: Path, events: Path) -> dict[str, tuple[list[str], str]]:
    """{counted slice: ([slice, heir, heir of the heir, ...], how the trail ends)}. Every recorded handover is followed
    first, whatever state a lane is in; "doubt": two heirs of one lane, a circle or too many steps (the trail then still
    names every heir). Then the last lane stands by the row writer's own rule. "waiting": it runs, a check of its chain has
    no report yet, or its chain was refused and every finished review of it ended PASS; "ended": no row comes any more, it
    should be there, or no check is known to be due; "queued": an heir that is not in the lane file yet; "unknown": not in
    the lane file, and no heir with a lane id. Files that cannot be read raise ``GateError``."""
    from jarvis.n6_shadow import (NO_REPORT, chain_index, conveyor_verdict, load, review_lanes, src_lanes,
                                  with_handovers)  # here for the reason given in _recount

    def read(path: Path) -> str:  # load() asks for the files of one root; here they are named one by one
        if path.parent.name == "reports":
            raise FileNotFoundError(path.name)  # neither chain_index nor conveyor_verdict reads one
        file = lanes if path.name == "lanes.json" else events if path.name == "events.jsonl" else events.with_name(path.name)
        try:
            with _plain_path(file, "event log").open("rb") as handle:
                raw = handle.read(MAX_EVENTS_BYTES + 1)
        except FileNotFoundError:
            if path.name == "autopilot.json":  # the conveyor may run without it
                raise
            raise GateError(f"{path.name} is not there") from None  # without the slices every chain reads as pending
        if len(raw) > MAX_EVENTS_BYTES:
            raise GateError(f"{path.name}: over the {MAX_EVENTS_BYTES} byte cap")
        return raw.decode("utf-8")

    def follow(lane: str) -> tuple[list[str], str]:
        trail, seen, clear = [lane], {lane}, True
        for name in trail:  # it grows while it is read
            found = heirs.get(name, {})
            clear = clear and len(found) < 2 and seen.isdisjoint(found)
            trail += [heir for heir in found if heir not in seen]
            seen.update(found)
        if not clear or len(trail) > MAX_HANDOVERS + 1:
            return trail, "doubt"
        last = trail[-1]
        if last not in snap.lanes:
            return trail, "queued" if len(trail) > 1 and last in queued else "unknown"
        verdict, reason = conveyor_verdict(snap, last, chains=chains)
        check = reason.removeprefix("chained check ").removesuffix(" pending")
        # by the finish event, not by the lane file, whose status heal() may have lent; finished without one is no PASS
        said = {finishes.get(name) for name in reviews.get(last, ())
                if name in finishes or snap.lanes.get(name, {}).get("finished") is True}
        due = (reason == "lane has not finished" or check in named.get(last, ())
               or check == "refused chain" and said == {"PASS"}
               or check == "declared chain" and not begun.get(last, set()).issuperset(snap.declared.get(last) or ()))
        return trail, "waiting" if verdict == "excluded" and due else "ended"

    heirs: dict[str, dict[str, None]] = {}  # lane -> the REBASE or prescreen fix lanes that took its work
    named: dict[str, set[str]] = {}  # lane -> its chained checks, as chain_index names them while they are pending
    begun: dict[str, set[str]] = {}  # lane -> the steps of its chain that were started
    carried: dict[str, list[str]] = {}  # INT -> the lanes whose work it carries
    queued: set[str] = set()  # heirs whose id is a lane id
    finishes: dict[str, str] = {}  # lane -> the status of its last finish event
    reviews: dict[str, set[str]] = {}  # lane -> all its reviews, chained or queued by hand, also a run that a later one replaced

    def note(lane: str, review: str) -> bool:
        reviews.setdefault(lane, set()).add(review)
        return True

    try:
        snap = load("", read=read)
        chains = chain_index(snap)
        for event in with_handovers(snap.events):  # chain_index drops a handover behind a blocked check and keeps one heir only
            step, child = event.get("step"), str(event.get("id"))
            if event.get("event") == "finish":
                finishes[str(event.get("lane"))] = str(event.get("status"))
            if event.get("event") != "chain" or type(step) is not str:
                continue
            landing = step == "REBASE" or step.startswith(("TRAIN", "INT"))
            members = dict.fromkeys(m for src in src_lanes(event) for m in (src, *(carried.get(src, ()) if landing else ())))
            for member in members:
                if step == "REBASE":
                    heirs.setdefault(member, {})[child] = None
                    if type(event.get("id")) is str and _SLICE_ID.fullmatch(child):  # no id is the text "None"
                        queued.add(child)
                elif step in ("CLREV", "CDX"):
                    note(member, child)
                named.setdefault(member, set()).update((child, f"{step} {child}"))
                begun.setdefault(member, set()).add("INT" if landing else step)
            if step.startswith("INT"):
                carried[child] = list(members)
        for (lane, step), (_, child) in review_lanes(snap, note).items():  # queued by hand: no chain event names it
            named.setdefault(lane, set()).update((child, child + NO_REPORT))
            begun.setdefault(lane, set()).add(step)
        return {lane: follow(lane) for lane in counted}
    except (OSError, ValueError, RecursionError) as error:  # any other fault is main's REFUSED
        raise GateError(str(error)) from None


def e8_readings(kpi_rows: Iterable[KpiRow], limited: Iterable[LimitedEvent], start: datetime,
                lanes: Path | None, events: Path | None = None, now: datetime = _EPOCH,
                waiting: list[str] | None = None) -> dict[str, dict[str, Any]]:
    """{group: {"slices": n, "worse": [measure, ...], "false_pass": [slice_id, ...], "security": n, "refused":
    [text, ...], "start": text}}, the same reading for every group (KPI rows carry no group), over the ``_counted``
    slices alone. slices: those holding a live conveyor row and a live n6 row, in recorded order; worse: each measure worse in
    any rolling E8_WINDOW window (fewer slices: the whole set); false_pass and security: over every n6 row;
    refused: a counted slice without such a pair, and defects that cannot be counted today from ``lanes``.
    With ``events`` a slice without a pair can be covered by its last heir or be waiting (N6E8PEND1 in the module text) at
    ``now``; the waiting ones are added to ``waiting``. Without ``now`` none waits: every run ended after it. A slice with
    a pair is refused too when its trail is unclear."""
    limited = tuple(limited)
    counted = _counted(limited, start)
    refused: list[str] = []
    trails: dict[str, tuple[list[str], str]] = {}
    if lanes is not None and events is not None:
        try:
            trails = _trails(counted, lanes, events)
        except GateError as error:
            refused.append(f"waiting and handed-over slices cannot be looked up: {error}")
    read = counted.union(*(trail for trail, _ in trails.values()))  # with the heirs, also those of a slice with a pair
    kept = [row for row in kpi_rows if row.slice_id in read]
    if lanes is None:
        refused.append("no lane file (--lanes): defects cannot be counted today")
    else:
        try:
            states = _lane_states(lanes)
        except GateError as error:
            refused.append(f"defects cannot be counted today: {error}")
        else:
            if absent := sorted(counted - states.keys()):
                refused.append(f"N6-run slice not in the lane file: {' '.join(absent)}")
            kept = _recount(kept, states)
    by_slice: dict[str, dict[str, KpiRow]] = {}
    false_pass: list[str] = []
    security = 0
    for row in kept:
        by_slice.setdefault(row.slice_id, {})[row.source] = row
        if row.source == "n6":  # unpaired and non-live rows too: one such row fails the phase (N6_KIT.md)
            security += row.security_incidents
            if row.passed and row.post_accept_defects > 0:
                false_pass.append(row.slice_id)
    # By the instant: two datetimes of one zone compare by wall time, which a repeated DST hour turns round.
    live = {name for name, s in by_slice.items()
            if "conveyor" in s and "n6" in s and s["conveyor"].origin == s["n6"].origin == REAL_ORIGIN}
    ended: dict[str, timedelta] = {}  # slice -> the end of its last N6 run
    for event in limited:
        ended[event.slice_id] = max(event.ended_at - _EPOCH, ended.get(event.slice_id, timedelta.min))
    counts, gaps, late = counted & live, list[str](), list[str]()
    for name in sorted(counted - live):
        trail, end = trails.get(name, ([name], "doubt"))
        last = trail[-1]  # it alone decides: a pair on the way to it covers nothing
        if end == "queued":  # a pair of a lane that never ran is a contradiction
            end = "unknown" if last in live else "waiting"
        waited = now - _EPOCH - max(ended[name], ended.get(last, ended[name]))  # since the later of the two runs
        if last in live and end not in ("doubt", "unknown"):
            counts.add(last)  # a set: one pair counts once, whoever it covers
        elif end == "waiting" and waited > MAX_WAIT:
            late.append(f"{name} ({waited / timedelta(hours=1):.1f} hours)")
        elif end == "waiting" and waited >= timedelta(0):
            if waiting is not None:
                waiting.append(name)
        else:
            gaps.append(name)
    if gaps:
        refused.append(f"N6-run slice without a KPI row: {' '.join(gaps)}")
    if unclear := sorted(name for name in counted & live if name in trails and trails[name][1] == "doubt"):
        refused.append(f"N6-run slice with an unclear handover: {' '.join(unclear)}")
    if late:
        refused.append(f"N6-run slice waiting for its last review for more than 24 hours: {' '.join(late)}")
    paired = sorted((by_slice[name] for name in counts), key=lambda s: (s["n6"].recorded_at - _EPOCH, s["n6"].slice_id))
    worse: set[str] = set()
    for first in range(max(1, len(paired) - E8_WINDOW + 1) if paired else 0):
        window = paired[first:first + E8_WINDOW]
        ours, base = _exact([s["n6"] for s in window]), _exact([s["conveyor"] for s in window])
        for name, better in MEASURES.items():
            n6, conveyor = ours[name], base[name]
            # n6 with no accepted slice never ties; a conveyor with none is never the better one
            if n6 is None or (conveyor is not None and (n6 < conveyor if better == "higher" else n6 > conveyor)):
                worse.add(name)
    return {g: {"slices": len(paired), "worse": [m for m in MEASURES if m in worse],
                "false_pass": list(false_pass), "security": security, "refused": list(refused),
                "start": start.isoformat()} for g in GROUPS}


def e8_info(limited: Iterable[LimitedEvent], ends: Iterable[SliceEnd], start: datetime) -> str:
    """One line on quota and run time of the counted slices. For the reader only: n6_slice_end describes the same run
    on both sides, so it is no measure and no verdict uses it."""
    counted = _counted(limited, start)
    mine = [end for end in ends if end.slice_id in counted]
    tokens = [end.tokens for end in mine if end.tokens is not None]
    seconds = [end.ended_at - end.started_at for end in mine
               if end.started_at is not None and end.ended_at is not None and end.ended_at >= end.started_at]
    return (f"INFO: E8 counts from {start.isoformat()}: {len(counted)} N6-run slices; n6_slice_end has"
            f" {sum(tokens)} tokens of {len(tokens)} and {sum(seconds):.0f} s run time of {len(seconds)} of them (no verdict uses this)")


def render(result: Mapping[str, tuple[str, list[str]]]) -> str:
    lines: list[str] = []
    for g, (verdict, reasons) in result.items():
        lines.append(_escape(f"{g}: {verdict}"))
        lines += [_escape(f"  REASON: {r}") for r in reasons]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Phase 4 readiness per behaviour group (read-only)")
    parser.add_argument("--input", required=True, type=Path,
                        help='JSON {"shadow": [...], "drills": [...], "taken_over": [...]} (no "e8")')
    parser.add_argument("--kpi-db", type=Path, default=ROOT / "build" / "n6" / "kpi.db",
                        help="database holding n6_kpi_row; the E8 readings are computed from it")
    parser.add_argument("--restarts", type=Path,
                        help="JSON list of signed restart records; without it every row counts")
    parser.add_argument("--e8-start", type=Path,
                        help="JSON object, the signed E8 start record; without it no group is READY")
    parser.add_argument("--lanes", type=Path,
                        help="the conveyor's lane states (lanes.json), to count defects today; without it E8 refuses")
    parser.add_argument("--events", type=Path,
                        help="the conveyor's event log (events.jsonl, backlog.json beside it), to tell a waiting or "
                             "handed-over slice from a missing KPI row; without it every such slice refuses")
    args = parser.parse_args(argv)
    now = datetime.now(timezone.utc)
    try:
        data = json.loads(args.input.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise GateError("input is not a JSON object")
        if "e8" in data:
            raise GateError("input holds a hand-built e8; E8 is read from --kpi-db")
        kpi, limited, ends = records(args.kpi_db) or ((), (), ())
        readings: dict[str, dict[str, Any]] = {}
        info = ""
        waiting: list[str] = []
        if args.e8_start is not None:
            start = read_e8_start(args.e8_start, now)
            readings = e8_readings(kpi, limited, start, args.lanes, args.events, now, waiting)
            info = e8_info(limited, ends, start)
        result = check(data.get("shadow", []), readings, data.get("drills", []),  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType]
                       data.get("taken_over", []), args.restarts, args.e8_start, now)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType]
    except (OSError, ValueError, AttributeError, TypeError, RecursionError, OverflowError, MemoryError, sqlite3.Error) as error:
        print(_ascii(_escape(f"REFUSED: {str(error) or type(error).__name__}")))  # a MemoryError has no text
        return 2
    print(_ascii(render(result)), end="")
    if info:  # stderr: see the module text
        print(_ascii(_escape(info)), file=sys.stderr)
    if waiting:
        print(_ascii(_escape(f"INFO: {len(waiting)} N6-run slices waiting for its last review: {' '.join(waiting)}")),
              file=sys.stderr)
    return 0


def _escape(text: str) -> str:
    # one output line per call: an id holding newline, CR, U+2028, ESC... would forge a "<group>: READY" line;
    # the backslash is escaped too so a literal backslash-n id stays distinct from a real newline
    return "".join(c if c.isprintable() and c != "\\" else repr(c)[1:-1] for c in text)


def _ascii(text: str) -> str:
    # untrusted ids may hold lone surrogates or chars a cp1254 console cannot encode
    return text.encode("ascii", "backslashreplace").decode("ascii")


if __name__ == "__main__":
    sys.exit(main())
