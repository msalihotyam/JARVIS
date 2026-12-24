# pyright: strict
"""N6 G28: read-only presence signal and power proposal (R10), shadow only.

Mirrors the conveyor's CONV6 presence model (scripts/conveyor.py sense_presence)
without acting on anything:

- Inputs are injected: idle seconds (the GetLastInputInfo reader is a later
  slice), the pace.json mapping, the clock as epoch seconds, and the prior state.
- idle >= away_after_min*60 -> raw away; idle < PRESENT_IDLE_S -> raw present;
  in between -> raw = current state (dead band, clears any pending change).
- A change counts only once the new raw state has held PRESENCE_HOLD_S: one
  switch per presence change, no flapping inside the hold or the dead band.
- Unknown or malformed input (idle, clock, pace, state) -> typed "unknown" with
  no lane target; presence is kept and a pending change dropped (a hold never
  spans an unseen read). The conveyor instead counts an unreadable idle as
  present; N6 never guesses. A pace.json the conveyor's load_pace rejects is
  unknown here (the conveyor then paces from its defaults).
- Lane target = pace max_lanes, else lanes_<presence> (as the conveyor's pace).
- Power: only a PowerProposal record (plan from POWER_PLANS) that always
  needs approval. A PowerGate runs an injected executor (tests: a fake) only
  with a one-time PowerApproval, power_switch on, and an own active plan
  (power_skip_reason, fail closed); no executor -> refused. A failure is an
  attention result, never retried. own_tree only selects the lane's own pids.
  Nothing here switches a plan, sets a priority, reads the OS, writes a file,
  or reads the wall clock. Not wired into the conveyor.
"""

from __future__ import annotations

import math
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import cast

PRESENT, AWAY, UNKNOWN = "present", "away", "unknown"
STATES = (PRESENT, AWAY)
# Copied from scripts/conveyor.py (not importable, must not be wired); a test pins them.
PRESENT_IDLE_S = 60
PRESENCE_HOLD_S = 120
MAX_LANES_CAP = 12
CODEX_MAX_CAP = 8
JULES_MAX_CAP = 8
PACE_DEFAULTS: dict[str, object] = {
    "lanes_present": 3, "lanes_away": 5, "away_after_min": 10, "power_switch": False}
POWER_PLANS = {PRESENT: "JarvisWatch", AWAY: "JarvisFocus"}  # the allowlist
# Active plans the switch may override (GUIDs), the default bag/skip plans, the session image.
POWER_OWN_PLANS = ("4a7c2e19-5b3d-4f81-9e26-0c8d1f3ab206", "e5d81c47-2a96-4b0f-8c13-7f4e9b62d207",
                   "381b4222-f694-41f0-9685-ff5bb260df2e", "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c",
                   "a1841308-3d13-4a3e-89ab-cb1d8a2d0e9c")
POWER_SKIP_PLANS = ("9b1e4f52-2c7d-4a8e-b6f3-1d0a7c55b205", "LaptopControl - Çanta")
SESSION_EXE = "claude.exe"
KEEP_MAX = 30
POSITIVE_KEYS = ("days", "reset_alert_pct", "full_burn_limit_pct", "min_free_mem_gb",
                 "max_commit_pct", "blocked_nudge_min")
VERDICTS = ("agree", "disagree", "unknown")


def _number(value: object) -> float | None:
    """A finite number >= 0, else None (bool, str, NaN, inf, negatives and huge ints fail)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        v = float(value)
    except OverflowError:  # an int past float range
        return None
    return v if math.isfinite(v) and v >= 0 else None


def _lanes(value: object, low: int) -> int | None:
    """A pace lane key as the conveyor reads it: number, int(), clamped to low..cap."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or \
            (isinstance(value, float) and not math.isfinite(value)):
        return None
    return min(MAX_LANES_CAP, max(low, int(value)))


def _words(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(a, str) and a for a in cast("list[object]", value))


def _int_in(p: dict[str, object], key: str, top: int) -> bool:
    v = p.get(key, 0)
    return not isinstance(v, bool) and isinstance(v, int) and 0 <= v <= top


def _conveyor_rejects(p: dict[str, object]) -> bool:
    """load_pace's checks on the other keys: on any, it drops the whole file for its defaults."""
    cv, cmd = p.get("claude_version"), p.get("power_switch_cmd", [])
    if cv is not None and (not isinstance(cv, str) or not cv.strip() or cv != cv.strip()):
        return True
    for k in POSITIVE_KEYS:
        v = p.get(k, 1)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
            return True
    if not _int_in(p, "codex_max", CODEX_MAX_CAP) or not _int_in(p, "jules_max", JULES_MAX_CAP) or \
            not _int_in(p, "salih_keep_pct", KEEP_MAX) or \
            not isinstance(p.get("salih_keep_window", ""), str) or \
            not _words(cmd) or (p["power_switch"] and not cmd) or \
            not _words(p.get("power_switch_query_cmd", ["q"])) or \
            p.get("power_switch_query_cmd") == [] or \
            not _words(p.get("power_switch_skip_plans", [])) or \
            not isinstance(p.get("autofix_fable", False), bool):
        return True
    mode = p.get("mode", "full_burn")
    if mode == "paced":
        try:
            datetime.fromisoformat(cast(str, p.get("window_start"))).timestamp()
        except (TypeError, ValueError, OverflowError, OSError):
            return True
    return mode not in ("full_burn", "paced")


@dataclass(frozen=True)
class Pace:
    """The presence part of pace.json."""

    lanes_present: int
    lanes_away: int
    away_after_min: float
    max_lanes: int | None = None
    power_switch: bool = False
    skip_plans: tuple[str, ...] = POWER_SKIP_PLANS  # pace power_switch_skip_plans


def read_pace(raw: object) -> Pace | None:
    """Pace from a pace.json mapping; None (= unknown) when the conveyor would reject it.

    A missing key takes the conveyor default; a present but malformed key -> None.
    """
    if not isinstance(raw, dict):
        return None
    p = {**PACE_DEFAULTS, **cast("dict[str, object]", raw)}
    away = _number(p["away_after_min"])
    present, gone = _lanes(p["lanes_present"], 1), _lanes(p["lanes_away"], 1)
    top = _lanes(p["max_lanes"], 1) if "max_lanes" in p else None
    if away is None or away <= 0 or present is None or gone is None or \
            ("max_lanes" in p and top is None) or not isinstance(p["power_switch"], bool) or \
            _conveyor_rejects(p):
        return None
    if "min_lanes" in p:  # the conveyor rejects the whole file on a bad min_lanes
        low = p["min_lanes"]
        floor = _lanes(low, 0 if low == 0 else 1)
        if floor is None or floor > (top if top is not None else MAX_LANES_CAP):
            return None
    skip = cast("list[str]", p.get("power_switch_skip_plans", list(POWER_SKIP_PLANS)))
    return Pace(present, gone, away, top, p["power_switch"], tuple(skip))


def lane_target(presence: str, pace: Pace | None) -> int | None:
    """The lane count pace gives for this presence; None when unknown."""
    if pace is None or presence not in STATES:
        return None
    return pace.max_lanes or (pace.lanes_present if presence == PRESENT else pace.lanes_away)


@dataclass(frozen=True)
class State:
    """Hysteresis state. The conveyor starts present and never persists it."""

    presence: str = PRESENT
    pending: str | None = None
    pending_since: float | None = None


def _valid(state: object) -> bool:
    if not isinstance(state, State) or state.presence not in STATES:
        return False
    if state.pending is None:
        return state.pending_since is None
    return state.pending in STATES and state.pending != state.presence and \
        _number(state.pending_since) is not None


@dataclass(frozen=True)
class Signal:
    """One read: presence present|away|unknown; changed only on the counted switch."""

    presence: str
    changed: bool = False
    was: str | None = None
    lane_target: int | None = None
    reason: str = ""  # why unknown: "state" | "pace" | "idle" | "clock"


def _unknown(state: State, reason: str) -> tuple[Signal, State]:
    """Presence kept; a pending change is dropped, so a hold never spans an unseen read."""
    return Signal(UNKNOWN, reason=reason), State(state.presence)


def sense(state: State, idle_s: object, pace: Pace | None, now: object) -> tuple[Signal, State]:
    """One presence read (the conveyor's sense_presence, minus every side effect)."""
    if not _valid(state):  # returned as is: stays unknown until the caller reseeds
        return Signal(UNKNOWN, reason="state"), state
    if pace is None:
        return _unknown(state, "pace")
    idle, t = _number(idle_s), _number(now)
    if idle is None:
        return _unknown(state, "idle")
    if t is None or (state.pending_since is not None and t < state.pending_since):
        return _unknown(state, "clock")
    if idle >= pace.away_after_min * 60:
        raw = AWAY
    elif idle < PRESENT_IDLE_S:
        raw = PRESENT
    else:
        raw = state.presence
    if raw == state.presence:
        return Signal(raw, lane_target=lane_target(raw, pace)), State(raw)
    if state.pending != raw:
        state = State(state.presence, raw, t)
    if t - cast(float, state.pending_since) < PRESENCE_HOLD_S:
        return Signal(state.presence, lane_target=lane_target(state.presence, pace)), state
    return Signal(raw, True, state.presence, lane_target(raw, pace)), State(raw)


def state_from_events(events: Iterable[object]) -> State | None:
    """Seed from the conveyor's last "presence" event (present when none); None if malformed.

    Gap: the conveyor restarts at present without an event, so a seed of away can be stale.
    """
    presence = PRESENT
    for rec in events:
        if not isinstance(rec, dict):
            return None
        r = cast("dict[str, object]", rec)
        if r.get("event") != "presence":
            continue
        if r.get("state") not in STATES or r.get("was") not in STATES or r["state"] == r["was"]:
            return None
        presence = cast(str, r["state"])
    return State(presence)


@dataclass(frozen=True)
class PowerProposal:
    """A plan switch for a human to approve. Never executed; the plan is allowlisted."""

    presence: str
    plan: str
    would_switch: bool  # pace power_switch: the conveyor itself switches only when true
    needs_approval: bool = field(default=True, init=False)

    def __post_init__(self) -> None:
        if self.presence not in STATES or POWER_PLANS[self.presence] != self.plan:
            raise ValueError(f"plan {self.plan!r} not allowlisted for {self.presence!r}")


def propose_power(signal: Signal, pace: Pace | None) -> PowerProposal | None:
    """A proposal on a counted switch to present/away only; None otherwise or when unknown."""
    if pace is None or not signal.changed or signal.presence not in STATES:
        return None
    return PowerProposal(signal.presence, POWER_PLANS[signal.presence], pace.power_switch)


UNREADABLE, BAG, UNKNOWN_PLAN = (
    "active profile unreadable", "bag profile active", "unknown active profile")


def power_skip_reason(rc: object, output: object, pace: Pace | None) -> str | None:
    """The conveyor's power_skip_reason over its query's (rc, output): None only when the
    active plan is an own one; else why not to switch (fail closed). Never raises."""
    plans = cast(object, pace.skip_plans) if isinstance(pace, Pace) else None
    if not isinstance(plans, tuple) or not all(
            isinstance(s, str) for s in cast("tuple[object, ...]", plans)):
        return "pace unknown"  # Pace fields are unchecked: a bad skip list fails closed
    if isinstance(rc, bool) or not isinstance(rc, int) or rc != 0 or not isinstance(output, str):
        return UNREADABLE
    text = str.casefold(output)
    if not text.strip():
        return UNREADABLE
    if any(str.casefold(s) in text for s in cast("tuple[str, ...]", plans)):
        return BAG
    if not any(s.casefold() in text for s in POWER_OWN_PLANS):
        return UNKNOWN_PLAN
    return None


@dataclass(frozen=True)
class PowerApproval:
    """A human's one-time approval of one proposal; ref names that presence change."""

    proposal: PowerProposal
    ref: str

    def __post_init__(self) -> None:
        prop, ref = cast(object, self.proposal), cast(object, self.ref)  # callers pass anything
        if not isinstance(prop, PowerProposal) or not isinstance(ref, str) or not _ref_key(ref):
            raise ValueError("approval needs a PowerProposal and a non-empty ref")


def _ref_key(ref: str) -> str:
    """The ledger key: the plain str value (a subclass's __str__/__eq__/__hash__/strip are
    never called), NFKC, stripped and casefolded, so one ref in any spelling spends once.
    NFKC runs again after casefold: casefold output can be non-NFKC ("\\xdf\\u0301" vs "s\\u015b")."""
    nfkc = unicodedata.normalize
    return nfkc("NFKC", str.casefold(str.strip(nfkc("NFKC", str.__str__(ref)))))


@dataclass(frozen=True)
class PowerResult:
    """switched only when the executor reported rc 0; attention on a failed switch."""

    switched: bool
    reason: str  # "switched", "failed: ..." or why refused
    attention: bool = False


class PowerGate:
    """The only path to a plan switch: default refused (no executor). An approval is spent
    before the executor runs, so a failure, a race or a reentrant call never switches twice."""

    def __init__(self, executor: Callable[[str], object] | None = None) -> None:
        self._executor: Callable[[str], object] | None = executor
        self._spent: dict[str, object] = {}

    def switch(self, approval: object, query_rc: object, query_out: object,
               pace: object) -> PowerResult:
        """Never raises; query_* is the read-only active-plan query (the caller's)."""
        execute = self._executor
        if execute is None:
            return PowerResult(False, "no executor")
        # __post_init__ checked its fields; a subclass may skip it, so the ref is checked again
        if not isinstance(approval, PowerApproval) or not isinstance(approval.ref, str):
            return PowerResult(False, "no approval")
        if not isinstance(pace, Pace):
            return PowerResult(False, "pace unknown")
        token = object()
        # shortcut: the ledger is per gate and in memory; the wiring stage keeps one gate per
        # process or a persistent ledger, and queries the plan right before the executor
        if self._spent.setdefault(_ref_key(approval.ref), token) is not token:  # atomic (GIL)
            return PowerResult(False, "approval used")
        # strict bool like the conveyor's load_pace: "false" or "no" is not on
        if pace.power_switch is not True or approval.proposal.would_switch is not True:
            return PowerResult(False, "power_switch off")
        skip = power_skip_reason(query_rc, query_out, pace)
        if skip:
            return PowerResult(False, skip)
        try:
            rc = execute(approval.proposal.plan)
        except Exception as e:  # the executor's own failure: attention, no retry
            return PowerResult(False, f"failed: {type(e).__name__}", True)
        if isinstance(rc, bool) or not isinstance(rc, int) or rc != 0:
            return PowerResult(False, "failed: rc", True)
        return PowerResult(True, "switched")


def _snap_ok(snap: object) -> bool:
    if not isinstance(snap, Mapping):
        return False
    for k, v in cast("Mapping[object, object]", snap).items():
        # exact types: bool, Decimal, float or a subclass with its own __eq__ never links a pid
        if type(k) is not int or type(v) is not tuple or len(cast("tuple[object, ...]", v)) != 2:
            return False
        parent, image = cast("tuple[object, object]", v)
        if type(parent) is not int or type(image) is not str:
            return False
    return True


def _born(t: object) -> float:
    # bool, Decimal, str, NaN, inf, 10**400: not a creation time
    if type(t) not in (int, float) or not math.isfinite(cast(float, t)):
        raise TypeError("creation time")
    return cast(float, t)


def own_tree(root: object, snap: object, created: Callable[[int], object]) -> list[int]:
    """The conveyor's own_tree, selecting only: root (a SESSION_EXE pid) and descendants each
    created no earlier than its parent (a PID-reuse orphan is never a child). [] when malformed.
    created(pid) -> creation time; raising = exited. Sets nothing."""
    if type(root) is not int or not isinstance(snap, Mapping):
        return []
    try:  # walk a private copy: a caller's live dict may change under us
        copy = dict(cast("Mapping[object, object]", snap))
    except Exception:
        return []
    if not _snap_ok(copy):
        return []
    tree = cast("dict[int, tuple[object, object]]", copy)
    if tree.get(root, (None, ""))[1] != SESSION_EXE:
        return []
    out: list[int] = []
    todo = [root]
    while todo:
        pid = todo.pop()
        out.append(pid)
        try:
            born = _born(created(pid))
        except Exception:  # exited meanwhile (or no valid time): its children are left alone
            continue
        for c, (pp, _) in tree.items():
            if pp == pid and c not in out and c not in todo:
                try:
                    if _born(created(c)) >= born:
                        todo.append(c)
                except Exception:  # exited or an incomparable time: not taken  # noqa: S110
                    pass
    return out


@dataclass(frozen=True)
class Comparison:
    """One shadow verdict: N6 vs the conveyor on one pass (tick)."""

    tick: int
    kind: str  # "presence" | "priority"
    verdict: str  # one of VERDICTS
    n6: str | None
    conveyor: str | None


def _transition(signal: Signal) -> str | None:
    return f"{signal.was}->{signal.presence}" if signal.changed else None


def shadow_compare(ticks: Sequence[tuple[Signal, Sequence[object]]]) -> tuple[Comparison, ...]:
    """Agree/disagree per pace pass: N6's signal vs the conveyor events of that same pass.

    presence: N6's counted switch vs the conveyor's "presence" event (or none on both).
    priority: each "priority" event's presence vs N6's presence. N6 unknown -> "unknown"
    (agree on "presence" when the conveyor also logged presence_unknown); a malformed
    event -> "unknown". Reads nothing and writes nothing.
    """
    out: list[Comparison] = []
    for i, (signal, events) in enumerate(ticks):
        if not all(isinstance(e, dict) and isinstance(cast("dict[str, object]", e).get("event"), str)
                   for e in events):
            out.append(Comparison(i, "presence", "unknown", signal.presence, None))
            continue
        recs = [cast("dict[str, object]", e) for e in events]
        kinds = [r["event"] for r in recs]
        moves = [r for r in recs if r["event"] == "presence"]
        if signal.presence == UNKNOWN:
            seen = "presence_unknown" if "presence_unknown" in kinds else None
            out.append(Comparison(i, "presence", "agree" if seen else "unknown", UNKNOWN, seen))
        elif len(moves) > 1 or any(m.get("state") not in STATES or m.get("was") not in STATES
                                   or m.get("state") == m.get("was") for m in moves):
            out.append(Comparison(i, "presence", "unknown", _transition(signal), None))
        else:
            conv = f"{moves[0].get('was')}->{moves[0].get('state')}" if moves else None
            mine = _transition(signal)
            out.append(Comparison(i, "presence", "agree" if mine == conv else "disagree", mine, conv))
        for r in recs:
            if r["event"] != "priority":
                continue
            want = r.get("presence")
            if signal.presence == UNKNOWN or want not in STATES:
                verdict = "unknown"
            else:
                verdict = "agree" if want == signal.presence else "disagree"
            out.append(Comparison(i, "priority", verdict, signal.presence,
                                  want if isinstance(want, str) else None))
    return tuple(out)
