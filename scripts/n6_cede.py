# pyright: strict
"""N6CEDECORE1: who acts for a group, N6 or the conveyor, and exactly one of them per event key. NOT wired.

Nothing calls this yet; slice N6CEDEWIRE1 connects it to scripts/conveyor.py. ``ceded`` answers on
only when the group's takeover record is valid now, Phase 3 is signed now and nothing went wrong.
``one_of`` chooses once per (group, key), writes the choice to an exclusive receipt and only then
runs that one side. ``ADAPTERS`` turns the conveyor's values into the parameters of the act modules.

Every doubt keeps the group with the conveyor, and N6 never acts without a complete receipt:
- an error before the claim (record, Phase 3, clock, receipt folder, key) -> the conveyor acts;
- the receipt exists already -> nobody acts, that key was decided before;
- the N6 act raises after the claim -> reported, the receipt stays, the conveyor does not act;
- an act answers ``Acted`` with ``happened`` exactly False -> the receipt is released, so the key is
  chosen afresh at the next call. Any other answer keeps it.
At most once, not exactly once: a process that dies between the claim and the act leaves the receipt.

No process, network or git call is made here. Every path, clock, act and event function comes in
through ``Desk`` and the arguments; there is no default folder. The push gate is not touched.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

from jarvis import n6_act_ci, n6_act_clean, n6_act_power, n6_act_seq
from jarvis.n6_act_power import _bad_folder  # pyright: ignore[reportPrivateUsage]
from jarvis.n6_takeover import GROUPS, is_taken_over

NOT_WIRED = {
    "R26": "not wired here: report reading is advisory and has no act module",
    "R19R20": "not wired here: push stays with the two-key gate",
}
KEY_CAP = 500


@dataclass(frozen=True)
class Desk:
    """Everything this module may touch, injected by the caller."""
    records: Path  # <group>.json takeover records
    gates: Path  # <group>.txt stored gate outputs the records sign
    phase3: Callable[[], object]  # phase3_open with its paths bound
    receipts: Path  # an existing folder of its own, one file per (group, key)
    now: Callable[[], datetime]
    event: Callable[..., object]  # event("n6_cede", group=, key=, who=, reason=)


@dataclass(frozen=True)
class Ceded:
    on: bool
    reason: str

    def __bool__(self) -> bool:  # `if ceded(...)` must not read a refusal as yes
        return self.on


class Acted(NamedTuple):
    """What an act says of itself. happened: True, False (certainly not) or None (not known)."""
    happened: bool | None
    detail: str
    result: object = None


class Turn(NamedTuple):
    who: str  # n6 | conveyor | nobody
    reason: str
    answer: object = None  # what the act returned
    reported: bool = True  # False: the event function raised


def ceded(group: object, desk: Desk) -> Ceded:
    """On only for a signed group in a signed Phase 3. Reads everything again on every call; never raises."""
    try:
        if type(group) is not str or group not in GROUPS:
            return Ceded(False, "unknown_group")
        if group in NOT_WIRED:
            return Ceded(False, NOT_WIRED[group])
        taken = is_taken_over(group, desk.records, desk.gates / f"{group}.txt")
        if taken.on is not True:
            return Ceded(False, f"takeover_{taken.reason}")
        phase3: Any = desk.phase3()
        if phase3.on is not True:  # identity: a truthy answer is not a signature
            return Ceded(False, f"phase3_{phase3.reason}")
    except Exception as exc:  # noqa: BLE001 - any doubt keeps the group with the conveyor
        return Ceded(False, f"error_{type(exc).__name__}")
    return Ceded(True, "signed")


def _claim(group: object, key: object, who: str, reason: str, ts: str | None,
           desk: Desk) -> tuple[Path | None, str]:
    """Take the one receipt of (group, key). ("" = held and complete) or why it is not."""
    try:
        if type(group) is not str or group not in GROUPS:
            return None, "no_receipt_unknown_group"
        # isprintable: no control character and no lone surrogate reaches the receipt or the event
        if type(key) is not str or not 0 < len(key) <= KEY_CAP or not key.isprintable():
            return None, "no_receipt_bad_key"
        if why := _bad_folder(desk.receipts):
            return None, f"no_receipt: {why}"
        text = json.dumps({"group": group, "key": key, "who": who, "reason": reason, "ts": ts})
        receipt = desk.receipts / (hashlib.sha256(f"{group}\n{key}".encode()).hexdigest() + ".json")
        handle = open(receipt, "x", encoding="utf-8")  # noqa: SIM115 - the claim: one atomic step
    except FileExistsError:
        return None, "already_claimed"
    except Exception as exc:  # noqa: BLE001 - nothing was claimed
        return None, f"no_receipt_{type(exc).__name__}"
    try:
        with handle:
            handle.write(text)
    except OSError as exc:  # it stays: whoever acts now is the only one who ever does
        return receipt, f"half_receipt_{type(exc).__name__}"
    return receipt, ""


def _told(desk: Desk, group: object, key: object, turn: Turn) -> Turn:
    """Write the decision's one event line. A broken event function never changes who acts."""
    try:
        shown = [v if type(v) is str and len(v) <= KEY_CAP and v.isprintable() else ascii(v)[:80]
                 for v in (group, key)]
        desk.event("n6_cede", group=shown[0], key=shown[1], who=turn.who, reason=turn.reason)
    except Exception:  # noqa: BLE001 - the act is done; the caller sees reported=False
        return turn._replace(reported=False)
    return turn


def one_of(group: object, n6_act: Callable[[], object], conveyor_act: Callable[[], object],
           key: object, desk: Desk) -> Turn:
    """Run exactly one of the two acts for this key, or none when the key was decided before.

    An ``Exception`` of the N6 act is reported in the Turn. One of the conveyor's act is raised
    again after its event line, so the call site handles it as it does today."""
    choice = ceded(group, desk)
    who, reason = ("n6" if choice.on else "conveyor"), choice.reason
    if who == "n6" and not callable(n6_act):
        who, reason = "conveyor", "n6_act_not_callable"
    try:
        ts = datetime.isoformat(desk.now())
    except Exception as exc:  # noqa: BLE001 - before the claim, so the key is still claimed below
        who, reason, ts = "conveyor", f"clock_error_{type(exc).__name__}", None
    receipt, problem = _claim(group, key, who, reason, ts, desk)
    if problem == "already_claimed":
        return _told(desk, group, key, Turn("nobody", problem))
    if problem:
        who, reason = "conveyor", problem
    try:
        answer = n6_act() if who == "n6" else conveyor_act()
    except BaseException as exc:
        # the receipt stays: nobody knows how far the act came
        turn = _told(desk, group, key, Turn(who, f"{reason}; act raised {type(exc).__name__}"))
        if who == "n6" and isinstance(exc, Exception):
            return turn
        raise
    if type(answer) is Acted:
        reason = f"{reason}; {answer.detail}"
        if answer.happened is False and receipt is not None:
            try:
                receipt.unlink()
            except OSError as exc:
                reason += f"; receipt not released {type(exc).__name__}"
    return _told(desk, group, key, Turn(who, reason, answer))


class _Watched:
    """Passes the calls of one effect on and remembers what is known of them."""

    def __init__(self, effect: Callable[..., object]) -> None:
        self._effect = effect
        self.calls = 0
        self.said_no = False  # the last call answered exactly False

    def __call__(self, *args: object) -> object:
        self.calls += 1
        self.said_no = False
        answer = self._effect(*args)
        self.said_no = answer is False
        return answer


def _yes(desk: Desk) -> Callable[[str], bool]:
    """The act module's own takeover question, read again right before it acts."""
    return lambda group: ceded(group, desk).on


def _acted(did: bool, not_done: bool, detail: str, result: object) -> Acted:
    return Acted(True if did else False if not_done else None, detail, result)


def _ci(desk: Desk, *, decision: object, queue_fix: Callable[[dict[str, Any]], object],
        seen: object) -> Acted:
    """R17R18: ``decision`` is the CI fix decision (``decide_ci``), ``queue_fix`` starts the fix lane."""
    queue = _Watched(queue_fix)
    res = n6_act_ci.act(decision, _yes(desk), queue, seen)
    earlier = res.reason in ("already_claimed", "claim_failed")  # another call may have queued it
    return _acted(res.outcome == "queued", queue.said_no or (not queue.calls and not earlier),
                  f"{res.outcome}: {res.reason}", res)


def _clean(desk: Desk, *, plan: object, probe: Callable[[str, str], object],
           remove: Callable[[str, str], object], worktrees: object) -> Acted:
    """R21: ``plan`` is the list of n6_act_clean entries for the lanes of this key."""
    removal = _Watched(remove)
    res = n6_act_clean.act(plan, _yes(desk), probe, removal, worktrees=worktrees)
    said = "; ".join(f"{lane} {o.action}: {o.reason}" for lane, o in res.outcomes.items())
    # a removal that answered False may have deleted the folder or a part of it: not known
    return _acted(any(o.action == "removed" for o in res.outcomes.values()), not removal.calls,
                  said or res.reason, res)


def _seq(desk: Desk, *, sequence: object, judged_on: object, main_sha: object,
         dispatch: Callable[[str], object], seen: dict[str, object]) -> Acted:
    """R31: ``sequence`` is n6_intseq.sequence's result for main at ``judged_on``; ``main_sha`` is main now."""
    start = _Watched(dispatch)
    choice: Any = n6_act_seq.Choice(sequence, judged_on)  # type: ignore[arg-type]  # act checks both
    res = n6_act_seq.act(choice, main_sha, _yes(desk), start, seen)
    earlier = res.reason == "already dispatched"
    return _acted(res.outcome == "dispatched", start.said_no or (not start.calls and not earlier),
                  f"{res.outcome} {res.int_id}: {res.reason}", res)


def _power(desk: Desk, *, proposal: object, ref: object, approval: object, approved_at: object,
           pace: object, query_rc: object, query_out: object, idle_s: Callable[[], object],
           switch: Callable[[str], object], receipts: Path, now: object, max_age_s: object) -> Acted:
    """R10: ``proposal`` and ``approval`` are n6_presence's; ``receipts`` is the act module's own folder."""
    switched = _Watched(switch)
    res = n6_act_power.act(proposal, ref, approval, approved_at, taken_over=_yes(desk), pace=pace,
                           query_rc=query_rc, query_out=query_out, idle_s=idle_s, switch=switched,
                           receipts=receipts, now=now, max_age_s=max_age_s)
    earlier = res.reason == "approval used"
    return _acted(res.switched, not switched.calls and not earlier, res.reason, res)


# group -> adapter(desk, **the conveyor's values); with NOT_WIRED it names every group once
ADAPTERS: dict[str, Callable[..., Acted]] = {"R17R18": _ci, "R21": _clean, "R31": _seq, "R10": _power}
