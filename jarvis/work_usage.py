# pyright: strict
"""AC2USAGE1: reads the usage files and returns the reading ``work_supervisor.e6_gate`` takes.

The conveyor's status file carries the window and the holds, but not when its percentage was
measured: ``updated_at`` is the time of the write. The live files (``<family>.json`` in the lanes
folder) carry a percentage with its own time, but no window. So the newest live file gives the
number, aged here, and the status file the rest. The larger of the two percentages counts: a rise
the conveyor still holds back counts at once. The caller names both paths; there is no default.
Any doubt gives ``()``, which the gate refuses as ``usage_unknown``.

Known gap: the writer of the live files (``register.ts``, ``refreshUsage``) keeps its last
percentage under a new ``updated_at`` when it gets no usage row; that cannot be seen from here.
"""

from __future__ import annotations

import json
from itertools import islice
from pathlib import Path

from jarvis.n6_act_power import _bad_folder  # pyright: ignore[reportPrivateUsage]
from jarvis.n6_usage import Reading, parse_live, parse_status
from jarvis.strict_input import strict_json

MAX_BYTES = 32 * 1024 * 1024  # over it: unknown, never read in part; the real file was 3.2 MB on 2026-12-22
LIVE_MAX_BYTES = 64 * 1024
LIVE_MAX_FILES = 20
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
        if len(files) > LIVE_MAX_FILES:  # the newest could be among those left out
            return ()
        readings = [r for r in (_live(f, now) for f in files) if r is not None]
        if not readings:
            return ()
        newest = max(readings, key=lambda r: (r.ts, r.pct))
        age = now - newest.ts
        if age > LIVE_MAX_AGE_S:
            return ()
        pct = min(100.0, max(newest.pct + POINTS_PER_HOUR * (age // 3600), status.pct))
        return (Reading(pct, now, f"{newest.source}+status", status.window_start),)
    except Exception:
        return ()
