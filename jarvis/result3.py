"""RESULT3STATE1A: AC5 three-state mapping core (pure, no I/O).

classify maps a delivered output's recorded state to one AC5 state with a
fixed Turkish text, or to a non-triple marker whose text another slice owns.
Ladder (first match wins, fail-closed: an odd input lands on the lower state):
  1. unknown_outcome is not False (K95, never upgraded)  -> UNKNOWN
  2. outcome not an OutcomeStatus member (None, raw str, ...) -> UNKNOWN
  3. CANCELLED -> CANCELLED marker; ERROR -> N4_FAILURE marker
  4. SUCCESS: verification FAILED -> N4_FAILURE marker;
     PASSED with a valid evidence record -> VERIFIED;
     anything else (not_run, inconclusive, no evidence, malformed) -> UNVERIFIED
No path returns VERIFIED without a valid evidence record. The result carries
the code and text only; what goes on the wire is the caller's decision.
"""

from dataclasses import dataclass
from enum import Enum
from typing import Optional

from jarvis.contracts import OutcomeStatus, VerificationStatus
from jarvis.job_status import _verified  # the same evidence check the job card applies, so state and card agree


class State(str, Enum):
    VERIFIED = "verified"
    UNVERIFIED = "unverified"
    UNKNOWN = "unknown"
    N4_FAILURE = "n4_failure"  # not in the triple; FAILVIS1 owns its text
    CANCELLED = "cancelled"  # not in the triple (K166)


TEXT = {
    State.VERIFIED: "Doğrulandı",
    State.UNVERIFIED: "Üretildi, doğrulanmadı",
    State.UNKNOWN: "Bilinmiyor",
}


@dataclass(frozen=True)
class Result:
    code: State
    text: Optional[str]  # None for the two markers


def _result(code):
    return Result(code, TEXT.get(code))


def classify(outcome, verification, evidence, *, unknown_outcome=False) -> Result:
    """The AC5 state for one delivered output; never raises (see the module ladder)."""
    if unknown_outcome is not False or type(outcome) is not OutcomeStatus:
        return _result(State.UNKNOWN)
    if outcome is OutcomeStatus.CANCELLED:
        return _result(State.CANCELLED)
    if outcome is not OutcomeStatus.SUCCESS:
        return _result(State.N4_FAILURE)
    if type(verification) is not VerificationStatus:
        return _result(State.UNVERIFIED)
    if verification is VerificationStatus.FAILED:
        return _result(State.N4_FAILURE)
    if verification is VerificationStatus.PASSED and _verified(evidence) is not None:
        return _result(State.VERIFIED)
    return _result(State.UNVERIFIED)
