"""N6TOKENFILL1: one-off backfill of NULL n6_slice_end.tokens for the N6 slices that ended before
N6KPITOKENS1 (f57620c) started recording them.

The value is the one scripts/n6_limited_run.py::_fill_tokens records for a new slice:
build/ledger/usage.json by_lane[<slice>].total_tokens (a strict int), taken only from a ledger
stamped at or after the slice's last run end. Same ledger reader, same predicate, same writer
(jarvis.n6_kpi.fill_slice_tokens: WHERE tokens IS NULL), so nothing is estimated or split.

  python scripts/n6_token_backfill.py --db build/n6/kpi.db            # dry run (default)
  python scripts/n6_token_backfill.py --db build/n6/kpi.db --apply    # fill, one transaction

The ledger is <db>/../../ledger/usage.json (the build/n6 -> build/ledger layout _fill_tokens uses).
Exit 0 = done (a slice with no exact value stays NULL and is listed); 1 = an unreadable ledger or
database or a failed fill: nothing is written; 2 = bad arguments.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from jarvis import n6_kpi  # noqa: E402

_USAGE_MAX = 32 * 1024 * 1024  # = n6_limited_run._USAGE_MAX
_INT_MAX = 2**63 - 1  # fill_slice_tokens refuses anything outside 0.._INT_MAX


class Unreadable(Exception):
    """An input the tool cannot trust; the run stops and writes nothing."""


def read_ledger(path: Path) -> tuple[float, dict[str, object]]:
    """(generated_at epoch s, by_lane), read exactly as n6_limited_run._ledger reads it; where that
    returns None (missing) this raises Unreadable."""
    try:
        with path.open("rb") as handle:
            raw = handle.read(_USAGE_MAX + 1)  # CK09: another process writes it; cap before parsing
        if len(raw) > _USAGE_MAX:
            raise Unreadable(f"{path}: over {_USAGE_MAX} bytes")
        data = json.loads(raw.decode("utf-8"))
        stamp = datetime.fromisoformat(data["generated_at"])
        at = stamp.timestamp() if stamp.utcoffset() is not None else None
        usage = data.get("by_lane", {})
    except (OSError, UnicodeDecodeError, ValueError, RecursionError, AttributeError, KeyError,
            TypeError, OverflowError, MemoryError) as exc:
        raise Unreadable(f"{path}: {type(exc).__name__}") from exc
    if at is None or not isinstance(usage, dict):
        raise Unreadable(f"{path}: generated_at not tz-aware or by_lane not an object")
    return at, usage  # pyright: ignore[reportUnknownVariableType]


def lane_tokens(usage: dict[str, object], sid: str) -> int | None:
    """= n6_limited_run._lane_tokens: by_lane[sid].total_tokens as a strict int, else None."""
    entry = usage.get(sid)
    tokens = entry.get("total_tokens") if isinstance(entry, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    return None if isinstance(tokens, bool) or not isinstance(tokens, int) else tokens


def plan(connection: sqlite3.Connection, stamp: float, usage: dict[str, object]) -> list[tuple[str, object, int | None, str]]:
    """One (slice_id, current tokens, proposed tokens or None, source or reason) per end row, by
    the _fill_tokens predicate. NULL is decided in SQL: slice_ends reads a stored garbage value as
    None, which fill_slice_tokens would still never overwrite."""
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'"
                          " AND name = 'n6_slice_end'").fetchone() is None:
        raise Unreadable("no n6_slice_end table")
    current = {str(sid): tokens for sid, tokens in connection.execute(  # pyright: ignore[reportAny]
        "SELECT slice_id, tokens FROM n6_slice_end").fetchall()}
    last = n6_kpi.last_run_ends(connection)
    rows: list[tuple[str, object, int | None, str]] = []
    for row in n6_kpi.slice_ends(connection):
        now = current[row.slice_id]
        ran, tokens = last.get(row.slice_id, row.ended_at), lane_tokens(usage, row.slice_id)
        if now is not None:
            reason = "skip: tokens already set"
        elif ran is None:
            reason = "stays NULL: last run end unreadable"
        elif max(ran, row.ended_at or ran) > stamp:
            reason = "stays NULL: ledger stamped before the last run end"
        elif tokens is None:
            reason = "stays NULL: no int by_lane total_tokens"
        elif not 0 <= tokens <= _INT_MAX:
            reason = "stays NULL: total_tokens out of range"
        else:
            rows.append((row.slice_id, now, tokens, f"usage.json by_lane[{row.slice_id}].total_tokens"))
            continue
        rows.append((row.slice_id, now, None, reason))
    return rows


class _OneTransaction:
    """fill_slice_tokens commits per call (`with connection:`); this proxy makes that a no-op so
    every fill lands in the caller's single transaction."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def __enter__(self) -> _OneTransaction:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def execute(self, sql: str, params: tuple[object, ...] = ()) -> sqlite3.Cursor:
        return self._connection.execute(sql, params)


def _show(value: object) -> str:
    return "NULL" if value is None else str(value)


def run(db: Path, apply: bool) -> int:
    db = db.resolve()
    ledger = db.parent.parent / "ledger" / "usage.json"
    try:
        stamp, usage = read_ledger(ledger)
        # mode=ro/rw: a missing or mistyped --db fails instead of creating an empty database
        connection = sqlite3.connect(f"{db.as_uri()}?mode={'rw' if apply else 'ro'}", uri=True)
    except (Unreadable, sqlite3.Error) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    filled = 0
    try:
        connection.isolation_level = None  # explicit BEGIN/COMMIT: the read and the fills are one unit
        if apply:
            connection.execute("BEGIN IMMEDIATE")
        try:
            rows = plan(connection, stamp, usage)
            for sid, _, tokens, _ in rows:
                if apply and tokens is not None:
                    status = n6_kpi.fill_slice_tokens(_OneTransaction(connection), sid, tokens).status  # pyright: ignore[reportArgumentType]
                    if status != "written":
                        raise Unreadable(f"{sid}: fill_slice_tokens {status}")
                    filled += 1
            if apply:
                connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
    except (Unreadable, sqlite3.Error) as exc:
        print(f"ERROR: {exc}; nothing written", file=sys.stderr)
        return 1
    finally:
        connection.close()
    print(f"MODE: {'apply' if apply else 'dry-run (nothing written)'}")
    print(f"DB: {db}")
    print(f"LEDGER: {ledger} generated_at={datetime.fromtimestamp(stamp, timezone.utc).isoformat()}")
    print("slice_id\tcurrent\tproposed\tsource")
    for sid, now, tokens, source in rows:
        print(f"{sid}\t{_show(now)}\t{_show(tokens)}\t{source}")
    proposed = sum(tokens is not None for _, _, tokens, _ in rows)
    if apply:
        print(f"FILLED: {filled} SKIPPED: {len(rows) - filled}")
    else:
        print(f"WOULD FILL: {proposed} SKIPPED: {len(rows) - proposed}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True, type=Path, help="the n6 KPI database (build/n6/kpi.db)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="print the plan, write nothing (default)")
    mode.add_argument("--apply", action="store_true", help="fill the NULL tokens in one transaction")
    args = parser.parse_args(argv)
    return run(args.db, args.apply)


if __name__ == "__main__":
    raise SystemExit(main())
