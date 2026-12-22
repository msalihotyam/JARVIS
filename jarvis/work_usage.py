# pyright: strict
"""AC2USAGE1: reads the usage files and returns the reading ``work_supervisor.e6_gate`` takes.

The conveyor's status file carries the window and the holds, but not when its percentage was
measured: ``updated_at`` is the time of the write. The live files (``<family>.json`` in the lanes
folder) are stamped at their write too, and their writer (``register.ts``, ``refreshUsage``) can
carry an old percentage over. Inside one quota window the true number only rises, so an old one is
too low: the LARGEST of the live files written in the last two hours counts, not the newest. With
none that fresh the newest one counts, aged here. Files from before the window do not count. The
status percentage counts when it is larger still. The caller names both paths; there is no default.
Any doubt gives ``()``, which the gate refuses as ``usage_unknown``.

Accepted: after a reset an idle family can keep its old high number, too strict for up to two hours;
an old number is not seen when no other family was measured in those two hours.
"""

from __future__ import annotations

import json
from itertools import islice
from pathlib import Path

from jarvis.n6_act_power import _bad_folder  # pyright: ignore[reportPrivateUsage]
from jarvis.n6_usage import Reading, _window, parse_live, parse_status  # pyright: ignore[reportPrivateUsage]
from jarvis.strict_input import strict_json

MAX_BYTES = 32 * 1024 * 1024  # over it: unknown, never read in part; the real file was 3.2 MB on 2026-12-22
LIVE_MAX_BYTES = 64 * 1024
LIVE_MAX_FILES = 20
LIVE_FRESH_S = 2 * 3600
LIVE_MAX_AGE_S = 24 * 3600
POINTS_PER_HOUR = 3  # about 2 an hour were burnt at full speed, measured 2026-12-22


def _object(path: Path, cap: int) -> dict[str, object] | None:
    """The JSON object in ``path``, or None when it is over ``cap`` bytes or not strict JSON."""
    with path.open("rb") as fh:
        data = strict_json(fh.read(cap + 1), cap)
    return data if isinstance(data, dict) else None  # pyright: ignore[reportUnknownVariableType]


def _live(path: Path, now: float) -> Reading | None:
    try:
        data = None if _bad_folder(path) else _object(path, LIVE_MAX_BYTES)
    except OSError:  # being replaced, or a folder: one unreadable file must not hide the others
        return None
    return None if data is None else parse_live(json.dumps(data), family=path.stem, now=now)


def read_usage(status_path: str | Path, lanes_dir: str | Path, *, now: float) -> tuple[Reading, ...]:
    """The reading at epoch ``now``, or ``()`` when unknown. Never raises."""
    try:
        status_file, lanes = Path(status_path), Path(lanes_dir)
        if _bad_folder(status_file) or _bad_folder(lanes):  # a UNC path would use the network
            return ()
        data = _object(status_file, MAX_BYTES)
        # In an auth hold the conveyor keeps rewriting updated_at around an old percentage.
        if data is None or data.get("usage_stale") is not False:
            return ()
        status = parse_status(json.dumps(data), now=now)
        if status is None:
            return ()
        files = list(islice(lanes.glob("*.json"), LIVE_MAX_FILES + 1))
        if len(files) > LIVE_MAX_FILES:  # the one that counts could be among those left out
            return ()
        window = _window(status.window_start)
        if window is None:
            return ()
        readings = [r for r in (_live(f, now) for f in files) if r is not None and r.ts >= window[0]]
        if not readings:
            return ()
        fresh = [r for r in readings if now - r.ts <= LIVE_FRESH_S]
        if fresh:
            top = max(fresh, key=lambda r: r.pct)
            pct = top.pct
        else:
            top = max(readings, key=lambda r: (r.ts, r.pct))
            age = now - top.ts
            if age > LIVE_MAX_AGE_S:
                return ()
            pct = top.pct + POINTS_PER_HOUR * (age // 3600)
        pct = min(100.0, max(pct, status.pct))
        return (Reading(pct, now, f"{top.source}+status", status.window_start),)
    except Exception:
        return ()
