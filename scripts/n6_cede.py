# pyright: strict
"""N6CEDECORE1: who acts for a group, N6 or the conveyor, and exactly one of them per event key.

scripts/conveyor.py calls this at six sites (``decide``); the push to main is the last. ``ceded`` answers on
only when the group's takeover record is valid now, Phase 3 is signed now and nothing went wrong.
``one_of`` chooses once per (group, key), writes the choice to an exclusive receipt and only then
runs that one side. ``ADAPTERS`` turns the conveyor's values into the parameters of the act modules.

Never both. N6 acts only with a complete receipt, and any doubt about the record, Phase 3 or the
clock chooses the conveyor. After that choice:
- the receipt exists already -> nobody acts, that key was decided before. A group nobody signed for is
  the exception: there the conveyor acts as it does today, unless the receipt says N6 took this key;
- it cannot be taken and the group is ceded -> nobody acts in this call (N6 may have acted before);
  the reason starts with "no_receipt" and the next call asks again;
- it cannot be taken and the group is not ceded -> the conveyor acts as it does today;
- the conveyor acts, with or without a receipt -> this process remembers the key (the last MEMORY_CAP
  ones) and never gives it to N6, also when the receipt is gone;
- an act raises after the claim -> the receipt stays and the other side does not act;
- an act answers ``Acted`` with ``happened`` exactly False -> the receipt is released and what this
  call remembered is forgotten, so the key is chosen afresh at the next call. Any other answer keeps both;
- N6 proposes nothing for a reason in ``NO_IDS`` and its receipt is gone again -> ``decide`` passes the key
  back: the conveyor takes the receipt and the ``ci/`` claim itself and acts once (``_pass_back``).
At most once, not exactly once: a process that dies between the claim and the act leaves the receipt.

Who frees what such a crash left: no one by itself, and no length of time does. Work goes on with a new key:
- R17R18: ``ci/`` holds one claim per candidate sha; a new candidate sha is free. For the same sha the
  orchestrator makes sure that no fix lane exists, then deletes its receipt and its ``ci/`` claim. A key
  that was passed back to the conveyor leaves the same two;
- R31: the claim is per lane and main sha; it no longer counts when main moves. ``reopen`` drops one whose
  lane certainly did not start; after a restart the conveyor asks ``open_claims`` which are left;
- R26: ``reader/`` holds one receipt per report, by its bytes; a rewritten report is free;
- R21: the next cleanup retry is a new key;
- R19R20: ``push/`` holds one claim per candidate sha, for good once its push was sent. A person looks at
  the remote main first, then deletes ``<sha>.claim`` (and ``<sha>.settled``).
Until then each question is answered by an event with its reason ("already_claimed" and the like).

No process, network or git call is made in this file. Every path, clock, act and event function comes in
through ``Desk`` and the arguments; ``desk_at`` binds them to one checkout. The push itself is in
jarvis/n6_act_push.py, behind the two-key gate and with a git runner of its own.
``Desk.phase3`` must be the phase3_open of ``scripts.n6_phase3_gate``: the same file imported as plain
``n6_phase3_gate`` has a Phase3 type of its own, which is no signature here.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NamedTuple
from uuid import uuid4

from jarvis import (n6_act_ci, n6_act_clean, n6_act_power, n6_act_push, n6_act_reader, n6_act_seq, n6_cifix,
                    n6_cleanup, n6_intseq, n6_presence, n6_pushgate, n6_reader2)
from jarvis.n6_act_power import _bad_folder  # pyright: ignore[reportPrivateUsage]
from jarvis.n6_ci_watch import CiVerdict
from jarvis.n6_takeover import GROUPS, RETIRED, is_taken_over
from scripts.n6_phase3_gate import Phase3, phase3_open

NOT_WIRED: dict[str, str] = {}
KEY_CAP = 500
MEMORY_CAP = 1000
# the only reasons of n6_cifix that pass a red run back to the conveyor, whose own fix needs no test ids
NO_IDS = frozenset({"no_failing_ids", "bad_failing_ids"})
RECEIPT_MAX = 8192  # bytes: more than a receipt with the longest key can have
NO_RECORD = "takeover_record_missing"  # nobody signed anything for the group
NO_GROUP = "retired_group"  # RETIRED stays with the conveyor, whatever file is there
TODAY = (NO_RECORD, NO_GROUP)  # the path of today: the conveyor acts, and an old receipt does not stop it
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
    quiet: bool = False  # no event when the conveyor acts because the group has no record at all or is RETIRED


@dataclass(frozen=True)
class Ceded:
    on: bool
    reason: str

    def __bool__(self) -> bool:  # `if ceded(...)` must not read a refusal as yes
        return self.on


class Back(NamedTuple):
    """N6 looked at a red run whose log was read and proposed nothing."""
    reason: object  # the decision's own reason; only one in NO_IDS passes the key back
    sha: object


class Acted(NamedTuple):
    """What an act says of itself. happened: True, False (certainly not) or None (not known)."""
    happened: bool | None
    detail: str
    result: object = None
    back: Back | None = None


class Turn(NamedTuple):
    who: str  # n6 | conveyor | nobody
    reason: str
    answer: object = None  # what the act returned
    reported: bool = True  # False: the event function raised
    released: bool = False  # the act said it did not happen, and its receipt is certainly gone


def ceded(group: object, desk: Desk) -> Ceded:
    """On only for a signed group in a signed Phase 3; never raises. Every call reads the files again. Phase 3 is
    judged again when one byte of them changed; else its gate may give the answer it kept for the same bytes."""
    try:
        if type(group) is str and group == RETIRED:
            return Ceded(False, NO_GROUP)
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
    if type(group) is not str or group not in (*GROUPS, RETIRED):  # the conveyor's turn for RETIRED keeps its receipt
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
    with contextlib.suppress(OSError):  # the name is this call's alone; one that stays is an empty file
        pin.unlink()
    return said


def _plain(group: object, key: object) -> tuple[object, object]:
    """A str subclass counts as its plain text, the one N6 would come with."""
    return (str.__str__(group) if isinstance(group, str) else group,
            str.__str__(key) if isinstance(key, str) else key)


def _n6_took(group: object, key: object, desk: Desk) -> bool:
    """The receipt that is there names N6, or cannot be read. A half-written one is no act of N6: N6 acts
    only with a complete receipt. Quotes in a key are escaped, so no key can look like the field."""
    try:
        with open(desk.receipts / (hashlib.sha256(f"{group}\n{key}".encode()).hexdigest() + ".json"), "rb") as handle:
            raw = handle.read(RECEIPT_MAX + 1)
    except OSError:
        return True
    return len(raw) > RECEIPT_MAX or b'"who": "n6"' in raw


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
        if problem == "already_claimed" and choice.reason in TODAY and not _n6_took(group, key, desk):
            problem = "receipt_of_an_earlier_call"  # nobody signed for the group: the path of today
        if choice.on and not problem and (group, key) in _CONVEYOR_ACTED:
            problem = "conveyor_acted_before"
        elif who == "conveyor" and problem != "already_claimed" and not (choice.on and problem):
            mark = _remember(group, key)  # before the act: one that raises may have acted
    if problem == "already_claimed":
        return _told(desk, group, key, Turn("nobody", problem))
    if choice.on and problem:
        return _told(desk, group, key, Turn("nobody", problem + _release(claim)))
    reason = problem or reason
    quiet = desk.quiet and who == "conveyor" and choice.reason in TODAY
    try:
        answer = n6_act() if who == "n6" else conveyor_act()
    except BaseException as exc:
        # the receipt stays: nobody knows how far the act came
        turn = Turn(who, f"{reason}; act raised {type(exc).__name__}")
        turn = turn if quiet else _told(desk, group, key, turn)
        if who == "n6" and isinstance(exc, Exception):
            return turn
        raise
    released = False
    if type(answer) is Acted:
        reason = f"{reason}; {answer.detail}"
        if answer.happened is False:
            kept = _release(claim)
            reason, released = reason + kept, not kept
            _forget(group, key, mark)
    turn = Turn(who, reason, answer, released=released)
    return turn if quiet else _told(desk, group, key, turn)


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
    if not callable(queue_fix):  # here: wrapped it would pass the act module's own check, and the sha stay claimed
        return Acted(False, "refused: queue_fix_not_callable")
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


def _read(desk: Desk, *, report: object, judge: Callable[[object], object],
          forward: Callable[[object], object], receipts: Path) -> Acted:
    """R26: ``report`` is an exact n6_act_reader.Report, ``forward`` records N6's word for it."""
    sent = _Watched(forward)
    res = n6_act_reader.act(report, taken_over=_yes(desk), judge=judge, forward=sent,  # type: ignore[arg-type]
                            receipts=receipts)
    earlier = res.reason.startswith(("already forwarded or in doubt", "receipt not written")) \
        or "receipt not released" in res.reason
    return _acted(res.outcome == "forwarded", (sent.said_no or not sent.calls) and not earlier,
                  f"{res.outcome}: {res.reason}", res)


def _push(desk: Desk, *, candidate: object, claims: object, git: Any, repo: object, remote: object,
          approval_name: object, approval: object, author_lane: object,
          ci_state: Callable[[str, str], object], now: Callable[[], object], facts: object) -> Acted:
    """R19R20: the gate inside the act module checks both keys. What it does not know stays unknown (None)."""
    res = n6_act_push.act(candidate, _yes(desk), claims, git=git, repo=repo, remote=remote,
                          approval_name=approval_name, approval=approval, author_lane=author_lane,
                          ci_state=ci_state, now=now, facts=facts)
    return _acted(res.outcome == "pushed", res.outcome in ("refused", "nothing"),
                  f"{res.outcome}: {res.reason}", res)


# group -> adapter(desk, **the act module's values); with NOT_WIRED it names every group once, and RETIRED,
# whose adapter is never reached: ceded() refuses it
ADAPTERS: dict[str, Callable[..., Acted]] = {"R17R18": _ci, "R21": _clean, "R31": _seq, "R26": _read,
                                             "R10": _power, "R19R20": _push}


# --- the conveyor's side: one desk per checkout, one key form, one builder per group ---

APPROVAL_AGE_S = 600  # a power approval older than this is refused
SEQ = "seq"
ALREADY = "already_claimed"  # _wire_seq's word for a claim that exists
CLAIM_MAX = 4 * KEY_CAP  # bytes of a claim file
_SEQ_ITEM = re.compile(r"(\S+) ([0-9a-f]{40})")
PUSH = "push"
PUSH_REMOTE: object = n6_act_push.PINNED_REMOTE
PUSH_RUNNER: Callable[..., Any] = n6_act_push.pinned_git  # shut to the pinned address without its switch
_OWNER = uuid4().hex  # this process
_PUSH_ITEM = re.compile(rb"([0-9a-f]{40}) ([0-9a-f]{32}) ([ -~]+)")


def _new_file(path: Path, text: str) -> bool:
    """One atomic step: True made the file, False it was there. A failed write takes its own file away again."""
    try:
        handle = open(path, "x", encoding="utf-8")  # noqa: SIM115 - the claim: one atomic step
    except FileExistsError:
        return False
    identity = None
    try:
        with handle:
            identity = _identity(path)
            handle.write(text)
    except BaseException:  # not held, so nothing starts on it: this call's own file goes again
        _release(_Claim("", path, identity))
        raise
    return True


class Claims:
    """One new file per item: a claim that survives a restart. Serves n6_act_ci's ``seen`` and the
    R31 dispatch (n6_act_seq itself only keeps a dict)."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder

    def _path(self, item: object) -> Path:
        if type(item) is not str or not 0 < len(item) <= KEY_CAP or not item.isprintable():
            raise ValueError("claim item not usable")
        if why := _bad_folder(self._folder):
            raise OSError(why)
        return self._folder / (hashlib.sha256(item.encode()).hexdigest() + ".claim")

    def claim(self, item: str) -> bool:
        return _new_file(self._path(item), item)

    def release(self, item: str) -> None:
        self._path(item).unlink()


def event_key(*parts: object) -> str:
    """The one way a call site builds its key: the parts in order, hashed when one_of could not take them."""
    key = " ".join(str(part) for part in parts)
    if len(key) <= KEY_CAP and key.isprintable():
        return key
    return hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()


def desk_at(root: Path, clock: Callable[[], float], event: Callable[..., object]) -> Desk:
    """The desk of the checkout at ``root``. The receipts folders are made only once somebody made the
    records folder: with no takeover nothing is written and nothing is logged."""
    if root.drive.startswith("\\\\"):  # ceded refuses such records too, but is_dir below looks first
        raise ValueError("a takeover folder is a UNC or device path")
    base = root / "build" / "n6"
    phase3, receipts = base / "phase3", base / "cede"
    desk = Desk(records=base / "takeover", gates=base / "gates", receipts=receipts, event=event, quiet=True,
                now=lambda: datetime.fromtimestamp(clock(), timezone.utc),
                phase3=lambda: phase3_open(phase3 / "packet.md", phase3 / "inputs.json",
                                           [phase3 / "verdict1.txt", phase3 / "verdict2.txt"],
                                           phase3 / "signature.json"))
    if desk.records.is_dir():
        with contextlib.suppress(OSError):  # one_of then finds no folder: the conveyor acts, N6 does not
            for name in ("ci", SEQ, "reader", "power", PUSH):
                (receipts / name).mkdir(parents=True, exist_ok=True)
    return desk


def _wire_ci(desk: Desk, *, lane: str, sha: object, test_ids: Sequence[str],
             queue_fix: Callable[[], object], log_read: bool = False) -> Acted:
    """``queue_fix`` starts the conveyor's own fix lane and answers whether one was queued.
    A decision that proposes nothing is named in the detail. ``back`` carries its reason too when the failed
    log was really read (``log_read``): no ids from a log nobody could read say nothing about the run."""
    if not callable(queue_fix):  # before the lambda below hides it from _ci
        return Acted(False, "refused: queue_fix_not_callable")
    red = CiVerdict(sha, "red", "the INT's own CI run", (), tuple(test_ids))  # type: ignore[arg-type]
    ledger = [{"event": "int_candidate", "int": lane, "sha": sha}]
    decision = n6_cifix.decide_ci(red, lane, "n6", lambda: ledger, ())
    answer = _ci(desk, decision=decision, queue_fix=lambda _proposal: queue_fix(),
                 seen=Claims(desk.receipts / "ci"))
    if decision.outcome == "propose":
        return answer
    answer = answer._replace(detail=f"{answer.detail}: {decision.reason}")
    if log_read is True and answer.result == n6_act_ci.Act("nothing", "not_proposed"):  # before any claim
        return answer._replace(back=Back(decision.reason, sha))
    return answer


def _wire_clean(desk: Desk, *, lane: str, facts: Mapping[str, Any] | None, timeout_s: float, root: Path,
                probe: Callable[[str, str], object], remove: Callable[[str, str], object]) -> Acted:
    """``facts`` is Conveyor.merged_facts' answer: None when it could not be read. ``commits`` is there when
    the conveyor proved the lane's commits one by one; ``picks`` says which main commit holds each."""
    if facts is None:
        return Acted(False, "no cleanup facts")
    worktrees = root / ".claude" / "worktrees"
    # the conveyor's facts spell the path in lower case, the act step wants the lane's own name
    named = worktrees / lane if root / facts["worktree"] == worktrees / lane else root / facts["worktree"]
    entry: dict[str, Any] = {
        "lane": lane, "verdict": "remove", "worktree": str(named),
        "branch": facts["branch"], "head": facts["head"], "commits": facts.get("commits"),
        "on_main": list(facts["main_shas"])}
    row = {**entry, "status": facts["status"], "finished_ts": facts["finished_ts"]}
    planned = n6_cleanup.plan([row], frozenset(facts["main_shas"]), {lane: facts["evidence"]}, clock=desk.now,
                              timeout=timedelta(seconds=timeout_s), root=str(root))
    verdict = planned.get(lane)
    if verdict is None or verdict.verdict != "remove":
        return Acted(False, f"kept: {verdict.reason if verdict else 'no plan'}")
    # the act step asks for each source commit itself: only one whose pick is on main counts
    picks = facts["evidence"]["picks"]
    entry["on_main"] += [c for c in entry["commits"] or () if picks.get(c) in facts["main_shas"]]
    return _clean(desk, plan=[entry], probe=probe, remove=remove, worktrees=str(worktrees))


def _wire_seq(desk: Desk, *, rows: list[dict[str, Any]], main_sha: str, max_batch: int,
              start: Callable[[str], object], refused: Callable[[str, str], object]) -> Acted:
    """``start`` takes the id N6 put first. Its claim lasts until main moves or ``reopen``. ``refused``
    takes the id and the reason when that claim is not to be had: the caller asks again without it."""
    def dispatch(head: str) -> bool:
        try:
            free = Claims(desk.receipts / SEQ).claim(event_key(head, main_sha))
        except Exception as exc:
            refused(head, f"claim_{type(exc).__name__}")
            raise
        if not free:
            refused(head, ALREADY)
            return False
        start(head)
        return True
    return _seq(desk, sequence=n6_intseq.sequence(rows, main_sha, max_batch), judged_on=main_sha,
                main_sha=main_sha, dispatch=dispatch, seen={})


def reopen(desk: Desk, head: str, main_sha: str) -> None:
    """The lane N6 chose certainly did not start: it may be chosen again on the same main. A claim that is
    there but cannot be removed raises: the caller still holds the choice and asks again later."""
    with contextlib.suppress(FileNotFoundError):
        Claims(desk.receipts / SEQ).release(event_key(head, main_sha))


def conveyor_first(desk: Desk, key: object, head: str, main_sha: object, missing: list[str]) -> Turn:
    """R31 is signed, but the row lacks a field N6 needs: the conveyor starts it, once per main. It takes the
    claim that N6's own dispatch takes, before the start; ``reopen`` frees it when the lane did not start."""
    if not (type(main_sha) is str and re.fullmatch(r"[0-9a-f]{40}", main_sha)):
        return _told(desk, "R31", key, Turn("nobody", "main_unknown"))
    try:
        free = Claims(desk.receipts / SEQ).claim(event_key(head, main_sha))
    except Exception as exc:  # noqa: BLE001 - no claim, no start
        return _told(desk, "R31", key, Turn("nobody", f"claim_{type(exc).__name__}"))
    if not free:
        return _told(desk, "R31", key, Turn("nobody", ALREADY))
    return _told(desk, "R31", key, Turn("conveyor", "n6_missing: " + ", ".join(missing)))


def open_claims(desk: Desk) -> tuple[list[tuple[str, str]], list[str]]:
    """The (lane, main sha) of every R31 claim there is, and the names of files that are no such claim.
    Raises OSError when the folder cannot be read. Nothing is removed here."""
    if why := _bad_folder(desk.receipts / SEQ):
        raise OSError(why)
    held: list[tuple[str, str]] = []
    odd: list[str] = []
    for path in sorted((desk.receipts / SEQ).glob("*.claim")):
        try:
            with open(path, "rb") as handle:
                raw = handle.read(CLAIM_MAX + 1)
            found = _SEQ_ITEM.fullmatch(raw.decode("utf-8")) if len(raw) <= CLAIM_MAX else None
        except (OSError, UnicodeDecodeError):
            found = None
        if found and path.stem == hashlib.sha256(raw).hexdigest():
            held.append((found[1], found[2]))
        else:
            odd.append(path.name)
    return held, odd


def _wire_read(desk: Desk, *, lane: str, path: str, status: object, kind: object, sha256: object,
               forward: Callable[[object], object]) -> Acted:
    """``sha256`` is of the bytes the reader's text came from: the act module compares it with the file as
    it is now, so a report rewritten meanwhile is not forwarded under the older answer."""
    report = n6_act_reader.Report(lane, path, sha256, kind, status)  # type: ignore[arg-type]
    return _read(desk, report=report, judge=n6_reader2.compare, forward=forward,
                 receipts=desk.receipts / "reader")


def _wire_power(desk: Desk, *, presence: str, was: str, pace: Mapping[str, Any], ref: str,
                approval: tuple[object, object], query: Callable[[], tuple[object, object]],
                idle_s: Callable[[], object], switch: Callable[[str], object]) -> Acted:
    """``approval`` is (n6_presence.PowerApproval, its time in seconds), or (None, None)."""
    if pace.get("power_switch") is not True:  # first: with the flag off not even the query runs
        return Acted(False, "power_switch is off")
    limits = n6_presence.read_pace(dict(pace))
    proposal = n6_presence.propose_power(n6_presence.Signal(presence, True, was), limits)
    rc, out = query()
    return _power(desk, proposal=proposal, ref=ref, approval=approval[0], approved_at=approval[1],
                  pace=limits, query_rc=rc, query_out=out, idle_s=idle_s, switch=switch,
                  receipts=desk.receipts / "power", now=desk.now().timestamp(), max_age_s=APPROVAL_AGE_S)


class _PushClaims:
    """n6_act_push's claims on disk: ``<sha>.claim`` is "sha owner remote", ``<sha>.settled`` is the sha.
    A file that cannot be read exactly raises or counts as held: it never frees a push."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder

    def _path(self, sha: object, suffix: str) -> Path:
        if type(sha) is not str or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ValueError("push claim is not a sha")
        if why := _bad_folder(self._folder):
            raise OSError(why)
        return self._folder / (sha + suffix)

    def _read(self, sha: str) -> tuple[str, str | None] | None:
        """(owner, remote) of the claim on ``sha``; None when the file holds anything else or is not there."""
        try:
            with open(self._path(sha, ".claim"), "rb") as handle:
                raw = handle.read(CLAIM_MAX + 1)
        except FileNotFoundError:
            return None
        item = _PUSH_ITEM.fullmatch(raw)
        if len(raw) > CLAIM_MAX or item is None or item[1].decode() != sha:
            return None
        remote = item[3].decode()
        return item[2].decode(), None if remote == "-" else remote

    def claim(self, sha: str, remote: object) -> bool:
        usable = type(remote) is str and len(remote) <= KEY_CAP and re.fullmatch(r"[ -~]+", remote)
        return _new_file(self._path(sha, ".claim"), f"{sha} {_OWNER} {remote if usable else '-'}")

    def release(self, sha: str) -> None:
        self._path(sha, ".claim").unlink()

    def remote_of(self, sha: str) -> str | None:
        held = self._read(sha)
        return held[1] if held else None

    def adopt(self, sha: str, remote: object) -> bool:
        """Only this process's own claim: whether another process has ended is not provable here."""
        held = self._read(sha)
        return held is not None and held[1] is not None and held == (_OWNER, remote)

    def settle(self, sha: str) -> None:
        if not _new_file(self._path(sha, ".settled"), sha):
            self.settled(sha)  # there already: raises unless it is a right one

    def settled(self, sha: str) -> bool:
        try:
            with open(self._path(sha, ".settled"), "rb") as handle:
                raw = handle.read(len(sha) + 1)
        except FileNotFoundError:
            return False
        if raw != sha.encode():
            raise ValueError("settled file not usable")
        return True


def _all_signed(desk: Desk, candidate: object, approval_name: object, approval: object, facts: object) -> bool:
    """Every takeover record, key 1 for this candidate and the facts of key 2 are valid now. The gate asks both
    keys again, and the rest of key 2 (CI, diff, schema) before the push: that part needs the fetch first."""
    header = n6_pushgate.key1_refusal(approval_name, approval)[1]  # a refused key 1 has no header
    return (header is not None and header["sha"] == candidate
            and n6_pushgate.facts_refusal(facts, header["ci"])[0] is None
            and all(ceded(group, desk).on is True for group in GROUPS))


def _wire_push(desk: Desk, *, root: Path, candidate: object, repo: object, approval_name: object,
               approval: object, author_lane: object, ci_state: Callable[[str, str], object],
               now: Callable[[], object], facts: object) -> Acted:
    git = PUSH_RUNNER(root, remote_calls=_all_signed(desk, candidate, approval_name, approval, facts))
    return _push(desk, candidate=candidate, claims=_PushClaims(desk.receipts / PUSH), git=git,
                 repo=repo, remote=PUSH_REMOTE, approval_name=approval_name, approval=approval,
                 author_lane=author_lane, ci_state=ci_state, now=now, facts=facts)


WIRED: dict[str, Callable[..., Acted]] = {"R17R18": _wire_ci, "R21": _wire_clean, "R31": _wire_seq,
                                          "R26": _wire_read, "R10": _wire_power, "R19R20": _wire_push}


def decide(group: str, desk: Desk, key: object, conveyor_act: Callable[[], object],
           facts: Callable[[], Mapping[str, Any]]) -> Turn:
    """``one_of`` for a conveyor call site. ``facts`` (git, a power query) is asked only when N6 acts."""
    turn = one_of(group, lambda: WIRED[group](desk, **facts()), conveyor_act, key, desk)
    return _pass_back(turn, group, desk, key, conveyor_act)


def _pass_back(turn: Turn, group: str, desk: Desk, key: object, conveyor_act: Callable[[], object]) -> Turn:
    """The conveyor's one act for a key N6 certainly did nothing about; every other turn stays as it is.

    Reserved first, like any act: the receipt of the key, then N6's own claim on the sha, so neither a second
    caller nor a later key of the same sha starts another fix. Both stay whatever the act does."""
    if turn.who != "n6" or not turn.released or type(turn.answer) is not Acted:
        return turn
    back = turn.answer.back
    if type(back) is not Back or type(back.reason) is not str or back.reason not in NO_IDS:
        return turn
    reason, ts = f"passed_back_by_n6: {back.reason}", None
    with contextlib.suppress(Exception):  # the time is only noted, it decides nothing here
        ts = datetime.isoformat(desk.now())
    with _DECIDING:
        claim = _claim(group, key, "conveyor", reason, ts, desk)
        problem = claim.problem
        if not problem and (group, key) in _CONVEYOR_ACTED:
            problem = "conveyor_acted_before"
        if not problem:
            try:
                if not Claims(desk.receipts / "ci").claim(back.sha):  # type: ignore[arg-type]
                    problem = "ci_already_claimed"
            except Exception as exc:  # noqa: BLE001 - no claim, no act
                problem = f"ci_claim_{type(exc).__name__}"
        if not problem:
            _remember(group, key)
    if problem:
        return _told(desk, group, key, Turn("nobody", f"{reason}; {problem}{_release(claim)}"))
    try:
        answer = conveyor_act()
    except BaseException as exc:
        _told(desk, group, key, Turn("conveyor", f"{reason}; act raised {type(exc).__name__}"))
        raise
    return _told(desk, group, key, Turn("conveyor", reason, answer))
