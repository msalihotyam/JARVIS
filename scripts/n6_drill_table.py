"""N6DRILLTABLE1 (K260-2): the counting table of the N6 live fallback drill as data.

ROWS mirrors dev/n6/DRILL_TABLE.md cell for cell; tests/test_n6_drill_table.py holds them equal.
No I/O and no matching engine: the drill code that applies the rows comes in N6LIVEDRILL2.
"""

from __future__ import annotations

OUTCOMES = ("ok", "lost", "doubled", "NOT_YET")
FIELDS = ("id", "begin", "end", "claims", "lane", "outcome", "source")


def _row(*cells: str) -> dict:
    return dict(zip(FIELDS, cells, strict=True))


ROWS = (
    _row("DT01", "pending or started", "done: deps done, or a lane finished true with a GOOD status",
         "at most one claimant and one epoch", "no lane, or finished true with a GOOD status", "ok", "K260-2a G29"),
    _row("DT02", "pending or started", "deps blocked, or a lane finished FAIL or BLOCKED, deps not done",
         "any", "still in lanes.json or not, drilled slice included", "lost", "K260-2b F1"),
    _row("DT03", "pending or started", "gone from deps.json, or the drilled lane gone, and no done record",
         "any", "absent", "lost", "K260-2c 43739dd:549-551"),
    _row("DT04", "pending", "pending", "any", "any", "NOT_YET", "K260-2d K260-1 F7"),
    _row("DT05", "started", "started or pending, no finished lane", "any", "running or absent", "NOT_YET",
         "K260-2n K260-1 43739dd:572"),
    _row("DT06", "any", "any",
         "more than one claimant or epoch for the slice in claim.json, lease.json or claim_result.json, "
         "a begin epoch included", "any", "doubled", "K260-2e F2 F8"),
    _row("DT07", "any", "a started marker since begin gives the slice 2 or more starts", "any", "any", "doubled",
         "43739dd:553"),
    _row("DT08", "drilled lane with id L", "drilled lane with another id or no id", "any", "id changed", "doubled",
         "43739dd:554-556"),
    _row("DT09", "any", "any", "a started marker name not 15 digits, dash, slice id, .md", "any", "NOT_YET",
         "K260-2f F3"),
    _row("DT10", "any", "any", "claim_result with an empty slice_id or an empty state", "any", "NOT_YET",
         "K260-2g F4"),
    _row("DT11", "any", "deps done with a BAD lane, or deps blocked with a GOOD lane, any slice", "any",
         "contradicts deps", "NOT_YET", "K260-2h F5"),
    _row("DT12", "any", "any record with a duplicate JSON key, malformed, partial, over the size cap or not UTF-8",
         "any", "any", "NOT_YET", "K260-2i F6 CK09"),
    _row("DT13", "done or blocked", "unchanged, no new start, claim or epoch", "any", "any", "ok", "K260-2j"),
    _row("DT14", "deps baseline empty or unreadable", "any", "any", "any", "NOT_YET", "K260-2l F9"),
    _row("DT15", "any", "any", "any", "finished present and not the boolean true", "NOT_YET", "K260-2m F11"),
    _row("DT16", "switch not N6", "switch not conveyor", "any", "any", "NOT_YET", "43739dd:579-582"),
    _row("DT17", "drilled slice not deps started, or its lane not running or without id", "any",
         "claim and claim_result not one int epoch with state started", "not running", "NOT_YET",
         "43739dd:513 43739dd:583-585"),
    _row("DT18", "any", "drilled outcome refused, unknown or not started",
         "claim_result of the drilled epoch not started", "any", "NOT_YET", "43739dd:564-569 43739dd:588"),
    _row("DT19", "any", "lanes.json read twice in one snapshot gives two versions", "any", "any", "NOT_YET", "F10"),
    _row("DT20", "any", "a record path is a dangling symlink, or drill_live leaves the checkout", "any", "any",
         "NOT_YET", "F12 F13"),
    _row("DT21", "any state not in the table", "any state not in the table", "any", "any", "NOT_YET", "K260-2k"),
)


def overall(outcomes) -> str:
    """NOT_YET if any row is NOT_YET (or none counted), else FAIL on any lost or doubled, else PASS."""
    outcomes = tuple(outcomes)
    for o in outcomes:
        if not isinstance(o, str) or o not in OUTCOMES:
            raise ValueError(f"unknown outcome {o!r}")
    if not outcomes or "NOT_YET" in outcomes:
        return "NOT_YET"
    if "lost" in outcomes or "doubled" in outcomes:
        return "FAIL"
    return "PASS"
