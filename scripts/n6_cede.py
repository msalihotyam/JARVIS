# pyright: strict
"""N6CEDECORE1: who acts for a group, N6 or the conveyor, and exactly one of them per event key. NOT wired.

Nothing calls this yet; slice N6CEDEWIRE1 connects it to scripts/conveyor.py. ``ceded`` answers on
only when the group's takeover record is valid now, Phase 3 is signed now and nothing went wrong.
``one_of`` chooses once per (group, key), writes the choice to an exclusive receipt and only then
runs that one side. ``ADAPTERS`` turns the conveyor's values into the parameters of the act modules.

Never both. N6 acts only with a complete receipt, and any doubt about the record, Phase 3 or the
clock chooses the conveyor. After that choice:
- the receipt exists already -> nobody acts, that key was decided before;
- it cannot be taken and the group is ceded -> nobody acts in this call (N6 may have acted before);
  the reason starts with "no_receipt" and the next call asks again;
- it cannot be taken and the group is not ceded -> the conveyor acts as it does today;
- the conveyor acts, with or without a receipt -> this process remembers the key (the last MEMORY_CAP
  ones) and never gives it to N6, also when the receipt is gone;
- an act raises after the claim -> the receipt stays and the other side does not act;
- an act answers ``Acted`` with ``happened`` exactly False -> the receipt is released and what this
  call remembered is forgotten, so the key is chosen afresh at the next call. Any other answer keeps both.
At most once, not exactly once: a process that dies between the claim and the act leaves the receipt.

No process, network or git call is made here. Every path, clock, act and event function comes in
through ``Desk`` and the arguments; there is no default folder. The push gate is not touched.
``Desk.phase3`` must be the phase3_open of ``scripts.n6_phase3_gate``: the same file imported as plain
``n6_phase3_gate`` has a Phase3 type of its own, which is no signature here.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections import OrderedDict
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple
from uuid import uuid4

from jarvis import n6_act_ci, n6_act_clean, n6_act_power, n6_act_seq
from jarvis.n6_act_power import _bad_folder  # pyright: ignore[reportPrivateUsage]
from jarvis.n6_takeover import GROUPS, is_taken_over
from scripts.n6_phase3_gate import Phase3

NOT_WIRED = {
    "R26": "not wired here: report reading is advisory and has no act module",
    "R19R20": "not wired here: push stays with the two-key gate",
}
KEY_CAP = 500
MEMORY_CAP = 1000
# (group, key) the conveyor was given in this process -> the mark of the turn that may forget it, oldest first
_CONVEYOR_ACTED: OrderedDict[tuple[object, object], object] = OrderedDict()
# held from the claim until the memory was asked or written: no other thread decides in between
_DECIDING = threading.RLock()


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
        records, gates = desk.records, desk.gates
        # by the text alone: the first look at such a path would already use the network
        if Path(records).drive.startswith("\\\\"):
            return Ceded(False, "records_unc_or_device")
        if Path(gates).drive.startswith("\\\\"):
            return Ceded(False, "gates_unc_or_device")
        taken = is_taken_over(group, records, gates / f"{group}.txt")
        if taken.on is not True:
            return Ceded(False, f"takeover_{taken.reason}")
        phase3 = desk.phase3()
        if type(phase3) is not Phase3:  # another result type with .on = True signs nothing
            return Ceded(False, "phase3_not_signed")
        if phase3.on is not True:  # identity: a truthy answer is not a signature
            return Ceded(False, f"phase3_{phase3.reason}")
    except Exception as exc:  # noqa: BLE001 - any doubt keeps the group with the conveyor
        return Ceded(False, f"error_{type(exc).__name__}")
    return Ceded(True, "signed")


class _Claim(NamedTuple):
    problem: str  # "" = held and complete
    path: Path | None = None  # the file this call created
    identity: tuple[int, int] | None = None


def _identity(path: Path) -> tuple[int, int]:
    found = path.lstat()
    return found.st_dev, found.st_ino


def _unfit(group: object, key: object) -> str:
    """Why this (group, key) can have no receipt at all, or ""."""
    if type(group) is not str or group not in GROUPS:
        return "no_receipt_unknown_group"
    # isprintable: no control character and no lone surrogate reaches the receipt or the event
    if type(key) is not str or not 0 < len(key) <= KEY_CAP or not key.isprintable():
        return "no_receipt_bad_key"
    return ""


def _claim(group: object, key: object, who: str, reason: str, ts: str | None, desk: Desk) -> _Claim:
    """Take the one receipt of (group, key), or say why it is not held."""
    if why := _unfit(group, key):
        return _Claim(why)
    try:
        if why := _bad_folder(desk.receipts):
            return _Claim(f"no_receipt: {why}")
        text = json.dumps({"group": group, "key": key, "who": who, "reason": reason, "ts": ts})
        receipt = desk.receipts / (hashlib.sha256(f"{group}\n{key}".encode()).hexdigest() + ".json")
        handle = open(receipt, "x", encoding="utf-8")  # noqa: SIM115 - the claim: one atomic step
    except FileExistsError:
        return _Claim("already_claimed")
    except Exception as exc:  # noqa: BLE001 - nothing was claimed
        return _Claim(f"no_receipt_{type(exc).__name__}")
    identity = None
    try:
        with handle:
            identity = _identity(receipt)
            handle.write(text)
    except OSError as exc:
        return _Claim(f"no_receipt_half_{type(exc).__name__}", receipt, identity)
    return _Claim("", receipt, identity)


def _release(claim: _Claim) -> str:
    """Remove the receipt this call created, never another file at its path. Returns what to report.

    A file held open in the folder keeps Windows from renaming it (or a folder above it), so the
    receipt that was looked at is the one that is deleted. POSIX has no such hold."""
    if claim.path is None:
        return ""
    pin, said = claim.path.with_name(f"{uuid4().hex}.pin"), ""
    try:
        with open(pin, "x", encoding="utf-8"):
            if _identity(claim.path) == claim.identity:
                claim.path.unlink()
            else:
                said = "; receipt not released: another file"
    except OSError as exc:
        said = f"; receipt not released {type(exc).__name__}"
    with suppress(OSError):  # the name is this call's alone; one that stays is an empty file
        pin.unlink()
    return said


def _plain(group: object, key: object) -> tuple[object, object]:
    """A str subclass counts as its plain text, the one N6 would come with."""
    return (str.__str__(group) if isinstance(group, str) else group,
            str.__str__(key) if isinstance(key, str) else key)


def _remember(group: object, key: object) -> object | None:
    """Called with _DECIDING held. Returns the mark for ``_forget``, None when nothing may be forgotten."""
    name = _plain(group, key)
    if _unfit(*name):
        return None  # N6 can never act on it
    mark = None if name in _CONVEYOR_ACTED else object()  # an earlier turn may have acted
    _CONVEYOR_ACTED.pop(name, None)
    _CONVEYOR_ACTED[name] = mark
    while len(_CONVEYOR_ACTED) > MEMORY_CAP:
        _CONVEYOR_ACTED.popitem(last=False)
    return mark


def _forget(group: object, key: object, mark: object | None) -> None:
    """The conveyor certainly did nothing: drop the key, unless another turn remembered it too."""
    name = _plain(group, key)
    with _DECIDING:
        if mark is not None and _CONVEYOR_ACTED.get(name) is mark:
            del _CONVEYOR_ACTED[name]


def _shown(value: object) -> str:
    if type(value) is str and len(value) <= KEY_CAP and value.isprintable():
        return value
    try:
        return ascii(value)[:80]
    except Exception:  # noqa: BLE001 - such as a number too long for Python to write; the event still goes out
        return "unprintable"


def _told(desk: Desk, group: object, key: object, turn: Turn) -> Turn:
    """Write the decision's one event line. A broken event function never changes who acts."""
    try:
        desk.event("n6_cede", group=_shown(group), key=_shown(key), who=turn.who, reason=turn.reason)
    except Exception:  # noqa: BLE001 - the act is done; the caller sees reported=False
        return turn._replace(reported=False)
    return turn


def one_of(group: object, n6_act: Callable[[], object], conveyor_act: Callable[[], object],
           key: object, desk: Desk) -> Turn:
    """Run one of the two acts for this key, or none: decided before, or ceded without a receipt.

    An ``Exception`` of the N6 act is reported in the Turn. One of the conveyor's act is raised
    again after its event line, so the call site handles it as it does today. A ``conveyor_act``
    that is needed and not callable is a TypeError before any receipt is taken."""
    choice = ceded(group, desk)
    who, reason = ("n6" if choice.on else "conveyor"), choice.reason
    if who == "n6" and not callable(n6_act):
        who, reason = "conveyor", "n6_act_not_callable"
    try:
        ts = datetime.isoformat(desk.now())
    except Exception as exc:  # noqa: BLE001 - before the claim, so the key is still claimed below
        who, reason, ts = "conveyor", f"clock_error_{type(exc).__name__}", None
    if who == "conveyor" and not callable(conveyor_act):
        _told(desk, group, key, Turn("nobody", f"{reason}; conveyor_act_not_callable"))
        raise TypeError("conveyor_act is not callable")
    mark = None
    with _DECIDING:
        claim = _claim(group, key, who, reason, ts, desk)
        problem = claim.problem
        if choice.on and not problem and (group, key) in _CONVEYOR_ACTED:
            problem = "conveyor_acted_before"
        elif who == "conveyor" and problem != "already_claimed" and not (choice.on and problem):
            mark = _remember(group, key)  # before the act: one that raises may have acted
    if problem == "already_claimed":
        return _told(desk, group, key, Turn("nobody", problem))
    if choice.on and problem:
        return _told(desk, group, key, Turn("nobody", problem + _release(claim)))
    reason = problem or reason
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
        if answer.happened is False:
            reason += _release(claim)
            _forget(group, key, mark)
    return _told(desk, group, key, Turn(who, reason, answer))


class _Watched:
    """Passes the calls of one effect on and remembers what is known of them."""

    def __init__(self, effect: Callable[..., object]) -> None:
        self._effect = effect
        self.calls = 0
        self.said_no = False  # the last call answered exactly False
        self.not_true = False  # it answered, and not with exactly True; a raise is no answer

    def __call__(self, *args: object) -> object:
        self.calls += 1
        self.said_no = self.not_true = False
        answer = self._effect(*args)
        self.said_no, self.not_true = answer is False, answer is not True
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
    # n6_act_seq's contract: a dispatch that returns anything but True started nothing
    return _acted(res.outcome == "dispatched", start.not_true or (not start.calls and not earlier),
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
