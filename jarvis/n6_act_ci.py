"""N6ACTCI1: act on one CI decision of group R17R18. NOT WIRED: nothing calls this module yet.

``act(decision, taken_over, queue_fix, seen)`` queues at most one fix lane per sha and never raises
an Exception. ``decision`` is one of two typed values:
  the fix decision's result tuple (outcome, reason, proposal, record): only a "propose" queues, and
  its record must be the ledger row of that same proposal. None (a restart: the row is already
  written) is refused, there is nothing to compare: the caller puts the ledger's row there;
  a ``CiVerdict``: never queues. A bare red one is refused because it has not passed the fix cap,
  KNOWN-RED and candidate-sha checks.
The result tuple does not carry the CI state: green, pending and unknown all arrive as one refusal
and read "not_proposed" here. A caller that must tell unknown CI apart passes the bare ``CiVerdict``
of every state other than red; only that says "ci_unknown".

Injected, no defaults, no file, clock, network or process here:
  taken_over(group) -> bool   the takeover record check; only an exact True lets anything happen,
                              and it is asked again after the claim: the record may be revoked
  queue_fix(proposal) -> bool True: queued; False: certainly not queued, a later call may retry.
                              A raise or any other answer is "queue_unknown": a lane may exist
  seen.claim(sha) -> bool     test-and-set in ONE step, atomic across every thread and process that
                              can call act, durable before it returns. True: this call took the
                              sha; False: it was already taken
  seen.release(sha)           drops the claim this call took; raises if it cannot

The sha is claimed before queue_fix and given back only on its exact False, or when the takeover no
longer holds after the claim (queue_fix is then never called). So a crash, a raise or an unclear
answer in queue_fix leaves the sha claimed with zero or one lane, never two; a claim left without
a lane is cleared by hand.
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
# The next three mirror the fix decision module, which must not be named here; a test compares them.
_INT = re.compile(r"[Ii][Nn][Tt][A-Za-z0-9_-]{1,60}")
_TEST_ID = re.compile(r"tests\.test_[a-z0-9_]{1,80}(?:\.[A-Z][A-Za-z0-9_]{0,80}(?:\.test[A-Za-z0-9_]{0,80})?)?")
_PROTECTED_TAIL = frozenset({"db", "sqlite", "sqlite3", "wal", "shm", "journal"})
_DECISION = ("outcome", "reason", "proposal", "record")
_PROPOSAL = frozenset({"int", "sha", "failing", "chain", "note"})
_CI_STATES = {"green": "ci_green", "pending": "ci_pending", "rerun-pending": "ci_pending",
              "known-red-only": "ci_known_red_only"}


class Act(NamedTuple):
    outcome: str      # "queued" | "nothing" | "refused"
    reason: str
    sha: str = ""     # set once the proposal and its record are valid


def _proposal(source: object) -> dict[str, Any] | None:
    """A fresh copy of a valid proposal, else None. Copied first, so what is checked is what is queued."""
    if type(source) is not dict:
        return None
    raw = dict(source)
    if set(raw) != _PROPOSAL or type(raw["failing"]) is not list:
        return None
    name, sha, failing = raw["int"], raw["sha"], raw["failing"][:MAX_IDS + 1]
    if type(name) is not str or not _INT.fullmatch(name):
        return None
    if type(sha) is not str or not _SHA.fullmatch(sha):
        return None
    if not 1 <= len(failing) <= MAX_IDS:
        return None
    if any(type(i) is not str or not _TEST_ID.fullmatch(i) for i in failing):
        return None
    if any(i.rsplit(".", 1)[-1].casefold() in _PROTECTED_TAIL for i in failing):
        return None
    if failing != sorted(set(failing)):
        return None
    if type(raw["chain"]) is not int or raw["chain"] != CHAIN:
        return None
    if raw["note"] != NOTE:
        return None
    return {"int": name, "sha": sha, "failing": failing, "chain": CHAIN, "note": NOTE}


def _same_record(record: object, proposal: dict[str, Any]) -> bool:
    """Exactly the ledger row of this proposal; None (a restart) proves nothing."""
    row = {"event": "fix_proposed", **{k: v for k, v in proposal.items() if k != "note"}}
    return type(record) is dict and record == row and type(record["chain"]) is int


def _judge(decision: object) -> Act | dict[str, Any]:
    """The proposal to queue, or the Act that says why nothing is queued."""
    if type(decision) is CiVerdict:
        if decision.verdict == "red":
            return Act("refused", "red_without_fix_decision")
        return Act("nothing", _CI_STATES.get(decision.verdict, "ci_unknown"))
    if not isinstance(decision, tuple) or getattr(type(decision), "_fields", None) != _DECISION:
        return Act("refused", "bad_decision")
    outcome, reason, raw, record = decision
    if outcome == "decision_needed":
        return Act("nothing", "decision_needed")
    if outcome == "refused":
        return Act("nothing", "not_proposed")
    if (outcome, reason) != ("propose", "proposed"):
        return Act("refused", "bad_decision")
    proposal = _proposal(raw)
    if proposal is None:
        return Act("refused", "bad_proposal")
    if not _same_record(record, proposal):
        return Act("refused", "bad_record")
    return proposal


def act(decision: object, taken_over: Callable[[str], object],
        queue_fix: Callable[[dict[str, Any]], object], seen: Any) -> Act:
    """Queue exactly one fix lane for a red decision on a sha nobody claimed yet; else say why not."""
    try:
        yes = taken_over(GROUP)
    except Exception:  # noqa: BLE001 - an unreadable record is never a yes
        return Act("refused", "takeover_check_error")
    if yes is not True:
        return Act("nothing", "not_taken_over")

    try:
        judged = _judge(decision)
        if isinstance(judged, Act):
            return judged
        sha = judged["sha"]  # kept here: queue_fix gets the dict and may change it
    except Exception:  # noqa: BLE001 - any doubt, no lane
        return Act("refused", "bad_decision")

    if not callable(queue_fix):  # before the claim, or the sha stays taken with no lane
        return Act("refused", "queue_fix_not_callable", sha)
    try:
        claim, release = getattr(seen, "claim", None), getattr(seen, "release", None)
        if not callable(claim) or not callable(release):  # a plain set has no one-step claim
            return Act("refused", "seen_not_writable", sha)
        claimed = claim(sha)
    except Exception:  # noqa: BLE001 - not released: the claim may be another caller's
        return Act("refused", "claim_failed", sha)
    if claimed is False:
        return Act("refused", "already_claimed", sha)
    if claimed is not True:
        return Act("refused", "claim_failed", sha)

    reason = "takeover_lost"
    try:  # asked again: the record may have been revoked since the first answer
        held = taken_over(GROUP) is True
    except Exception:  # noqa: BLE001 - an unreadable record is never a yes
        held = False
    if held:
        reason = "queue_failed"
        try:
            queued = queue_fix(judged)
        except Exception:  # noqa: BLE001 - it may have queued before it raised: the claim stays
            return Act("refused", "queue_unknown", sha)
        if queued is True:
            return Act("queued", "queued", sha)
        if queued is not False:  # e.g. a lane id: releasing here could queue the sha twice
            return Act("refused", "queue_unknown", sha)
    try:
        release(sha)
    except Exception:  # noqa: BLE001 - not queued, but the sha stays claimed: say so
        return Act("refused", "release_failed", sha)
    return Act("refused", reason, sha)
