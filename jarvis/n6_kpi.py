# pyright: strict
"""N6-02: per-slice KPI rows for the E8 handover measures, one additive table.

One row per (slice, source) holds the five E8 measures (pass, post-accept defects, Salih
interventions, quota, finish time) plus security incidents; ``source`` says whether the
conveyor or N6 decided the slice, so both are compared on the same rows (R33). The table is
created with CREATE TABLE IF NOT EXISTS beside the existing ones: no ALTER, SCHEMA_VERSION
stays 10, a schema-10 reader never touches it. A row with any missing measure is refused
(R32: a missing reading is reported missing, never as zero), by the dataclass and again by
the table's NOT NULL / CHECK constraints. Nothing here imports live data, reads the wall
clock (``recorded_at`` is injected) or opens ``data/jarvis.db`` on its own.
"""

from __future__ import annotations

import math
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

SOURCES = ("conveyor", "n6")
ORIGINS = ("live", "sweep", "replay", "unknown")  # N6LIVE1: only "live" counts toward Gate B
_SLICE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")

_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS n6_kpi_row (
    slice_id TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('conveyor', 'n6')),
    passed INTEGER NOT NULL CHECK (passed IN (0, 1)),
    post_accept_defects INTEGER NOT NULL CHECK (post_accept_defects >= 0),
    salih_interventions INTEGER NOT NULL CHECK (salih_interventions >= 0),
    quota_tokens INTEGER NOT NULL CHECK (quota_tokens >= 0),
    finish_seconds REAL NOT NULL CHECK (finish_seconds >= 0),
    security_incidents INTEGER NOT NULL CHECK (security_incidents >= 0),
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (slice_id, source)
)
"""
# N6LIVE1: origin lives in its own additive table (no ALTER on n6_kpi_row, schema stays 10);
# a row recorded before this table existed has no origin row and reads "unknown".
_ORIGIN_SQL = """
CREATE TABLE IF NOT EXISTS n6_kpi_origin (
    slice_id TEXT NOT NULL,
    source TEXT NOT NULL,
    origin TEXT NOT NULL CHECK (origin IN ('live', 'sweep', 'replay', 'unknown')),
    PRIMARY KEY (slice_id, source)
)
"""
_COLUMNS = (
    "slice_id", "source", "passed", "post_accept_defects", "salih_interventions",
    "quota_tokens", "finish_seconds", "security_incidents", "recorded_at",
)


class KpiError(ValueError):
    """A KPI row that is incomplete, out of range or already recorded."""


def _count(name: str, value: object) -> int:
    # bool is an int subclass: True must not pass as a count of 1.
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise KpiError(f"{name} must be a non-negative integer, got {value!r}")
    return value


@dataclass(frozen=True)
class KpiRow:
    slice_id: str
    source: str
    passed: bool
    post_accept_defects: int
    salih_interventions: int
    quota_tokens: int
    finish_seconds: float
    security_incidents: int
    recorded_at: datetime
    origin: str = "unknown"

    def __post_init__(self) -> None:
        if not isinstance(self.slice_id, str) or not _SLICE_ID.fullmatch(self.slice_id):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise KpiError(f"slice_id is missing or malformed: {self.slice_id!r}")
        if self.source not in SOURCES:
            raise KpiError(f"source must be one of {SOURCES}, got {self.source!r}")
        if not isinstance(self.passed, bool):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise KpiError(f"passed must be a bool, got {self.passed!r}")
        for name in ("post_accept_defects", "salih_interventions", "quota_tokens",
                     "security_incidents"):
            _count(name, getattr(self, name))
        seconds: object = self.finish_seconds
        if (isinstance(seconds, bool) or not isinstance(seconds, (int, float))  # pyright: ignore[reportUnnecessaryIsInstance]
                or not math.isfinite(seconds) or seconds < 0):
            raise KpiError(f"finish_seconds must be a finite number >= 0, got {seconds!r}")
        if self.origin not in ORIGINS:
            raise KpiError(f"origin must be one of {ORIGINS}, got {self.origin!r}")
        if (not isinstance(self.recorded_at, datetime)  # pyright: ignore[reportUnnecessaryIsInstance]
                or self.recorded_at.tzinfo is None):
            raise KpiError("recorded_at must be a timezone-aware datetime")


def ensure_table(connection: sqlite3.Connection) -> None:
    """Idempotent and additive: only creates ``n6_kpi_row`` / ``n6_kpi_origin`` when absent."""
    connection.execute(_TABLE_SQL)
    connection.execute(_ORIGIN_SQL)


def record(database_path: str | Path, row: KpiRow) -> None:
    """Insert one row; a second row for the same (slice, source) is refused, not overwritten."""
    with closing(sqlite3.connect(database_path)) as connection:
        ensure_table(connection)
        try:
            with connection:
                connection.execute(
                    f"INSERT INTO n6_kpi_row ({', '.join(_COLUMNS)}) VALUES (?,?,?,?,?,?,?,?,?)",
                    (row.slice_id, row.source, int(row.passed), row.post_accept_defects,
                     row.salih_interventions, row.quota_tokens, float(row.finish_seconds),
                     row.security_incidents, row.recorded_at.isoformat()),
                )
                connection.execute("INSERT INTO n6_kpi_origin (slice_id, source, origin) VALUES (?,?,?)",
                                   (row.slice_id, row.source, row.origin))
        except sqlite3.IntegrityError as error:
            raise KpiError(f"KPI row refused for {row.slice_id}/{row.source}: {error}") from error


RECEIPT_ID = re.compile(r"[0-9a-f]{8}")  # the conveyor's lane id (lanes.json "id", dispatch "id")
# N6EVT1: one durable record per slice N6 ran end to end under LIMITED_ON (N6_KIT Phase 2
# exit evidence). Its own additive table (no ALTER, schema stays 10), created only on write.
_LIMITED_SQL = """
CREATE TABLE IF NOT EXISTS n6_limited_event (
    slice_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL,
    verdict TEXT NOT NULL,
    receipt_id TEXT NOT NULL,
    PRIMARY KEY (slice_id, run_id)
)
"""


@dataclass(frozen=True)
class LimitedEvent:
    slice_id: str
    run_id: str
    started_at: datetime
    ended_at: datetime
    verdict: str
    receipt_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.slice_id, str) or not _SLICE_ID.fullmatch(self.slice_id):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise KpiError(f"slice_id is missing or malformed: {self.slice_id!r}")
        if not isinstance(self.run_id, str) or not self.run_id:  # pyright: ignore[reportUnnecessaryIsInstance]
            raise KpiError(f"run_id must be a non-empty string, got {self.run_id!r}")
        for at in (self.started_at, self.ended_at):
            if not isinstance(at, datetime) or at.tzinfo is None:  # pyright: ignore[reportUnnecessaryIsInstance]
                raise KpiError("started_at / ended_at must be timezone-aware datetimes")
        if self.started_at > self.ended_at:
            raise KpiError("started_at is after ended_at")
        if not isinstance(self.verdict, str) or not self.verdict or self.verdict != self.verdict.upper():  # pyright: ignore[reportUnnecessaryIsInstance]
            raise KpiError(f"verdict must be a non-empty upper-case string, got {self.verdict!r}")
        if not isinstance(self.receipt_id, str) or not RECEIPT_ID.fullmatch(self.receipt_id):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise KpiError(f"receipt_id is missing or malformed: {self.receipt_id!r}")


def record_limited(database_path: str | Path, event: LimitedEvent) -> None:
    """Insert one event; the same (slice, run) a second time is refused, never overwritten."""
    with closing(sqlite3.connect(database_path)) as connection:
        connection.execute(_LIMITED_SQL)
        try:
            with connection:
                connection.execute(
                    "INSERT INTO n6_limited_event (slice_id, run_id, started_at, ended_at, verdict,"
                    " receipt_id) VALUES (?,?,?,?,?,?)",
                    (event.slice_id, event.run_id, event.started_at.isoformat(),
                     event.ended_at.isoformat(), event.verdict, event.receipt_id))
        except sqlite3.IntegrityError as error:
            raise KpiError(f"n6_limited record refused for {event.slice_id}/{event.run_id}: {error}") from error


def limited_events(database_path: str | Path) -> tuple[LimitedEvent, ...]:
    """All n6_limited events in slice order; () when the table does not exist yet."""
    with closing(sqlite3.connect(database_path)) as connection:
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'"
                              " AND name = 'n6_limited_event'").fetchone() is None:
            return ()
        fetched = connection.execute(
            "SELECT slice_id, run_id, started_at, ended_at, verdict, receipt_id"
            " FROM n6_limited_event ORDER BY slice_id, run_id").fetchall()
    return tuple(
        LimitedEvent(str(r[0]), str(r[1]), datetime.fromisoformat(str(r[2])),
                     datetime.fromisoformat(str(r[3])), str(r[4]), str(r[5]))
        for r in fetched  # pyright: ignore[reportAny]
    )


def limited_times(database_path: str | Path) -> tuple[tuple[str, str, str], ...]:
    """slice_id, started_at and ended_at of every n6_limited event as stored, not converted; () without the table."""
    with closing(sqlite3.connect(database_path)) as connection:
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'"
                              " AND name = 'n6_limited_event'").fetchone() is None:
            return ()
        fetched = connection.execute("SELECT slice_id, started_at, ended_at"
                                     " FROM n6_limited_event ORDER BY slice_id, run_id").fetchall()
    return tuple((str(r[0]), str(r[1]), str(r[2])) for r in fetched)  # pyright: ignore[reportAny]


# N6KPIROW1B (G07/R32): one end row per slice in N6's own record. Every measure column is
# nullable: NULL means the reading is missing, never 0. Its own additive table (schema stays 10).
_SLICE_END_SQL = """
CREATE TABLE IF NOT EXISTS n6_slice_end (
    slice_id TEXT NOT NULL UNIQUE,
    started_at REAL NULL,
    ended_at REAL NULL,
    lane_count INTEGER NULL,
    fix_rounds INTEGER NULL,
    verdict TEXT NULL,
    tokens INTEGER NULL
)
"""
SLICE_END_FIELDS = ("started_at", "ended_at", "lane_count", "fix_rounds", "verdict", "tokens")
VERDICT_MAX = 2000
_INT_MAX = 2**63 - 1  # SQLite INTEGER range; larger values would overflow the bind


@dataclass(frozen=True)
class SliceEnd:
    slice_id: str
    started_at: float | None = None
    ended_at: float | None = None
    lane_count: int | None = None
    fix_rounds: int | None = None
    verdict: str | None = None
    tokens: int | None = None


@dataclass(frozen=True)
class SliceEndResult:
    """status: written | duplicate (row kept unchanged) | refused (bad slice_id) | error (db).
    dropped: the given fields that were unusable and stored as NULL, plus unknown field names."""
    status: str
    dropped: tuple[str, ...] = ()


def _real(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number + 0.0 if math.isfinite(number) and 0 <= number <= _INT_MAX else None  # -0.0 -> 0.0


def _int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _INT_MAX:
        return None
    return int(value)


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = str.__str__(value)[:VERDICT_MAX]
    try:
        text.encode("utf-8")  # a lone surrogate cannot be bound; NULL instead of a lost row
    except UnicodeEncodeError:
        return None
    return text or None


_CLEAN = {"started_at": _real, "ended_at": _real, "lane_count": _int, "fix_rounds": _int,
          "verdict": _text, "tokens": _int}


def ensure_slice_end_table(connection: sqlite3.Connection) -> None:
    """Idempotent and additive: only creates ``n6_slice_end`` when absent."""
    connection.execute(_SLICE_END_SQL)


def record_slice_end(connection: sqlite3.Connection, **fields: object) -> SliceEndResult:
    """Append one end row; never raises. A field that is absent or None is stored NULL (missing);
    an unusable value is stored NULL and named in ``dropped``. A second call for the same
    slice_id changes nothing and returns "duplicate" (a resume never resets the row)."""
    slice_id = fields.pop("slice_id", None)
    if not isinstance(slice_id, str) or not _SLICE_ID.fullmatch(slice_id):
        return SliceEndResult("refused")
    values = {name: _CLEAN[name](fields.get(name)) for name in SLICE_END_FIELDS}
    dropped = tuple(sorted(
        [name for name in fields if name not in _CLEAN]
        + [name for name in SLICE_END_FIELDS if fields.get(name) is not None and values[name] is None]))
    try:
        ensure_slice_end_table(connection)
        with connection:
            cursor = connection.execute(
                f"INSERT OR IGNORE INTO n6_slice_end (slice_id, {', '.join(SLICE_END_FIELDS)})"
                " VALUES (?,?,?,?,?,?,?)", (str.__str__(slice_id), *values.values()))
    except Exception:  # never raises: a closed or broken connection is reported, not thrown
        return SliceEndResult("error", dropped)
    return SliceEndResult("written" if cursor.rowcount == 1 else "duplicate", dropped)


def fill_slice_tokens(connection: sqlite3.Connection, slice_id: object, tokens: object) -> SliceEndResult:
    """N6KPITOKENS1: set a NULL ``tokens`` once; never raises, never overwrites, never invents 0.
    refused: bad slice_id, or tokens not a non-negative int (bool/float/str/None) -> dropped ("tokens",).
    written: the NULL was filled; duplicate: no row, or tokens already set (kept unchanged)."""
    if not isinstance(slice_id, str) or not _SLICE_ID.fullmatch(slice_id):
        return SliceEndResult("refused")
    value = _int(tokens)
    if value is None:
        return SliceEndResult("refused", ("tokens",))
    try:
        with connection:
            cursor = connection.execute(
                "UPDATE n6_slice_end SET tokens=? WHERE slice_id=? AND tokens IS NULL",
                (value, str.__str__(slice_id)))
    except Exception:  # never raises: a missing table or broken connection is reported, not thrown
        return SliceEndResult("error")
    return SliceEndResult("written" if cursor.rowcount == 1 else "duplicate")


def _epoch(text: object) -> tuple[datetime, float | None] | None:
    try:
        at = datetime.fromisoformat(text)  # pyright: ignore[reportArgumentType]
    except (TypeError, ValueError):
        return None
    return (at, _real(at.timestamp())) if at.tzinfo is not None else None


def backfill_slice_ends(connection: sqlite3.Connection) -> int:
    """N6KPIROW1BFIX (G07): one end row per slice already in n6_limited_event, from its first
    event by started_at (then run_id); lane_count, fix_rounds and tokens NULL (missing).
    INSERT OR IGNORE: an existing end row is never reset, so a re-run adds nothing. A malformed
    event is skipped. Returns the rows added; no n6_limited_event table -> 0, nothing created."""
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'"
                          " AND name = 'n6_limited_event'").fetchone() is None:
        return 0
    events: list[tuple[tuple[datetime, str], str, float | None, float | None, str | None]] = []
    factory = connection.text_factory  # pyright: ignore[reportAny]
    # invalid UTF-8 text decodes to lone surrogates, which the slice-id/ISO/verdict checks skip or NULL
    connection.text_factory = lambda raw: raw.decode("utf-8", "surrogateescape")  # pyright: ignore[reportUnknownLambdaType, reportUnknownMemberType]
    try:
        rows = connection.execute("SELECT slice_id, run_id, started_at, ended_at, verdict"
                                  " FROM n6_limited_event").fetchall()
    finally:
        connection.text_factory = factory
    for sid, run, started, ended, verdict in rows:  # pyright: ignore[reportAny]
        start, end = _epoch(started), _epoch(ended)
        if isinstance(sid, str) and _SLICE_ID.fullmatch(sid) and start and end:
            events.append(((start[0], str(run)), sid, start[1], end[1], _text(verdict)))
    first: dict[str, tuple[object, ...]] = {}
    for _, sid, *values in sorted(events, key=lambda e: e[0]):
        first.setdefault(sid, (sid, *values))
    ensure_slice_end_table(connection)
    before = connection.total_changes
    with connection:
        connection.executemany("INSERT OR IGNORE INTO n6_slice_end (slice_id, started_at, ended_at,"
                               " verdict) VALUES (?,?,?,?)", list(first.values()))
    return connection.total_changes - before


def last_run_ends(connection: sqlite3.Connection) -> dict[str, float | None]:
    """N6KPITOKENS1FIX: per slice, the latest ended_at (epoch s) of its n6_limited events; a slice
    with any unreadable end maps to None (its last end is unknown). {} when the table is absent."""
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'"
                          " AND name = 'n6_limited_event'").fetchone() is None:
        return {}
    factory = connection.text_factory  # pyright: ignore[reportAny]
    connection.text_factory = lambda raw: raw.decode("utf-8", "surrogateescape")  # pyright: ignore[reportUnknownLambdaType, reportUnknownMemberType]
    try:
        fetched = connection.execute("SELECT slice_id, ended_at FROM n6_limited_event").fetchall()
    finally:
        connection.text_factory = factory
    last: dict[str, float | None] = {}
    for sid, ended in fetched:  # pyright: ignore[reportAny]
        end, before = _epoch(ended), last.get(str(sid), 0.0)
        at = end[1] if end else None
        last[str(sid)] = None if at is None or before is None else max(before, at)
    return last


def slice_ends(connection: sqlite3.Connection) -> tuple[SliceEnd, ...]:
    """All end rows in slice order (pure read); () when the table does not exist yet."""
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'"
                          " AND name = 'n6_slice_end'").fetchone() is None:
        return ()
    fetched = connection.execute(
        "SELECT slice_id, started_at, ended_at, lane_count, fix_rounds, verdict, tokens"
        " FROM n6_slice_end ORDER BY slice_id").fetchall()
    return tuple(
        SliceEnd(str(r[0]), _real(r[1]), _real(r[2]), _int(r[3]), _int(r[4]), _text(r[5]), _int(r[6]))
        for r in fetched  # pyright: ignore[reportAny]
    )


def rows(database_path: str | Path, *, source: str | None = None) -> tuple[KpiRow, ...]:
    """All rows (optionally one source) in slice order; [] when the table does not exist yet."""
    with closing(sqlite3.connect(database_path)) as connection:
        found = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'n6_kpi_row'"
        ).fetchone()
        if found is None:
            return ()
        query = f"SELECT {', '.join(_COLUMNS)} FROM n6_kpi_row"
        args: tuple[str, ...] = ()
        if source is not None:
            query += " WHERE source = ?"
            args = (source,)
        fetched = connection.execute(query + " ORDER BY slice_id, source", args).fetchall()
        has_origin = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'n6_kpi_origin'"
        ).fetchone() is not None
        origins: dict[tuple[str, str], str] = {}
        if has_origin:
            origins = {(str(a), str(b)): str(c) for a, b, c in connection.execute(  # pyright: ignore[reportAny]
                "SELECT slice_id, source, origin FROM n6_kpi_origin")}
    return tuple(
        KpiRow(str(r[0]), str(r[1]), bool(r[2]), int(r[3]), int(r[4]), int(r[5]), float(r[6]),
               int(r[7]), datetime.fromisoformat(str(r[8])), origins.get((str(r[0]), str(r[1])), "unknown"))
        for r in fetched  # pyright: ignore[reportAny]
    )
