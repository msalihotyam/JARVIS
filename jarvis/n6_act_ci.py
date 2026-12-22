"""N6ACTCI1: act on one CI decision of group R17R18. NOT WIRED: nothing calls this module yet.

``act(decision, taken_over, queue_fix, seen)`` queues at most one fix lane and never raises an
Exception. ``decision`` is one of two typed values:
  the fix decision's result tuple (outcome, reason, proposal, record): only a "propose" queues;
  a ``CiVerdict``: never queues. It names the state (green, pending, unknown), which the result
  tuple cannot; a bare red one is refused because it has not passed the fix cap, KNOWN-RED and
  candidate-sha checks.

Injected, no defaults, no file, clock, network or process here:
  taken_over(group) -> bool   the takeover record check; only an exact True lets anything happen
  queue_fix(proposal) -> bool queues the lane; only an exact True counts as queued
  seen                        set-like store of shas (``in`` and ``add``)

shortcut: a crash between queue and mark, or two callers at once, can queue a sha twice; when
this is wired, queue_fix must itself refuse a sha that is already queued.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any, NamedTuple

from jarvis.n6_ci_watch import CiVerdict

GROUP = "R17R18"
MAX_IDS = 200
CHAIN = 1
NOTE = "no key1, cannot start a chain"
_SHA = re.compile(r"[0-9a-f]{40}")
_INT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_TEST_ID = re.compile(r"tests\.test_[A-Za-z0-9_.]{1,250}")
_DECISION = ("outcome", "reason", "proposal", "record")
_PROPOSAL = frozenset({"int", "sha", "failing", "chain", "note"})
_CI_STATES = {"green": "ci_green", "pending": "ci_pending", "rerun-pending": "ci_pending",
              "known-red-only": "ci_known_red_only"}


class Act(NamedTuple):
    outcome: str      # "queued" | "nothing" | "refused"
    reason: str
    sha: str = ""     # set once the proposal is valid


def _proposal(raw: object) -> dict[str, Any] | None:
    """A fresh copy of a valid proposal, else None."""
    if type(raw) is not dict or set(raw) != _PROPOSAL:
        return None
    name, sha, failing = raw["int"], raw["sha"], raw["failing"]
    if type(name) is not str or not _INT.fullmatch(name):
        return None
    if type(sha) is not str or not _SHA.fullmatch(sha):
        return None
    if type(failing) is not list or not 1 <= len(failing) <= MAX_IDS:
        return None
    if any(type(i) is not str or not _TEST_ID.fullmatch(i) for i in failing):
        return None
    if type(raw["chain"]) is not int or raw["chain"] != CHAIN:
        return None
    if raw["note"] != NOTE:
        return None
    return {**raw, "failing": list(failing)}


def _judge(decision: object) -> Act | dict[str, Any]:
    """The proposal to queue, or the Act that says why nothing is queued."""
    if type(decision) is CiVerdict:
        if decision.verdict == "red":
            return Act("refused", "red_without_fix_decision")
        return Act("nothing", _CI_STATES.get(decision.verdict, "ci_unknown"))
    if not isinstance(decision, tuple) or getattr(type(decision), "_fields", None) != _DECISION:
        return Act("refused", "bad_decision")
    outcome, reason, raw, _ = decision
    if outcome == "decision_needed":
        return Act("nothing", "decision_needed")
    if outcome == "refused":
        return Act("nothing", "not_proposed")
    if (outcome, reason) != ("propose", "proposed"):
        return Act("refused", "bad_decision")
    return _proposal(raw) or Act("refused", "bad_proposal")


def act(decision: object, taken_over: Callable[[str], object],
        queue_fix: Callable[[dict[str, Any]], object], seen: Any) -> Act:
    """Queue exactly one fix lane for a red decision on a sha not seen before; else say why not."""
    try:
        yes = taken_over(GROUP)
    except Exception:  # noqa: BLE001 - an unreadable record is never a yes
        return Act("refused", "takeover_check_error")
    if yes is not True:
        return Act("nothing", "not_taken_over")

    try:
        judged = _judge(decision)
    except Exception:  # noqa: BLE001 - any doubt, no lane
        return Act("refused", "bad_decision")
    if isinstance(judged, Act):
        return judged
    sha = judged["sha"]

    try:
        already = sha in seen
        can_mark = callable(getattr(seen, "add", None))
    except Exception:  # noqa: BLE001 - unreadable never means "not seen"
        return Act("refused", "seen_unreadable", sha)
    if already:
        return Act("refused", "already_queued", sha)
    if not can_mark:  # checked before queueing: an unmarkable sha would queue again every tick
        return Act("refused", "seen_not_writable", sha)

    try:
        queued = queue_fix(judged)
    except Exception:  # noqa: BLE001 - not marked, so a later tick may retry
        return Act("refused", "queue_failed", sha)
    if queued is not True:
        return Act("refused", "queue_failed", sha)
    try:
        seen.add(sha)
    except Exception:  # noqa: BLE001 - the lane is queued: report it, do not hide it
        return Act("queued", "queued_not_remembered", sha)
    return Act("queued", "queued", sha)
