# pyright: strict
"""AC2USAGE1: reads the usage files and returns the reading ``work_supervisor.e6_gate`` takes.

The conveyor's status file carries the window and the holds, but not when its percentage was
measured: ``updated_at`` is the time of the write. The measurements come from the slice ledger,
which is append-only: each finished lane or turn adds one row, so a number that was there stays.
A row can repeat an old percentage under a new time. Inside one quota window the true number only
rises, so an old one is too low: the LARGEST of the rows of the last two hours counts, not the
newest. With none that fresh the newest row counts, aged here. Rows from before the window do not
count. The status percentage counts when it is larger still. The caller names both paths; there is
no default. Any doubt gives ``()``, which the gate refuses as ``usage_unknown``.

Accepted: after a reset the old high rows count until they are two hours old or the window start
moves, which is too strict; an old number is not seen when nothing else was measured in those two
hours; the link check and the open are two steps, in JARVIS's own folder.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path

from jarvis.n6_act_power import _bad_folder  # pyright: ignore[reportPrivateUsage]
from jarvis.n6_usage import (
    Reading,
    _dict,  # pyright: ignore[reportPrivateUsage]
    _pct,  # pyright: ignore[reportPrivateUsage]
    _ts,  # pyright: ignore[reportPrivateUsage]
    _window,  # pyright: ignore[reportPrivateUsage]
    parse_status,
)
from jarvis.strict_input import strict_json

MAX_BYTES = 32 * 1024 * 1024  # over it: unknown, never read in part; the real file was 3.2 MB on 2026-12-22
LEDGER_TAIL_BYTES = 1024 * 1024  # about 2,400 rows on 2026-12-22
AHEAD_S = 60  # rows are written while we read
FRESH_S = 2 * 3600
MAX_AGE_S = 24 * 3600
POINTS_PER_HOUR = 3  # about 2 an hour were burnt at full speed, measured 2026-12-22


def _object(data: bytes, cap: int) -> dict[str, object] | None:
    """The strict JSON object in ``data``, or None when it is no such object or over ``cap`` bytes."""
    return _dict(strict_json(data, cap))


def _tail(path: Path) -> list[bytes]:
    """The whole lines in the last ``LEDGER_TAIL_BYTES`` of ``path``."""
    with path.open("rb") as fh:
        start = max(0, fh.seek(0, os.SEEK_END) - LEDGER_TAIL_BYTES)
        fh.seek(max(0, start - 1))  # one byte more: a line break there means the first line is whole
        lines = fh.read(LEDGER_TAIL_BYTES + 1).split(b"\n")
    return lines[1 if start else 0 : -1]  # the last piece has no line break: still being written


def _rows(lines: list[bytes], now: float) -> Iterator[tuple[float, float]]:
    """(time, percentage) of every good ledger row."""
    for line in lines:
        row = _object(line, LEDGER_TAIL_BYTES)
        week = None if row is None else _dict(row.get("seven_day"))
        if row is None or week is None:
            continue
        # as n6_usage.parse_ledger: a bad end is not repaired from start
        pct = _pct(week.get("start" if week.get("end") is None else "end"))
        end = row.get("end")
        ts = _ts(end) if isinstance(end, str) and end.endswith("Z") else None  # _ts reads a naive time as local
        if pct is not None and ts is not None and ts - now <= AHEAD_S:
            yield min(ts, now), pct


def read_usage(status_path: str | Path, ledger_path: str | Path, *, now: float) -> tuple[Reading, ...]:
    """The reading at epoch ``now``, or ``()`` when unknown. Never raises."""
    try:
        if isinstance(now, bool):  # it would count as epoch 0 or 1
            return ()
        status_file, ledger = Path(status_path), Path(ledger_path)
        if _bad_folder(status_file) or _bad_folder(ledger):  # a UNC path would use the network
            return ()
        with status_file.open("rb") as fh:
            raw = fh.read(MAX_BYTES + 1)
        data = _object(raw, MAX_BYTES)
        # In an auth hold the conveyor keeps rewriting updated_at around an old percentage.
        if data is None or data.get("usage_stale") is not False:
            return ()
        status = parse_status(json.dumps(data), now=now)
        if status is None:
            return ()
        window = _window(status.window_start)
        if window is None:
            return ()
        rows = [row for row in _rows(_tail(ledger), now) if row[0] >= window[0]]
        if not rows:
            return ()
        fresh = [pct for ts, pct in rows if now - ts <= FRESH_S]
        if fresh:
            pct = max(fresh)
        else:
            ts, pct = max(rows)  # the newest; at the same time the higher one
            age = now - ts
            if age > MAX_AGE_S:
                return ()
            pct += POINTS_PER_HOUR * (age // 3600)
        pct = min(100.0, max(pct, status.pct))
        return (Reading(pct, now, "ledger+status", status.window_start),)
    except Exception:
        return ()
