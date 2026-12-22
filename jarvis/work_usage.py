# pyright: strict
"""AC2USAGE1: reads the usage file and returns the readings ``work_supervisor.e6_gate`` takes.

The file is the conveyor's status file. It is the only source that carries ``window_start``:
a ledger or live reading alone is always unknown to the gate. The caller names the path;
there is no default. Any doubt gives ``()``, which the gate refuses as ``usage_unknown``.
"""

from __future__ import annotations

import json
from pathlib import Path

from jarvis.n6_usage import Reading, parse_status

MAX_BYTES = 32 * 1024 * 1024  # over it: unknown, never read in part; the real file was 3.2 MB on 2026-12-22


def read_usage(path: str | Path, *, now: float) -> tuple[Reading, ...]:
    """The current reading in ``path`` at epoch ``now``, or ``()`` when unknown. Never raises."""
    try:
        with Path(path).open("rb") as fh:
            raw = fh.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return ()
        text = raw.decode("utf-8")
        reading = parse_status(text, now=now)
        if reading is None:
            return ()
        # In an auth hold the conveyor keeps rewriting updated_at around an old percentage.
        if json.loads(text).get("usage_stale") is not False:
            return ()
        return (reading,)
    except Exception:
        return ()
