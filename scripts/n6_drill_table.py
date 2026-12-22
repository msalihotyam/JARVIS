"""N6DRILLTABLE1 (K260-2): the counting table of the N6 live fallback drill as data.

ROWS mirrors dev/n6/DRILL_TABLE.md cell for cell; tests/test_n6_drill_table.py holds them equal.
N6LIVEDRILL2 adds the engine: one predicate per row (PRED) and classify(), a pure function from a slice
record to the ids of the rows it matches. No I/O: scripts/n6_fallback_drill.py builds the records.
"""

from __future__ import annotations

import re
from collections import Counter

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
    _row("DT04", "pending", "pending", "any", "no verdict yet", "NOT_YET", "K260-2d K260-1 F7"),
    _row("DT05", "started", "started or pending, no finished lane", "any", "running or absent", "NOT_YET",
         "K260-2n K260-1 43739dd:572"),
    _row("DT06", "any", "any",
         "more than one claimant or epoch for the slice in claim.json, lease.json or claim_result.json, "
         "a begin epoch included", "any", "doubled", "K260-2e F2 F8"),
    _row("DT07", "drilled, or in the begin baseline",
         "a started marker since begin gives the slice 2 or more starts, a begin lane counting as one",
         "any", "any", "doubled",
         "43739dd:553"),
    _row("DT08", "drilled lane with id L", "drilled lane with another id or no id", "any", "id changed", "doubled",
         "43739dd:554-556"),
    _row("DT09", "any", "any", "a started marker name not YYYYMMDD-HHMMSS, dash, lane name, .md, or a marker new "
         "since begin for a slice not in the begin baseline, or no new marker for a slice not drilled whose lane id "
         "changed, was never set on a lane open at begin, or is new at end on a slice done or blocked at begin or "
         "with no begin marker", "any", "NOT_YET", "K260-2f F3"),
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
         "claim_result of the drilled epoch not started, or absent while deps is not done or blocked", "any",
         "NOT_YET", "43739dd:564-569 43739dd:588"),
    _row("DT19", "any", "lanes.json read twice in one snapshot gives two versions", "any", "any", "NOT_YET", "F10"),
    _row("DT20", "any", "a record path is a dangling symlink, inbox/started is missing or redirected, or drill_live "
         "leaves the checkout", "any", "any", "NOT_YET", "F12 F13"),
    _row("DT21", "any state not in the table", "any state not in the table", "any", "any", "NOT_YET", "K260-2k"),
)


def overall(outcomes) -> str:
    """FAIL on any lost or doubled (a proven fact wins), else NOT_YET if any row is NOT_YET (or none), else PASS."""
    outcomes = tuple(outcomes)
    for o in outcomes:
        if not isinstance(o, str) or o not in OUTCOMES:
            raise ValueError(f"unknown outcome {o!r}")
    if "lost" in outcomes or "doubled" in outcomes:
        return "FAIL"
    if not outcomes or "NOT_YET" in outcomes:
        return "NOT_YET"
    return "PASS"


# Engine. A record is {"sid", "drilled", "begin", "end"}; begin and end are snapshots with SNAP_KEYS, built
# by scripts/n6_fallback_drill.live_snap. Lane cells read the end lane, except DT08 and DT17 (begin lane).
# conveyor started_path: strftime("%Y%m%d-%H%M%S"), dash, lane name (its LANE_RE), .md
MARKER_RE = re.compile(r"[0-9]{8}-[0-9]{6}-([A-Za-z0-9][A-Za-z0-9._-]{0,63})\.md")
SNAP_KEYS = frozenset({"switch", "deps", "lanes", "markers", "claim", "lease", "result", "unreadable",
                       "lanes_differ", "dangling", "escapes"})
DEP_STATES = ("pending", "started", "done", "blocked")
FIN = ("true", "false", "missing", "other")
VERDICTS = ("good", "bad", "other")
OPEN_DEP = ("pending", "started")  # the slice has not reached a final state in deps.json
OPEN_FIN = ("false", "missing")  # its lane has not finished
PRED: dict = {}


def _pred(rid: str):
    def put(fn):
        if rid in PRED:
            raise RuntimeError(f"two predicates for {rid}")
        PRED[rid] = fn
        return fn
    return put


def _held(v, last: str) -> bool:
    return v is None or (isinstance(v, dict) and set(v) == {"slice_id", "epoch", last}
                         and isinstance(v["slice_id"], str) and type(v["epoch"]) is int
                         and isinstance(v[last], str))


def _strs(v) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def _lane_ok(k, v) -> bool:
    return (isinstance(k, str) and isinstance(v, dict) and set(v) == {"id", "fin", "verdict"}
            and (v["id"] is None or isinstance(v["id"], str)) and v["fin"] in FIN and v["verdict"] in VERDICTS)


def _snap_ok(s) -> bool:
    if not isinstance(s, dict) or set(s) != SNAP_KEYS or s["switch"] not in ("N6", "conveyor", "unknown"):
        return False
    deps, lanes = s["deps"], s["lanes"]
    if deps is not None and not (isinstance(deps, dict)
                                 and all(isinstance(k, str) and v in DEP_STATES for k, v in deps.items())):
        return False
    if lanes is not None and not (isinstance(lanes, dict) and all(_lane_ok(k, v) for k, v in lanes.items())):
        return False
    return (all(_strs(s[k]) for k in ("markers", "unreadable", "dangling"))
            and _held(s["claim"], "owner") and _held(s["lease"], "owner") and _held(s["result"], "state")
            and type(s["lanes_differ"]) is bool and type(s["escapes"]) is bool)


def _shape_ok(rec) -> bool:
    return (isinstance(rec, dict) and set(rec) == {"sid", "drilled", "begin", "end"}
            and isinstance(rec["sid"], str) and type(rec["drilled"]) is bool
            and _snap_ok(rec["begin"]) and _snap_ok(rec["end"]))


def _dep(snap, sid):
    return (snap["deps"] or {}).get(sid)


def _lane(snap, sid):
    return (snap["lanes"] or {}).get(sid)


def _done_lane(ln, verdict: str = "good") -> bool:
    return ln is not None and ln["fin"] == "true" and ln["verdict"] == verdict


def _facts(begin, end) -> dict:
    """What the rows ask of the whole snapshots, read once for all slices: the starts of each slice in the begin markers
    (old) and in the new ones (new), and whether DT09 (markers_off) or DT11 (contradicts) holds for every slice."""
    had, base = set(begin["markers"]), begin["deps"] or {}
    old, new = ([MARKER_RE.fullmatch(n) for n in names]
                for names in (begin["markers"], [n for n in end["markers"] if n not in had]))
    return {"old": Counter(m.group(1) for m in old if m), "new": Counter(m.group(1) for m in new if m),
            # the conveyor deletes no marker: one that is gone means the end list is not the whole list
            "markers_off": not (all(old) and all(new) and had <= set(end["markers"]) and all(m.group(1) in base for m in new)),
            "contradicts": any((_dep(end, k), ln["verdict"]) in (("done", "bad"), ("blocked", "good"))
                               for k, ln in (end["lanes"] or {}).items())}


def _off(snap) -> bool:
    """The switch is proven off (DT16)."""
    return snap["switch"] == "conveyor"


def not_open(snap, sid: str) -> str:
    """Why this snapshot does not prove that the switch is off while sid is unfinished, or "". Finished by the facts of
    DT01 and DT02, the deps state and the lane: both must be there and say open, what is lost or odd proves nothing."""
    dep, ln = _dep(snap, sid), _lane(snap, sid)
    if not _off(snap):
        return f"the switch is not proven off ({snap['switch']})"
    if snap["unreadable"] or snap["dangling"] or snap["escapes"] or snap["lanes_differ"]:
        return (f"the live state could not be read whole (unreadable {snap['unreadable']}, dangling {snap['dangling']}, "
                f"escapes {snap['escapes']}, lanes differ {snap['lanes_differ']})")
    if dep not in OPEN_DEP:
        return f"{sid} is {dep or 'absent'} in deps.json"
    if ln is None:
        return f"{sid} has no lane in lanes.json"
    return "" if ln["fin"] in OPEN_FIN else f"the lane of {sid} is not open (finished {ln['fin']}, verdict {ln['verdict']})"


def _held_by(rec, snaps=("begin", "end")) -> list:
    return [v for s in snaps for k in ("claim", "lease", "result")
            if (v := rec[s][k]) is not None and v["slice_id"] == rec["sid"]]


def _outcome(rec) -> str:
    """The old drill's outcome (43739dd:564-569): the drilled epoch's claim_result, else a terminal deps state."""
    sid, claim, res = rec["sid"], rec["begin"]["claim"], rec["end"]["result"]
    if claim is not None and res is not None and claim["slice_id"] == res["slice_id"] == sid \
            and res["epoch"] == claim["epoch"]:
        return "started" if res["state"] == "started" else "refused"
    dep = _dep(rec["end"], rec["sid"])
    return dep if dep in ("done", "blocked") else "unknown"


def _open(rec) -> bool:
    return _dep(rec["begin"], rec["sid"]) in OPEN_DEP


def _fresh(rec) -> bool:
    """False when the begin lane had already finished: only a lane with another id proves anything new since begin."""
    old, ln = _lane(rec["begin"], rec["sid"]), _lane(rec["end"], rec["sid"])
    return (old is None or old["fin"] in OPEN_FIN  # any other value may be a finish: not proven open
            or (ln is not None and isinstance(ln["id"], str) and ln["id"] != old["id"]))


@_pred("DT01")
def _dt01(rec) -> bool:
    ln, held, dep = _lane(rec["end"], rec["sid"]), _held_by(rec), _dep(rec["end"], rec["sid"])
    return (_open(rec) and _fresh(rec) and dep is not None and (dep == "done" or _done_lane(ln))
            and (ln is None or (_done_lane(ln) and bool(ln["id"]))) and len({v["epoch"] for v in held}) <= 1
            and len({v["owner"] for v in held if "owner" in v}) <= 1)


@_pred("DT02")
def _dt02(rec) -> bool:
    dep = _dep(rec["end"], rec["sid"])
    return _open(rec) and _fresh(rec) and (dep == "blocked" or (
        rec["end"]["deps"] is not None and _done_lane(_lane(rec["end"], rec["sid"]), "bad") and dep != "done"))


@_pred("DT03")
def _dt03(rec) -> bool:
    end, dep = rec["end"], _dep(rec["end"], rec["sid"])
    if end["deps"] is None or end["lanes"] is None or end["lanes_differ"]:  # an unread or torn record proves no absence
        return False
    return (_open(rec) and _lane(end, rec["sid"]) is None and dep != "done"
            and (dep is None or rec["drilled"]))


@_pred("DT04")
def _dt04(rec) -> bool:
    ln = _lane(rec["end"], rec["sid"])  # N6 is not ticked after the flip: deps keeps pending, the lane tells the end
    return (_dep(rec["begin"], rec["sid"]) == "pending" == _dep(rec["end"], rec["sid"])
            and not (_done_lane(ln) or _done_lane(ln, "bad")))


@_pred("DT05")
def _dt05(rec) -> bool:
    ln = _lane(rec["end"], rec["sid"])
    return (_dep(rec["begin"], rec["sid"]) == "started" and _dep(rec["end"], rec["sid"]) in ("started", "pending")
            and (ln is None or ln["fin"] != "true"))


@_pred("DT06")
def _dt06(rec) -> bool:
    held = _held_by(rec)
    return len({v["epoch"] for v in held}) > 1 or len({v["owner"] for v in held if "owner" in v}) > 1


@_pred("DT07")
def _dt07(rec) -> bool:
    new = rec["new"][rec["sid"]]
    ran = rec["drilled"] or _lane(rec["begin"], rec["sid"]) is not None  # a begin lane is one start, marker or not
    counted = rec["drilled"] or _dep(rec["begin"], rec["sid"]) is not None  # outside the baseline a start is DT09
    return counted and new > 0 and max(rec["old"][rec["sid"]], int(ran)) + new >= 2


@_pred("DT08")
def _dt08(rec) -> bool:
    b, e = _lane(rec["begin"], rec["sid"]), _lane(rec["end"], rec["sid"])
    return rec["drilled"] and b is not None and bool(b["id"]) and e is not None and e["id"] != b["id"]


@_pred("DT09")
def _dt09(rec) -> bool:
    if rec["markers_off"]:
        return True
    b, e = _lane(rec["begin"], rec["sid"]), _lane(rec["end"], rec["sid"])
    if rec["drilled"] or e is None or rec["new"][rec["sid"]]:  # drilled: DT08's FAIL must survive
        return False
    if b is None:  # one counted start: begin fell between the marker write and the lane record
        return not (_open(rec) and rec["old"][rec["sid"]])
    return b["id"] != e["id"] or (not e["id"] and b["fin"] != "true")


@_pred("DT10")
def _dt10(rec) -> bool:
    return any(r is not None and (r["slice_id"] == "" or r["state"] == "")
               for r in (rec["begin"]["result"], rec["end"]["result"]))


@_pred("DT11")
def _dt11(rec) -> bool:
    return rec["contradicts"]  # any slice: a contradiction anywhere in the end records proves nothing


@_pred("DT12")
def _dt12(rec) -> bool:
    return bool(rec["begin"]["unreadable"] or rec["end"]["unreadable"])


@_pred("DT13")
def _dt13(rec) -> bool:
    b = _dep(rec["begin"], rec["sid"])
    return (b in ("done", "blocked") and _dep(rec["end"], rec["sid"]) == b and not rec["new"][rec["sid"]]
            and {v["epoch"] for v in _held_by(rec, ("end",))} <= {v["epoch"] for v in _held_by(rec, ("begin",))})


@_pred("DT14")
def _dt14(rec) -> bool:
    return not rec["begin"]["deps"]


@_pred("DT15")
def _dt15(rec) -> bool:
    ln = _lane(rec["end"], rec["sid"])
    return ln is not None and ln["fin"] not in ("true", "missing")


@_pred("DT16")
def _dt16(rec) -> bool:
    return rec["begin"]["switch"] != "N6" or not _off(rec["end"])


@_pred("DT17")
def _dt17(rec) -> bool:
    if not rec["drilled"]:
        return False
    b, sid = rec["begin"], rec["sid"]
    ln, claim, res = _lane(b, sid), b["claim"], b["result"]
    held = (claim is not None and res is not None and claim["slice_id"] == res["slice_id"] == sid
            and claim["epoch"] == res["epoch"] and res["state"] == "started")
    return _dep(b, sid) != "started" or ln is None or ln["fin"] not in OPEN_FIN or not ln["id"] or not held


@_pred("DT18")
def _dt18(rec) -> bool:
    return rec["drilled"] and _outcome(rec) not in ("started", "done", "blocked")


@_pred("DT19")
def _dt19(rec) -> bool:
    return rec["begin"]["lanes_differ"] or rec["end"]["lanes_differ"]


@_pred("DT20")
def _dt20(rec) -> bool:
    return bool(rec["begin"]["dangling"] or rec["end"]["dangling"] or rec["begin"]["escapes"] or rec["end"]["escapes"])


@_pred("DT21")
def _dt21(rec) -> bool:
    return not any(PRED[r["id"]](rec) for r in ROWS[:-1])


def _parity(rows, preds) -> None:
    """Every row has exactly one predicate and every predicate a row."""
    want, got = [r["id"] for r in rows], set(preds)
    if len(set(want)) != len(want) or set(want) != got:
        raise RuntimeError(f"rows without a predicate {sorted(set(want) - got)}, "
                           f"predicates without a row {sorted(got - set(want))}")


_parity(ROWS, PRED)


def classify(rec) -> list:
    """The ids of the rows a slice record matches, in table order; DT21 alone when none or the record is malformed."""
    if not _shape_ok(rec):
        return ["DT21"]
    return _matches({**rec, **_facts(rec["begin"], rec["end"])})


def _matches(rec) -> list:
    return [r["id"] for r in ROWS if PRED[r["id"]](rec)]


def classify_all(begin, end, sids, drilled: str) -> dict:
    """{sid: classify of its record} over one pair of snapshots, which are checked and indexed once, not once a slice."""
    if not (_snap_ok(begin) and _snap_ok(end)):
        return {s: ["DT21"] for s in sids}
    facts = _facts(begin, end)
    return {s: _matches({"sid": s, "drilled": s == drilled, "begin": begin, "end": end, **facts}) for s in sids}


def outcomes(ids) -> list:
    by_id = {r["id"]: r["outcome"] for r in ROWS}
    return [by_id[i] for i in ids]
