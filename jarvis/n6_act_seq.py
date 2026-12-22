# pyright: strict
"""N6ACTSEQ1: R31 act step: dispatch the integration ``n6_intseq.sequence`` chose. NOT WIRED.

``act`` hands the head of the chosen order to the injected ``dispatch``, at most once, and only
when the takeover check answers exactly True for R31, the sha the order was judged on is still
main, and the head's only verdict is "ordered". Anything else dispatches nothing and says why.
Only the head goes: once it lands main moves, so the rest of a batch has to be judged again.

Caller contract:
- ``Choice.main_sha`` is the sha that was passed to ``sequence`` (a Sequence does not carry it).
- ``dispatch(int_id)`` returns True when it started the integration. It may raise or return
  anything else only when nothing started: the id is then eligible again.
- ``seen`` maps a dispatched id to the main sha it went out on. The key is the id alone, so a
  moved main never sends the same integration twice. Keeping it across restarts, and removing an
  id for a deliberate retry, is the caller's job.

No file, git, network, process, model or clock here; ``act`` never raises an ``Exception``.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import NamedTuple

from jarvis.n6_intseq import Sequence

GROUP = "R31"
_SHA = re.compile(r"[0-9a-f]{40}")


@dataclass(frozen=True)
class Choice:
    sequence: Sequence
    main_sha: str  # the main sha the sequence was judged on


class Result(NamedTuple):
    outcome: str  # dispatched | refused | failed (dispatch was called but started nothing)
    reason: str
    int_id: str = ""


def _head(choice: object, main_sha: object) -> tuple[str, str]:
    """(the id to dispatch, "") or ("", why nothing may be dispatched)."""
    if type(choice) is not Choice or type(choice.sequence) is not Sequence:
        return "", "choice is not a judged sequence"
    if type(main_sha) is not str or not _SHA.fullmatch(main_sha):
        return "", "main sha is not 40-hex"
    if choice.main_sha != main_sha:
        return "", "stale base: main moved since the choice was judged"
    if not choice.sequence.ordered:
        return "", "nothing is ordered"
    head = choice.sequence.ordered[0]
    # every verdict, not Sequence.verdict's first: a malformed candidate can share a good one's id
    if type(head) is not str or {v for i, v, _ in choice.sequence.verdicts if i == head} != {"ordered"}:
        return "", "unknown candidate: its only verdict is not ordered"
    return head, ""


def act(choice: object, main_sha: object, taken_over: Callable[[str], object],
        dispatch: Callable[[str], object], seen: dict[str, object]) -> Result:
    """Dispatch the chosen integration once, or nothing with the reason."""
    try:
        yes = taken_over(GROUP) is True
    except Exception as e:  # noqa: BLE001 - an unreadable takeover record is a no
        return Result("refused", f"takeover check failed: {type(e).__name__}")
    if not yes:
        return Result("refused", f"{GROUP} is not taken over")
    try:
        head, why = _head(choice, main_sha)
    except Exception as e:  # noqa: BLE001 - a malformed choice is a refusal, never a crash
        return Result("refused", f"choice is unreadable: {type(e).__name__}")
    if why:
        return Result("refused", why)
    if type(seen) is not dict:
        return Result("refused", "seen is not a dict")
    token = object()
    # reserved before the call, in one step: a reentrant or parallel act never dispatches it twice
    if seen.setdefault(head, token) is not token:
        return Result("refused", "already dispatched", head)
    try:
        started = dispatch(head) is True
        why = "" if started else "dispatch did not confirm a start"
    except Exception as e:  # noqa: BLE001 - reported as failed, by type name only
        started, why = False, f"dispatch raised {type(e).__name__}"
    if not started:
        seen.pop(head, None)
        return Result("failed", why, head)
    seen[head] = main_sha
    return Result("dispatched", "", head)
