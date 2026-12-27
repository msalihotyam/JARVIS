"""N6-WIRE2: the LIMITED-phase caller of the N6 decision code (N6_KIT Phase 2).

One ``tick`` runs at most one T1 slice end to end on its worktree branch:
n6_deps.pick (read-only; T1, not INT, not known to the conveyor) ->
n6_lease.acquire -> supervise (breaker) -> switch, conveyor and lease re-check ->
n6_next marks it started -> the injected runner -> n6_record_finish +
n6_deps.record -> release -> page.

Behind build/n6/LIMITED_ON, default OFF: with the file absent (or the conveyor's
PAUSE present) a tick does nothing at all. Nothing here creates LIMITED_ON.

Fallback (N6-WIRE2FIX): nothing is marked started before the lease is held, so
a refused lease, a breaker hold or LIMITED_ON going off leaves deps.json as it
was. The conveyor skips a slice under a live N6 lease, holds everything while
lease.json is unreadable and holds the lease's OS lock while it dispatches, so
N6 and the conveyor never both start one slice; N6 also never takes a slice the
conveyor recorded (lanes.json, inbox/started). A tick releases its lease in
every path (finally); a crashed tick's lease expires after ``ttl_s``, which
must be at least the runner's wall cap. T2, INT, push and cleanup stay with the
conveyor: an INT flag or INT name excludes a slice, and an unknown or raising
tier counts as not T1.

N6-WIRE2FIX2 (O77 option B): the conveyor stays the only launcher. In production
the runner is ``write_claim``: the pick is written to build/n6/claim.json and the
lease is kept live; the conveyor's next pass starts it through its own start()
or refuses it, writing build/n6/claim_result.json. The next tick settles the
claim: a refused or expired claim goes back to pending, a started one waits for
the conveyor's lanes.json verdict, then n6_record_finish + n6_deps.record.
A runner that raises after the mark hands the slice back to pending.

N6STOP2B: under the lease, before anything else, ``ports.stop`` (production:
``_stop_check``, jarvis.n6_stop.evaluate over build/n6/kpi.db and the conveyor's
status.json) is consulted. PAUSE hands the slice back; STOP hands it back and
writes build/n6/stop.json {"id", ...}; a raising or unknown verdict hands it
back. While stop.json exists every tick is refused until build/n6/stop_rootcause.md
names its id AND build/n6/stop_go holds exactly that id; an unreadable record
counts as a STOP.

N6DEPDONE1: each tick records the pending deps.json rows whose lane the conveyor
itself finished well as done (``_settle_pending``; their ids in build/n6/settled.json);
every other waiting row stays pending, and ``_held_notes`` says why whenever that
changed (last set in build/n6/held.json).

N6PACELINE1: a pacing line above 100 (the window is older than pace.json "days") counts
as 100, and a tick that hands a slice back or starts nothing although a T1 row is pending
leaves its reason in build/n6/held_reason.json, written once per change (``_tell``).

N6STOPSRC1/2: the stop check leaves an n6 KPI row out only when the event log proves that
the conveyor started that slice itself, or when the row is older than the log (``_starts``);
a slice nobody can tell about is judged. Such a left-out row still stops N6 by a security incident.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import math
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from jarvis import n6_deps, n6_gate, n6_kpi, n6_lease, n6_sensors, n6_stop  # noqa: E402
from jarvis.n6_breaker import BAD, GOOD  # noqa: E402
from jarvis.work_planner import n6_next  # noqa: E402
from jarvis.work_supervisor import DEFAULT_POLICY, Situation, n6_record_finish, supervise  # noqa: E402

OWNER = "n6-limited"
CLAIMED = "claimed"  # a runner's answer: the conveyor will start it (keep the lease)


@dataclass(frozen=True)
class Ports:
    now: Callable[[], float]
    verify: n6_deps.Verify
    tier: Callable[[str], object]
    situation: Callable[[str], Situation]
    run: Callable[[str, n6_lease.Lease], object]  # the lane's final status, e.g. "PASS"
    ttl_s: float  # >= the runner's wall cap; the lease is never renewed here
    page: Callable[[Path], object] | None = None  # e.g. n6_notify.flush over notify.json
    receipt: Callable[[str], object] | None = None  # N6EVT1: the finished run's receipt id (8 hex)
    stop: Callable[[str], object] | None = None  # N6STOP2B: an n6_stop.Verdict; None = no check (tests only)


def _emit(n6: Path, sid: str, run_id: str, start: float, end: float, verdict: str,
          receipt: object) -> list[str]:
    """N6EVT1: the one durable n6_limited record of a slice N6 ran end to end, in the kpi
    store the E8 report reads. No receipt, a malformed one or a repeat (same slice + run)
    writes nothing and says so."""
    if receipt is None:
        return [f"{sid}: no receipt, no n6_limited record"]
    try:
        utc = [datetime.fromtimestamp(x, timezone.utc) for x in (min(start, end), end)]
        n6_kpi.record_limited(n6 / "kpi.db", n6_kpi.LimitedEvent(
            sid, run_id, utc[0], utc[1], verdict, receipt))  # pyright: ignore[reportArgumentType]
    except (n6_kpi.KpiError, sqlite3.Error, OSError, ValueError, TypeError, OverflowError) as exc:
        return [f"{sid}: n6_limited record refused ({str(exc)[:80]})"]
    # N6KPIROW1B (G07): the per-slice end row; lane_count and fix_rounds are not known here, so
    # they stay NULL (missing); tokens come from the usage ledger below (N6KPITOKENS1).
    # A writer failure never fails the run; it is one note.
    # N6KPIROW1BFIX2: backfill first, so every slice (this one included: its event is already
    # in n6_limited_event) gets its first-by-instant row whatever slice emits first after an
    # upgrade; the live write below is then a duplicate, or the fallback when backfill fails.
    notes: list[str] = []
    try:  # its own note, never a run failure
        with contextlib.closing(sqlite3.connect(n6 / "kpi.db")) as connection:
            n6_kpi.backfill_slice_ends(connection)
    except Exception as exc:  # noqa: BLE001
        notes.append(f"{sid}: n6_slice_end backfill failed ({type(exc).__name__})")
    try:
        with contextlib.closing(sqlite3.connect(n6 / "kpi.db")) as connection:
            status = n6_kpi.record_slice_end(connection, slice_id=sid, started_at=min(start, end),
                                             ended_at=end, verdict=verdict).status
    except Exception as exc:  # noqa: BLE001 - the end row is evidence only, never a run failure
        return [*notes, f"{sid}: n6_slice_end record failed ({type(exc).__name__})"]
    if status not in ("written", "duplicate"):
        notes.append(f"{sid}: n6_slice_end record {status}")
    _fill_tokens(n6, sid, end)
    return notes


_USAGE_MAX = 32 * 1024 * 1024  # usage.json also carries the whole sessions list


def _ledger(n6: Path) -> tuple[float, dict[str, object]] | None:
    """(generated_at as epoch s, by_lane) of build/ledger/usage.json, read as n6_shadow_run does;
    unreadable, oversize, not UTF-8, bad JSON, a generated_at that is not a tz-aware ISO string
    or a non-dict by_lane = None (missing)."""
    try:
        with (n6.parent / "ledger" / "usage.json").open("rb") as handle:
            raw = handle.read(_USAGE_MAX + 1)  # CK09: another process writes it; cap before parsing
        if len(raw) > _USAGE_MAX:
            return None
        data = json.loads(raw.decode("utf-8"))
        stamp = datetime.fromisoformat(data["generated_at"])
        at = stamp.timestamp() if stamp.utcoffset() is not None else None
        usage = data.get("by_lane", {})
    except (OSError, UnicodeDecodeError, ValueError, RecursionError, AttributeError, KeyError,
            TypeError, OverflowError, MemoryError):
        return None
    return (at, usage) if at is not None and isinstance(usage, dict) else None


def _lane_tokens(usage: dict[str, object], sid: str) -> int | None:
    """by_lane[sid].total_tokens as a strict int; absent lane or a non-int value = None."""
    entry = usage.get(sid)
    tokens = entry.get("total_tokens") if isinstance(entry, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    return None if isinstance(tokens, bool) or not isinstance(tokens, int) else tokens


def _fill_tokens(n6: Path, sid: str, end: float) -> None:
    """N6KPITOKENS1: fill the end row's NULL tokens; a missing reading stays NULL (never 0) and is
    one stderr line (as n6_shadow_run reports an unreadable ledger), never a run failure. Not in
    the returned notes, so a run without a ledger prints the same tick lines as before.
    N6KPITOKENS1FIX: generated_at is the scan START and fill is once, so a slice is filled only
    from a ledger stamped at or after its last run end (an earlier scan may hold a partial total);
    each emit also fills any other slice whose NULL tokens a fresh ledger now covers."""
    ledger, status = _ledger(n6), "missing"
    try:
        with contextlib.closing(sqlite3.connect(n6 / "kpi.db")) as connection:
            last = n6_kpi.last_run_ends(connection) if ledger else {}
            known = last.get(sid, end)
            last[sid] = None if known is None else max(known, end)  # None: an unreadable run end
            for row in n6_kpi.slice_ends(connection) if ledger else ():
                ran, tokens = last.get(row.slice_id, row.ended_at), _lane_tokens(ledger[1], row.slice_id)
                if row.tokens is not None:
                    status = "duplicate" if row.slice_id == sid else status
                elif ran is not None and max(ran, row.ended_at or ran) <= ledger[0] and tokens is not None:
                    filled = n6_kpi.fill_slice_tokens(connection, row.slice_id, tokens).status
                    status = filled if row.slice_id == sid else status
    except Exception as exc:  # noqa: BLE001 - evidence only, never a run failure
        status = f"failed ({type(exc).__name__})"
    if status == "missing":
        print(f"{sid}: tokens missing (build/ledger/usage.json by_lane)", file=sys.stderr)
    elif status not in ("written", "duplicate"):
        print(f"{sid}: n6_slice_end tokens {status}", file=sys.stderr)


def switch_on(root: Path | str) -> bool:
    root = Path(root)
    return n6_gate.limited_gate(root).on \
        and not (root / "build" / "conveyor" / "PAUSE").exists()


def tick(root: Path | str, ports: Ports) -> list[str]:
    """One LIMITED-phase step, then one page; the notes say what happened. Never raises."""
    n6 = Path(root) / "build" / "n6"
    claim = (n6 / "claim.json").exists()  # an open claim settles even with the switch off
    if not claim and not switch_on(root):
        return []  # OFF: zero N6 actions
    why = _Why()
    try:
        notes = _settle(root, n6, ports, why) if claim else _step(root, n6, ports, why)
    except Exception as exc:
        notes = [f"n6 {'claim ' if claim else ''}held: {type(exc).__name__}"]
        why = _Why(notes[0], sure=True)
    _tell(n6, ports, why)
    if ports.page is not None:
        try:
            ports.page(n6 / "notify.json")
        except Exception as exc:
            notes.append(f"page failed: {type(exc).__name__}")
    return notes


@dataclass
class _Why:
    """N6PACELINE1: why this tick started nothing; reason None = it did, or nothing was asked."""
    reason: str | None = None
    slice_id: str | None = None
    sure: bool = False  # said even when no pending T1 row is found: the tick could not read them

    def hold(self, reason: str) -> str:
        """Nothing started for a reason that is no single slice's; the note is the reason."""
        self.reason, self.slice_id = reason, None
        return reason

    def back(self, sid: str, reason: str) -> str:
        """``sid`` handed back; the note."""
        self.reason, self.slice_id = reason, sid
        return f"{sid}: handed back ({reason})"


def _pending_t1(n6: Path, ports: Ports) -> str | None:
    """The first pending deps.json row N6 could take. Raises when deps.json is unreadable."""
    rows = n6_deps._read(n6 / "deps.json")  # pyright: ignore[reportPrivateUsage]
    return next((str(r["id"]) for r in rows if r["state"] == "pending" and r["int"] is not True
                 and _takes(ports, str(r["id"]), set())), None)


def _tell(n6: Path, ports: Ports, why: _Why) -> None:
    """N6PACELINE1: ``why`` as build/n6/held_reason.json {"at", "slice_id", "reason"}, written only
    when the slice or the reason changed ("at" = epoch s of that change). A damaged last record is
    written again; no failure here ever reaches the tick."""
    if why.reason is None:
        return
    path, sid, sure = n6 / "held_reason.json", why.slice_id, why.sure
    try:
        if sid is None:
            try:
                sid = _pending_t1(n6, ports)
            except Exception:  # noqa: BLE001 - the rows cannot be known: say the reason anyway
                sure = True
            if sid is None and not sure:
                return  # nothing waits: nothing is held
        last = _read_json(path)
        if isinstance(last, dict) and set(last) == {"at", "slice_id", "reason"} \
                and type(last["at"]) is float and math.isfinite(last["at"]) \
                and (last["slice_id"], last["reason"]) == (sid, why.reason):
            return
        _put(path, {"at": float(_now(ports, time.time())), "slice_id": sid, "reason": why.reason})
    except Exception:  # noqa: BLE001 - evidence only, never a tick failure
        return


def _is_t1(tier: object) -> bool:
    return type(tier) is str and tier == "T1"  # exactly the str "T1"; no __eq__ tricks


def _now(ports: Ports, fallback: float) -> float:
    try:
        t = ports.now()
        return t if math.isfinite(t) else fallback
    except Exception:  # a failing clock never keeps the lease from being released
        return fallback


INT_RE = re.compile(r"(?i)^int(?![a-z])")  # the conveyor's INT_RE: an INT-named lane


def _expires(now: object, ttl_s: object) -> float | None:
    """now + ttl_s when both are real numbers and the sum is finite and later than now."""
    if isinstance(now, bool) or isinstance(ttl_s, bool):
        return None
    try:
        t, exp = float(now), float(now + ttl_s)  # pyright: ignore[reportOperatorIssue, reportArgumentType]
    except (OverflowError, TypeError, ValueError):
        return None
    return exp if math.isfinite(t) and math.isfinite(exp) and exp > t else None


def _conveyor_has(root: Path | str, sid: str) -> bool:
    """The conveyor recorded or started ``sid`` (lanes.json key or inbox/started/<ts>-<sid>.md).
    An unreadable lanes.json or started dir counts as yes (fail closed)."""
    conv = Path(root) / "build" / "conveyor"
    try:
        lanes = json.loads((conv / "lanes.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        lanes = {}
    except (OSError, ValueError):
        return True
    if not isinstance(lanes, dict) or sid in lanes:
        return True
    try:
        return any(p.name[16:] == f"{sid}.md" for p in (conv / "inbox" / "started").iterdir())
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _takes(ports: Ports, sid: str, ints: set[str]) -> bool:
    if sid in ints or INT_RE.match(sid):
        return False  # INT (deps flag or name) stays with the conveyor whatever its tier says
    try:
        return _is_t1(ports.tier(sid))
    except Exception:
        return False


_JSON_MAX = 32 * 1024 * 1024  # far above the real backlog.json / lanes.json


def _capped_json(path: Path) -> object:
    """JSON of a file another process writes (CK09): size-capped, strict UTF-8. Raises
    FileNotFoundError when absent, another OSError/ValueError/RecursionError when unreadable."""
    with path.open("rb") as handle:
        raw = handle.read(_JSON_MAX + 1)
    if len(raw) > _JSON_MAX:
        raise ValueError(f"{path.name} oversize")
    return json.loads(raw.decode("utf-8"))


def _backlog(root: Path | str) -> list[dict[str, object]]:
    """The conveyor backlog's slices; [] when there is no backlog. Raises when unreadable."""
    try:
        data = _capped_json(Path(root) / "build" / "conveyor" / "backlog.json")
    except FileNotFoundError:
        return []
    slices = data.get("slices") if isinstance(data, dict) else data
    if not isinstance(slices, list):
        raise ValueError("backlog shape")
    return [s for s in slices if isinstance(s, dict)]


def _lanes(root: Path | str) -> dict[str, object]:
    """The conveyor's lanes.json; {} when absent or unreadable (then nothing is settled)."""
    lanes = _read_json(Path(root) / "build" / "conveyor" / "lanes.json")
    return lanes if isinstance(lanes, dict) else {}


def _word(lane: object) -> str:
    """The status word of a finished lanes.json entry; "" = running or not plain ASCII text."""
    if not isinstance(lane, dict) or lane.get("finished") is not True:
        return ""
    status = lane.get("status")
    word = " ".join(status.split()) if isinstance(status, str) else ""
    return word.upper()[:40] if word.isascii() and word.isprintable() else ""


def _settled(n6: Path) -> list[str] | None:
    """The ids ``_settle_pending`` recorded (settled.json); [] when absent, None = unreadable."""
    ids = _read_json(n6 / "settled.json", [])
    return ids if isinstance(ids, list) and all(isinstance(i, str) for i in ids) else None


def _settle_pending(root: Path | str, deps: Path, now: float) -> list[str]:
    """N6DEPDONE1: record "done" for the pending non-INT rows whose lane the conveyor finished
    with one of its GOOD words. Nothing else is recorded: deps.json's final states cannot be
    taken back, while the conveyor may still heal any other word. Written like deps.json's
    other writes: under the lease's OS lock and with no live lease, else the next tick tries."""
    lease_path = deps.parent / "lease.json"
    with n6_lease._locked(lease_path) as got:  # pyright: ignore[reportPrivateUsage]
        if not got or n6_lease.live_slices(lease_path, now) != frozenset():
            return []
        lanes, known = _lanes(root), _settled(deps.parent)
        rows = n6_deps._read(deps)  # pyright: ignore[reportPrivateUsage]
        ids = [str(r["id"]) for r in rows if r["state"] == "pending" and r["int"] is not True
               and not INT_RE.match(str(r["id"])) and _word(lanes.get(str(r["id"]))) in GOOD]
        if not ids or known is None:
            return []
        try:  # first the id, then the record: backfill never takes the row for an N6 run
            _put(deps.parent / "settled.json", [*known, *(i for i in ids if i not in known)])
        except OSError:
            return []
        for sid in ids:
            n6_deps.record(deps, sid, "done")
    return [f"{sid}: done (finished by the conveyor)" for sid in ids]


def sync_backlog(root: Path | str, deps: Path, now: float | None = None) -> list[str]:
    """N6-LIMIT1: enqueue the backlog's n6-marked T1 non-INT slices deps.json lacks, then
    settle the pending rows the conveyor finished (N6DEPDONE1). ``now`` judges the lease.

    Only dependencies on other n6-marked slices are copied; the rest are the
    conveyor's: its n6_take runs the full slice_hold (depends_on included)."""
    marked = [s for s in _backlog(root) if s.get("n6") is True]
    ids = {s.get("id") for s in marked}
    have = {e["id"] for e in n6_deps._read(deps)}  # pyright: ignore[reportPrivateUsage]
    new = [s for s in marked if isinstance(s.get("id"), str) and s["id"] not in have
           and _is_t1(s.get("tier")) and not INT_RE.match(str(s["id"]))]
    items = [n6_deps.Item(str(s["id"]), tuple(d for d in s.get("depends_on") or () if d in ids))
             for s in new]
    if items:
        n6_deps.enqueue(deps, items)
    return [*(f"{i.slice_id}: queued for N6" for i in items),
            *_settle_pending(root, deps, time.time() if now is None else now)]


def _waiting(root: Path | str, pick: n6_deps.Pick, cands: list[str]) -> tuple[tuple[str, str], ...]:
    """(id, reason) of every pending row N6 does not start now: the pick's held rows and the
    startable ones left out of ``cands`` (said only when a backlog names the others)."""
    lanes, ids = _lanes(root), [s.get("id") for s in _backlog(root)]
    out = dict(pick.held)
    for sid in [s for s, _ in pick.start if s not in cands and ids]:
        mine = sid in ids or _conveyor_has(root, sid)
        out[sid] = "not T1, INT, with the conveyor or lanes.json unreadable" if mine else "row left the backlog"
    for sid, why in out.items():
        dep = why.removeprefix("dependency ").removesuffix(" is pending")
        if sid in lanes:
            word = _word(lanes[sid])
            out[sid] = f"lane finished {word}" if word else "lane has no final status"
            if word in GOOD:
                out[sid] += ", not recorded: INT row, busy lock or unusable settled.json"
        elif why == f"dependency {dep} is pending" and _word(lanes.get(dep)):
            out[sid] = f"dependency {dep} finished {_word(lanes[dep])}"
    return tuple(out.items())


def _held_notes(n6: Path, held: tuple[tuple[str, str], ...]) -> list[str]:
    """One "<id>: held (<reason>)" line per held row when the set differs from the last one
    written (build/n6/held.json), else []. An unreadable last set means "write it"; a failed
    store never hides the lines or stops the tick."""
    path, lines = n6 / "held.json", [f"{sid}: held ({reason})" for sid, reason in held]
    if _read_json(path, []) == sorted(lines):
        return []
    with contextlib.suppress(OSError):
        _put(path, sorted(lines))
    return lines


def _step(root: Path | str, n6: Path, ports: Ports, why: _Why) -> list[str]:
    lease_path, deps = n6 / "lease.json", n6 / "deps.json"
    held = "n6 held: clock or ttl_s not finite and positive"  # a NaN lease poisons all
    t0 = ports.now()
    if _expires(t0, ports.ttl_s) is None:
        return [why.hold(held)]
    sync_backlog(root, deps, t0)  # raises on an unreadable backlog/deps: tick notes it, no pick
    refused = _stopped(n6)
    if refused:
        return [why.hold(refused)]
    if n6_lease.live_slices(lease_path, t0) != frozenset():
        return [why.hold("lease held: nothing started")]
    pick = n6_deps.pick(deps, ports.verify)  # read-only: nothing is marked before the lease
    notes = list(pick.attention)
    if pick.held_all:  # an unreadable deps.json says nothing about its rows
        why.hold("; ".join(notes))
        return notes
    ints = {str(e["id"]) for e in n6_deps._read(deps) if e["int"] is True}  # pyright: ignore[reportPrivateUsage]
    cands = [s for s, _ in pick.start if _takes(ports, s, ints) and not _conveyor_has(root, s)]
    waiting = _waiting(root, pick, cands)
    notes += _held_notes(n6, waiting)
    if not cands:
        why.hold("no startable row")
        for wid, text in waiting:
            if _takes(ports, wid, ints):
                why.slice_id, why.reason = wid, text
                break
        return notes
    sid = cands[0]
    t1 = ports.now()  # fresh: picking and verify may have taken a while
    if _expires(t1, ports.ttl_s) is None:
        return [*notes, why.hold(held)]
    lease = n6_lease.acquire(lease_path, OWNER, sid, ports.ttl_s, t1)
    if lease is None:
        return [*notes, why.hold("lease held: nothing started")]
    ran = marked = kept = False
    try:
        stopped = _consult(n6, ports, sid, t0)  # a raising evaluator lands in except: handed back
        if stopped:
            return [*notes, why.back(sid, stopped)]
        decision = supervise(ports.situation(sid), n6_dir=n6, slice_id=sid)
        if decision.constraint != "any":  # N6 lanes are Claude: non_claude_only holds too
            return [*notes, why.back(sid, decision.rule_id)]
        if not switch_on(root):
            return [*notes, why.back(sid, "switch off")]
        # Under the lease the conveyor cannot start sid (it skips a live lease and holds
        # the lease lock while it dispatches), so this check and the mark are race-free.
        if _conveyor_has(root, sid):
            return [*notes, why.back(sid, "conveyor has it")]
        if not n6_lease.check(lease_path, lease, ports.now()):
            return [*notes, why.back(sid, "lease lost")]
        got = n6_next(n6, ports.verify, allow=lambda s: s == sid, limit=1)
        notes += [a for a in got.attention if a not in notes]
        if sid not in {s for s, _ in got.start}:
            return [*notes, why.back(sid, "not startable")]
        marked = True
        status = ports.run(sid, lease)
        ran = True
        if status == CLAIMED:
            kept = True  # the lease stays live until the conveyor starts or refuses it
            return [*notes, f"{sid}: claimed for the conveyor"]
        verdict = status.strip().upper() if isinstance(status, str) else ""
        if verdict in GOOD | BAD:
            now = _now(ports, t0)
            if not n6_record_finish(n6, sid, verdict, now, now):
                notes.append(f"{sid}: breaker not written")
            n6_deps.record(n6 / "deps.json", sid, "done" if verdict in GOOD else "blocked")
            notes.append(f"{sid}: {verdict}")
            try:
                receipt = ports.receipt(sid) if ports.receipt is not None else None
            except Exception:
                receipt = None
            notes += _emit(n6, sid, str(lease.epoch), t1, now, verdict, receipt)
        else:
            notes.append(f"{sid}: no verdict ({str(status)[:40]})")
    except Exception as exc:
        what = type(exc).__name__
        notes.append(f"{sid}: ran; bookkeeping failed ({what})" if ran else why.back(sid, what))
        if marked and not ran:  # N6-WIRE2FIX2: a raising runner never strands it started
            try:
                n6_deps.hand_back(deps, sid)
            except Exception as exc2:
                notes.append(f"{sid}: stays started ({type(exc2).__name__})")
    finally:
        if not kept and not n6_lease.release(lease_path, lease, _now(ports, t0)):
            notes.append(f"{sid}: lease lost mid-run")
    return notes


def _put(path: Path, data: object) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def write_claim(n6: Path, lease: n6_lease.Lease) -> str:
    """The production runner (O77 B): hand the pick to the conveyor as build/n6/claim.json."""
    _put(n6 / "claim.json", dataclasses.asdict(lease))
    return CLAIMED


def _drop(*paths: Path) -> None:
    for p in paths:
        with contextlib.suppress(FileNotFoundError):
            p.unlink()


def _settle(root: Path | str, n6: Path, ports: Ports, why: _Why) -> list[str]:
    """The open claim: wait for the conveyor's answer, hand a refused or expired one back
    to pending, record a started one's verdict once the conveyor's lane has finished."""
    claim_path, res_path = n6 / "claim.json", n6 / "claim_result.json"
    lease_path, deps = n6 / "lease.json", n6 / "deps.json"
    lease = n6_lease.Lease(**json.loads(claim_path.read_text(encoding="utf-8")))
    sid = lease.slice_id

    def result() -> dict[str, object] | None:
        try:
            r = json.loads(res_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        ok = isinstance(r, dict) and r.get("epoch") == lease.epoch and r.get("slice_id") == sid
        return r if ok else None  # an older claim's answer is no answer

    res = result()
    if res is None:
        # The conveyor holds this lock from its checks to the inbox/started write, so an
        # expired, unanswered claim it did not start is safe to hand back here.
        with n6_lease._locked(lease_path) as got:  # pyright: ignore[reportPrivateUsage]
            if not got or result() is not None or n6_lease.check(lease_path, lease, ports.now()) \
                    or _conveyor_has(root, sid):
                return [why.hold(f"{sid}: claim pending")]
            n6_deps.hand_back(deps, sid)
            _drop(claim_path)
        return [why.back(sid, "claim expired")]
    if res.get("state") != "started":
        n6_deps.hand_back(deps, sid)
        n6_lease.release(lease_path, lease, ports.now())
        _drop(claim_path, res_path)
        return [why.back(sid, str(res.get('reason'))[:60])]
    n6_lease.release(lease_path, lease, ports.now())  # started: the lane is the conveyor's now
    lanes = json.loads((Path(root) / "build" / "conveyor" / "lanes.json").read_text(encoding="utf-8"))
    ln = lanes.get(sid) if isinstance(lanes, dict) else None
    if isinstance(ln, dict) and not ln.get("finished"):
        return [why.hold(f"{sid}: running")]
    notes: list[str] = []
    if not isinstance(ln, dict):
        # N6-WIRE2FIX3: the started lane's entry is gone (pruned/removed): finished, verdict
        # unknown. Count it a failure and drop the claim so N6 is never wedged on it.
        verdict, status = "BLOCKED", None
        notes.append(f"attention: {sid} finished unknown (lanes entry gone), recorded as failure")
    else:
        status = ln.get("status")
        verdict = status.strip().upper() if isinstance(status, str) else ""
    if verdict in GOOD | BAD:
        now = ports.now()
        if not n6_record_finish(n6, sid, verdict, now, now):
            notes.append(f"{sid}: breaker not written")
        try:
            n6_deps.record(deps, sid, "done" if verdict in GOOD else "blocked")
        except n6_deps.Unreadable:
            raise
        except ValueError:
            pass  # already final: a second settle never rewrites it
        notes.append(f"{sid}: {verdict}")
        receipt = ln.get("id") if isinstance(ln, dict) else None
        notes += _emit(n6, sid, str(lease.epoch), lease.expires - ports.ttl_s, now, verdict, receipt)
    else:
        notes.append(f"{sid}: no verdict ({str(status)[:40]})")
    _drop(claim_path, res_path)
    return notes


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=60,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _verify(sha: str) -> str | None:
    """The local origin/main SHA when it contains ``sha`` (local refs only, no fetch)."""
    rc = _git("merge-base", "--is-ancestor", sha, "origin/main").returncode
    if rc == 1:
        return None
    if rc != 0:
        raise RuntimeError(f"git merge-base rc {rc}")
    return _git("rev-parse", "origin/main").stdout.strip()


def _tier(sid: str) -> object:
    data = json.loads((ROOT / "build" / "conveyor" / "backlog.json").read_text(encoding="utf-8"))
    slices = data.get("slices") if isinstance(data, dict) else data
    return next(s.get("tier") for s in slices if isinstance(s, dict) and s.get("id") == sid)


_HOLDS = ("paused", "usage_hold", "memory_hold", "outage_hold", "auth_hold", "disk_hold")


def _num(v: object) -> bool:
    return type(v) in (int, float) and math.isfinite(v)  # pyright: ignore[reportArgumentType]


def _sense() -> tuple[float, n6_sensors.Reading]:
    """N6SENSEWIRE1: one host reading and the time it was taken (production sensor port)."""
    return time.time(), n6_sensors.sense()


def _reading(sense: Callable[[], object], now: Callable[[], float]) -> n6_sensors.Reading:
    """A fresh, well-formed Reading, else an all-unknown one (supervise then waits).
    Fresh means taken within MEM_OK_S: n6_sensors has no limit of its own, and it
    is the window the memory hold already trusts. A raising sensor propagates."""
    got, t = sense(), now()
    unknown = n6_sensors.Reading(None, None, None)
    if not (isinstance(got, tuple) and len(got) == 2) or type(got[1]) is not n6_sensors.Reading:
        return unknown
    taken, reading = got
    if not _num(taken) or not _num(t) or not 0 <= t - taken <= n6_sensors.MEM_OK_S:
        return unknown
    return reading


def _situation(sid: str, root: Path | str = ROOT, sense: Callable[[], object] = _sense,
               now: Callable[[], float] = time.time) -> Situation:
    """N6-LIMIT1: the supervisor's view built read-only from the conveyor's status.json
    and PAUSE. Anything unreadable, missing or not exactly "no hold" pauses.
    N6SENSEWIRE1: memory is the injected ``sense`` reading (RAM, commit, disk); a raising
    sensor pauses, a stale or malformed one is unknown and supervise waits."""
    pause = Situation(operator_pause=True)
    conv = Path(root) / "build" / "conveyor"
    try:
        if (conv / "PAUSE").exists():
            return pause
        st = json.loads((conv / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return pause
    if not isinstance(st, dict) or any(st.get(k) is not False for k in _HOLDS) \
            or st.get("breaker") != "closed":
        return pause
    pace, mem = st.get("pace"), st.get("memory")
    used, line = st.get("usage_pct"), pace.get("pace_line") if isinstance(pace, dict) else None
    free = mem.get("free_gb") if isinstance(mem, dict) else None
    # N6PACELINE1: the line is elapsed time / pace.json "days"; past those days the whole week is
    # open. The 95 % hold (n6_stop) and the conveyor's own limit bind as before.
    if _num(line):
        line = min(line, 100)  # pyright: ignore[reportArgumentType]
    # N6BURN1: full_burn has no pacing line by design; its line is the conveyor's own
    # limit_pct hold (which still binds there). Anything else missing -> unknown_line.
    if not _num(line) and isinstance(pace, dict) and pace.get("mode") == "full_burn":
        line = pace.get("limit_pct")
    if not _num(used) or not _num(free):
        return pause
    try:
        reading = _reading(sense, now)
    except Exception:
        return pause
    return Situation(operator_pause=False, policy=DEFAULT_POLICY,
                     quota={"used_pct": used, "line_pct": line if _num(line) else None,
                            "hour": time.localtime().tm_hour},
                     memory=n6_sensors.memory_situation(reading, held=False))


def _read_json(path: Path, absent: object = None) -> object:
    """``_capped_json``, or ``absent`` without the file, or None when it is unreadable."""
    try:
        return _capped_json(path)
    except FileNotFoundError:
        return absent
    except (OSError, ValueError, RecursionError):
        return None


def _stopped(n6: Path) -> str | None:
    """N6STOP2B: a stop record refuses every tick until its root-cause note and operator go exist."""
    rec_path = n6 / "stop.json"
    if not rec_path.exists():
        return None
    rec = _read_json(rec_path)
    sid = rec.get("id") if isinstance(rec, dict) else None
    if not isinstance(sid, str) or not sid.strip():
        return "n6 stopped: stop record unreadable (fix it by hand)"  # corrupt counts as STOP
    try:
        note = (n6 / "stop_rootcause.md").read_text(encoding="utf-8")
    except (OSError, ValueError):
        note = ""
    if sid not in note:
        return "n6 stopped: no root-cause note"
    try:
        go = (n6 / "stop_go").read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        go = ""
    return None if go == sid else "n6 stopped: no operator go for this stop"


def _consult(n6: Path, ports: Ports, sid: str, t0: float) -> str | None:
    """Why the stop check hands ``sid`` back; None = it may start."""
    if ports.stop is None:
        return None
    v = ports.stop(sid)
    if not isinstance(v, n6_stop.Verdict):
        return "n6 stop check: no verdict"
    if v.decision == n6_stop.CONTINUE:
        return None
    if v.decision == n6_stop.PAUSE:
        return f"n6 pause: {v.reason}"
    if v.decision == n6_stop.STOP:
        _put(n6 / "stop.json", {"id": secrets.token_hex(8), "slice_id": sid, "reason": v.reason,
                                "at": _now(ports, t0)})
        return f"n6 stop: {v.reason}"
    return "n6 stop check: no verdict"


def _opened_at(root: Path) -> datetime | None:
    """LIMITED_ON's opened_at as jarvis.n6_gate validated it; None when the gate is off or unreadable."""
    if not n6_gate.limited_gate(root).on:
        return None
    try:  # the gate's own validated read (byte cap, strict JSON); never a second parser
        return n6_gate._check(root)[1]  # pyright: ignore[reportPrivateUsage]
    except Exception:  # noqa: BLE001 - record changed since the gate read: no extra cut
        return None


_EVENTS_MAX = 256 * 1024 * 1024  # events.jsonl grows for ever (19 MB in its first 11 weeks)


def _log_start(ts: object) -> datetime | None:
    """The conveyor's own ``iso`` stamp (local time, whole seconds); None for any other form."""
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S").astimezone()  # pyright: ignore[reportArgumentType]
    except (TypeError, ValueError, OSError):  # OSError: a year Windows cannot place
        return None


def _starts(path: Path, cut: datetime | None = None) -> tuple[set[str], set[str], datetime | None] | None:
    """Who started each slice, from the dispatch lines of events.jsonl: (slices with a whole line
    that is not N6's, slices with a line that is N6's or that nobody can tell, time of the first
    event). A slice in neither set has no dispatch line. None = no slice can be told: the file is
    missing, unreadable or over the cap, one line is damaged, odd or cut, or a line that may be
    N6's names a lane that is no slice. Only the NUL fill a crashed append leaves in front of a
    whole line is dropped, as n6_shadow_run does; in front of the first line it may hide an older
    event, so no first time. The fill stands where lines were lost: at the end of the log, or when
    the event after it is not proved to be from before ``cut``, no slice can be told."""
    plain: set[str] = set()
    judged: set[str] = set()
    first: datetime | None = None
    objects: list[list[tuple[str, object]]] = []

    def keep(pairs: list[tuple[str, object]]) -> dict[str, object]:
        objects.append(pairs)
        return dict(pairs)

    left, start, lost = _EVENTS_MAX, True, False
    try:
        with open(path, "rb") as f:
            while raw := f.readline(left + 1):  # the bytes read are capped: the log may grow meanwhile
                left -= len(raw)
                if left < 0 or raw[-1:] != b"\n":  # no line end: the log was cut here
                    return None
                at_start, start = start, False
                lost = lost or raw[:1] == b"\0"
                line = raw.lstrip(b"\0").strip()
                if not line:
                    continue
                objects.clear()
                ev = json.loads(line.decode("utf-8"), object_pairs_hook=keep)
                if type(ev) is not dict or type(ev.get("event")) is not str:
                    return None
                twice = any(len(dict(pairs)) < len(pairs) for pairs in objects)
                if lost and cut is not None:
                    after = None if twice else _log_start(ev.get("ts"))
                    if after is None or after > cut:
                        return None
                lost = False
                if at_start and raw[:1] == b"{" and not twice:
                    first = _log_start(ev.get("ts"))
                top = objects[-1]  # the hook sees the outermost object last
                if ("event", "dispatch") not in top:
                    continue
                n6 = ev.get("n6", False)
                if n6 is not None and type(n6) is not bool:
                    return None
                named = [v for k, v in top if k == "lane"]
                lanes = {v for v in named if type(v) is str
                         and n6_kpi._SLICE_ID.fullmatch(v)}  # pyright: ignore[reportPrivateUsage]
                if n6 is False and not twice:
                    plain |= lanes
                elif named and all(type(v) is str and v in lanes for v in named):
                    judged |= lanes
                else:
                    return None
    except (OSError, ValueError, RecursionError):  # ValueError: bad JSON or UTF-8
        return None
    return None if lost else (plain, judged, first)


def _stop_inputs(root: Path | str = ROOT) -> dict[str, object]:
    """The evaluator's inputs from the real state; never None. Unreadable status raises (no start)."""
    root = Path(root)
    n6, kpi = root / "build" / "n6", root / "build" / "n6" / "kpi.db"
    rows = list(n6_kpi.rows(kpi)) if kpi.exists() else []  # exists(): sqlite3.connect creates files
    done = sorted(n6_kpi.limited_events(kpi), key=lambda e: e.ended_at) if kpi.exists() else []
    st = _read_json(root / "build" / "conveyor" / "status.json")
    usage = st.get("usage_pct") if isinstance(st, dict) else None
    if not _num(usage):
        raise ValueError("status.json usage_pct unreadable")
    # shortcut: lifetime quota_tokens share, not weekly, and limited-run tokens are not attributed
    # to n6 (n6_shadow_run writes 0 for n6 rows); upgrade when a weekly N6 token count exists.
    total = sum(r.quota_tokens for r in rows)
    share = 100.0 * sum(r.quota_tokens for r in rows if r.source == "n6") / total if total else 0.0
    # N6STOPSRC1: stops 717c5443 and c546c5b8 judged shadow rows of lanes N6 never ran; the group
    # gate counts those. A limited event is a second proof that N6 ran the slice. N6STOPSRC2: a slice
    # is left out only on proof; without a dispatch line only if its row is older than the log
    # (a row is written after its slice ended, so the slice ended before the log began).
    # A cleared stop (gate passed) only re-judges evidence newer than it; else an old row re-STOPs forever.
    # K225-1: nor is evidence from before LIMITED opened judged (stop 717c5443 fired on shadow rows).
    rec = _read_json(n6 / "stop.json")
    at = rec.get("at") if isinstance(rec, dict) else None
    cuts = [datetime.fromtimestamp(at, timezone.utc)] if _num(at) else []  # pyright: ignore[reportArgumentType]
    opened = _opened_at(root)
    if opened is not None:
        cuts.append(opened)
    cut = max(cuts, default=None)
    starts = _starts(root / "build" / "conveyor" / "events.jsonl", cut)
    if starts is not None:
        plain, judged, first = starts
        judged |= {e.slice_id for e in done}
        rows = [r for r in rows if r.source != "n6" or r.slice_id in judged or r.security_incidents > 0
                or not (r.slice_id in plain or (first is not None and r.recorded_at < first))]
    if cut is not None:
        rows = [r for r in rows if r.recorded_at > cut]
        done = [e for e in done if e.ended_at > cut]
    events = [n6_stop.Event("pass" if e.verdict in GOOD else "blocked", "n6")
              for e in done if e.verdict in GOOD | BAD]
    return {"rows": rows, "events": events, "usage_pct": usage, "n6_share_pct": min(share, 100.0)}


def _stop_check(sid: str, root: Path | str = ROOT) -> n6_stop.Verdict:
    return n6_stop.evaluate(**_stop_inputs(root))  # pyright: ignore[reportArgumentType]


def backfill(root: Path | str = ROOT) -> list[str]:
    """N6EVT1, read-only: every past N6 slice (deps.json done/blocked) marked "evidenced <receipt>"
    only when an N6 dispatch event, its finished lanes.json entry and the recorded state all
    agree on one well-formed receipt. Never invents a record, never opens the kpi store.
    Rows the settle recorded (settled.json) and N6 never dispatched are no N6 slices: left out."""
    root = Path(root)
    deps, conv = _read_json(root / "build" / "n6" / "deps.json"), root / "build" / "conveyor"
    entries = deps.get("backlog") if isinstance(deps, dict) else None
    lanes = _read_json(conv / "lanes.json")
    lanes = lanes if isinstance(lanes, dict) else {}
    dispatched: dict[str, object] = {}
    try:
        with open(conv / "events.jsonl", encoding="utf-8") as f:
            for line in f:
                with contextlib.suppress(ValueError):
                    ev = json.loads(line)
                    if isinstance(ev, dict) and ev.get("event") == "dispatch" and ev.get("n6") is True:
                        dispatched[str(ev.get("lane"))] = ev.get("id")  # the latest dispatch wins
    except OSError:
        pass
    out: list[str] = []
    done = [e for e in entries or [] if isinstance(e, dict) and e.get("state") in ("done", "blocked")]
    settled = _settled(root / "build" / "n6")
    if settled is None:
        out.append("settled.json unreadable: rows the conveyor finished are counted too")
    ran = [e for e in done if e.get("id") not in (settled or []) or str(e.get("id")) in dispatched]
    if len(ran) < len(done):
        out.append(f"SETTLED: {len(done) - len(ran)} left out (finished by the conveyor, not run by N6)")
    done, good = ran, 0
    for e in done:
        sid, rid = str(e.get("id")), dispatched.get(str(e.get("id")))
        ln = lanes.get(sid)
        status = ln.get("status") if isinstance(ln, dict) else None
        want = GOOD if e.get("state") == "done" else BAD
        if sid not in dispatched:
            why = "no N6 dispatch event"
        elif not isinstance(rid, str) or not n6_kpi.RECEIPT_ID.fullmatch(rid):
            why = "malformed receipt"
        elif not isinstance(ln, dict):
            why = "no lanes entry"
        elif ln.get("id") != rid:
            why = "receipt mismatch"
        elif not ln.get("finished"):
            why = "not finished"
        elif not isinstance(status, str) or status.strip().upper() not in want:
            why = "verdict mismatch"
        else:
            good += 1
            out.append(f"{sid}: evidenced {rid}")
            continue
        out.append(f"{sid}: not evidenced ({why})")
    return [*out, f"EVIDENCED: {good} of {len(done)}"]


def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="N6 LIMITED tick, or the read-only evidence backfill")
    parser.add_argument("--backfill", action="store_true", help="list past N6 slices, evidenced or not")
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args(argv if argv is not None else [])
    if args.backfill:
        for line in backfill(args.root):
            print(line)
        return 0
    n6 = ROOT / "build" / "n6"
    if not switch_on(ROOT) and not (n6 / "claim.json").exists():
        print("N6 LIMITED is off (build/n6/LIMITED_ON absent): nothing done")
        return 0
    # ponytail: no phone send wired (page=None); n6_notify.flush when the LIMITED phase wants it.
    ports = Ports(now=time.time, verify=_verify, tier=_tier, situation=_situation,
                  run=lambda sid, lease: write_claim(n6, lease), ttl_s=900.0, stop=_stop_check)
    for note in tick(ROOT, ports):
        print(note)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
