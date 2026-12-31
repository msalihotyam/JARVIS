# pyright: strict
"""N6ACTPOWER1: R10 act step. Runs one approved power plan switch, once, NOT wired.

Unused: R10 is no takeover group since 31 Dec 2026, as Salih does not want this power plan switch.

``act`` does nothing unless the injected
``taken_over`` check answers exactly ``True`` for group ``R10`` (fail closed). The real power
command is not here: the caller injects ``switch(plan) -> rc``. ``PowerGate`` stays the only
path to it, so its own rules (power_switch on, an own active plan) hold unchanged.

The approval must be for this proposal and this ``ref`` (proposals compare by value, so only the
ref tells two presence changes apart) and no older than ``max_age_s``. The gate has no age limit
of its own, so the caller must give one; none is assumed here. ``now`` is the decision time: the
age is judged once against it, so a slow callback can carry an approval past ``max_age_s`` by the
length of the call itself. Presence is still read right before the switch.

Last steps, in order: claim the receipt, read the idle time again, switch. The receipt is an
exclusive create in ``receipts``, so one ref switches at most once across calls and processes
that use the same folder.
It is claimed after the gate's rules and before the idle read. A refusal by a gate rule
(power_switch off, unreadable plan) leaves the approval unspent, unlike in a ``PowerGate`` that is
kept: a retry goes through every rule again. When somebody is back, the presence change that was
approved is over and so is its approval, which stays spent. The idle time is read raw, not through
``sense``, whose hold still says away for a while after somebody returns.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Callable
from fractions import Fraction
from pathlib import Path
from typing import cast

from jarvis.n6_presence import (
    AWAY,
    POWER_PLANS,
    Pace,
    PowerApproval,
    PowerGate,
    PowerProposal,
    PowerResult,
    _number,  # pyright: ignore[reportPrivateUsage]
    _ref_key,  # pyright: ignore[reportPrivateUsage]
)

GROUP = "R10"
_lstat = os.lstat  # tests patch this alias, never os.lstat


def _refused(reason: str) -> PowerResult:
    return PowerResult(False, reason)


def _exact(value: object) -> Fraction | None:
    """A finite number >= 0 without float rounding, which hides a difference above 2**53."""
    return None if _number(value) is None else Fraction(cast(float, value))


def _bad_folder(folder: Path) -> str | None:
    """Why ``folder`` cannot hold receipts, else None. A relative or linked folder could name
    another place on the next call, and an approval would then run twice."""
    # shortcut: not seen here are a folder swapped for a link before the create in _claim, a dangling
    # link at the receipt's own name and a mapped network drive; pin the folder by handle before
    # others can write there.
    if folder.drive.startswith("\\\\"):  # even lstat of a UNC path would use the network
        return "receipt folder is a UNC or device path"
    if not folder.is_absolute():
        return "receipt folder is not absolute"
    for part in (*reversed(folder.parents), folder):  # root first: never lstat through a link
        if part.name != part.name.rstrip(" ."):  # Windows lstat drops these and checks another folder
            return "receipt folder name ends in a space or dot"
        st = _lstat(part)
        if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return "receipt folder is linked"
    return None


def _claim(receipt: Path, text: str) -> str | None:
    """Spend the approval; why it cannot be spent, else None."""
    try:
        with open(receipt, "x", encoding="utf-8") as f:
            f.write(text)
    except FileExistsError:
        return "approval used"
    except OSError as exc:  # a half-written receipt stays: spent, never switched
        return f"receipt not written: {type(exc).__name__}"
    return None


def _not_away(idle_s: Callable[[], object], away_after_min: object) -> str | None:
    """Why nobody-present is not certain right now, else None."""
    try:
        idle = _exact(idle_s())
    except Exception:  # noqa: BLE001 - a failing read is unknown, never away
        idle = None
    limit = _exact(away_after_min)
    if idle is None or not limit:  # a limit of 0 would read everybody as away
        return "presence unknown"
    return None if idle >= limit * 60 else "someone present"


def act(proposal: object, ref: object, approval: object, approved_at: object, *,
        taken_over: Callable[[str], object], pace: object, query_rc: object, query_out: object,
        idle_s: Callable[[], object], switch: Callable[[str], object],
        receipts: Path | str, now: object, max_age_s: object) -> PowerResult:
    """Switch to the approved plan at most once. ``ref`` names the presence change ``proposal``
    came from; ``approved_at``, ``now`` and ``max_age_s`` are seconds; ``query_*`` is the caller's
    read-only active-plan query. ``attention`` only on a failed switch. No ``Exception`` leaves this
    call. A ``BaseException`` from a callback (``asyncio.CancelledError``) does: from ``idle_s`` the
    approval is then spent without a switch, from ``switch`` the plan may already have changed."""
    try:
        return _act(proposal, ref, approval, approved_at, taken_over, pace, query_rc, query_out,
                    idle_s, switch, Path(receipts), now, max_age_s)
    except Exception as exc:  # noqa: BLE001 - last net: typed refusal, never a crash
        return _refused(f"refused: {type(exc).__name__}")


def _act(proposal: object, ref: object, approval: object, approved_at: object,
         taken_over: Callable[[str], object], pace: object, query_rc: object, query_out: object,
         idle_s: Callable[[], object], switch: Callable[[str], object],
         receipts: Path, now: object, max_age_s: object) -> PowerResult:
    if taken_over(GROUP) is not True:
        return _refused(f"not taken over: {GROUP}")
    if type(approval) is not PowerApproval:  # exact: a subclass can skip the checks
        return _refused("no approval")
    if type(proposal) is not PowerProposal or approval.proposal != proposal or \
            _ref_key(approval.ref) != _ref_key(cast(str, ref)):
        return _refused("approval for another proposal")
    for record in (proposal, approval.proposal):  # equal is not enough: a UserString can change later
        if type(record.presence) is not str or type(record.plan) is not str or type(record.would_switch) is not bool:
            return _refused("proposal not exact")
    if proposal.presence != AWAY:  # its plan is for somebody present, when nothing may run
        return _refused("not an away proposal")
    given, t, limit = _exact(approved_at), _exact(now), _exact(max_age_s)
    if given is None or t is None or not limit or given > t:
        return _refused("approval age unknown")
    if t - given > limit:
        return _refused("approval too old")
    if why := _bad_folder(receipts):
        return _refused(why)
    key = _ref_key(approval.ref)
    receipt = receipts / f"{hashlib.sha256(key.encode('utf-8')).hexdigest()}.json"
    plan = POWER_PLANS[AWAY]  # the constant, never a record's field
    text = json.dumps({"group": GROUP, "ref": key, "plan": plan, "claimed_at": now})
    stopped: list[str] = []

    def run(_plan: str) -> object:
        why = _claim(receipt, text) or _not_away(idle_s, cast(Pace, pace).away_after_min)
        if why:
            stopped.append(why)
            return None
        return switch(plan)

    result = PowerGate(run).switch(approval, query_rc, query_out, pace)
    return _refused(stopped[0]) if stopped else result  # a refusal is not a failed switch
