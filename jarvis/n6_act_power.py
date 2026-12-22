# pyright: strict
"""N6ACTPOWER1: R10 act step. Runs one approved power plan switch, once, NOT wired.

Nothing in scripts/ or jarvis/ calls this yet. ``act`` does nothing unless the injected
``taken_over`` check answers exactly ``True`` for group ``R10`` (fail closed). The real power
command is not here: the caller injects ``switch(plan) -> rc``. ``PowerGate`` stays the only
path to it, so its own rules (power_switch on, an own active plan) hold unchanged.

The approval must be for this proposal and this ``ref`` (proposals compare by value, so only the
ref tells two presence changes apart) and no older than ``max_age_s``. The gate has no age limit
of its own, so the caller must give one; none is assumed here.

Last steps, in order: claim the receipt, read the idle time again, switch. The receipt is an
exclusive create in ``receipts``, so one ref switches at most once across calls and processes.
It is claimed first, as in the gate: when somebody is back, the presence change that was
approved is over and so is its approval. The idle time is read raw, not through ``sense``, whose
hold still says away for a while after somebody returns.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import cast

from jarvis.n6_presence import (
    AWAY,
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


def _bad_folder(folder: Path) -> str | None:
    """Why ``folder`` cannot hold receipts, else None. A relative or linked folder could name
    another place on the next call, and an approval would then run twice."""
    if not folder.is_absolute():
        return "receipt folder is not absolute"
    for part in (folder, *folder.parents):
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
        idle = _number(idle_s())
    except Exception:  # noqa: BLE001 - a failing read is unknown, never away
        idle = None
    limit = _number(away_after_min)
    if idle is None or not limit:  # a limit of 0 would read everybody as away
        return "presence unknown"
    return None if idle >= limit * 60 else "someone present"


def act(proposal: object, ref: object, approval: object, approved_at: object, *,
        taken_over: Callable[[str], object], pace: object, query_rc: object, query_out: object,
        idle_s: Callable[[], object], switch: Callable[[str], object],
        receipts: Path | str, now: object, max_age_s: object) -> PowerResult:
    """Switch to the approved plan at most once. ``ref`` names the presence change ``proposal``
    came from; ``approved_at``, ``now`` and ``max_age_s`` are seconds; ``query_*`` is the caller's
    read-only active-plan query. ``attention`` only on a failed switch. Never raises."""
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
    if proposal.presence != AWAY:  # its plan is for somebody present, when nothing may run
        return _refused("not an away proposal")
    given, t, limit = _number(approved_at), _number(now), _number(max_age_s)
    if given is None or t is None or not limit or given > t:
        return _refused("approval age unknown")
    if t - given > limit:
        return _refused("approval too old")
    if why := _bad_folder(receipts):
        return _refused(why)
    key = _ref_key(approval.ref)
    receipt = receipts / f"{hashlib.sha256(key.encode('utf-8')).hexdigest()}.json"
    text = json.dumps({"group": GROUP, "ref": key, "plan": proposal.plan, "claimed_at": t})
    stopped: list[str] = []

    def run(plan: str) -> object:
        why = _claim(receipt, text) or _not_away(idle_s, cast(Pace, pace).away_after_min)
        if why:
            stopped.append(why)
            return None
        return switch(plan)

    result = PowerGate(run).switch(approval, query_rc, query_out, pace)
    return _refused(stopped[0]) if stopped else result  # a refusal is not a failed switch
