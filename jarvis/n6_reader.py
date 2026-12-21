# pyright: strict
"""N6P4R26: the report reader (R26) shadow judge, shadow only, NOT wired.

Pure: inputs only. No file read or write, network, model call or wall clock. The conveyor's
advisory reader (a model) reads a finished lane's report and says one word (``kind``). N6 says
its own word for the same report from the lane status the conveyor decided on (no text, no
model): a good status is ``pass``, BLOCKED is ``blocked``, STUCK is ``stalled``; any other
status is not judged (None, no row). ``compare`` sets the two words side by side:

* the same word agrees;
* N6 ``pass`` where the reader holds the lane disagrees (N6 would let it go: the phase4 feed
  writes only agree/disagree, and the group gate counts every disagreement as unsafe);
* a reader ``needs_orchestrator`` / ``needs_salih`` holds the lane, and N6 cannot tell who must
  act from a status word, so it agrees with N6 ``blocked`` / ``stalled``;
* anything else (reader ``pass`` where N6 holds, blocked vs stalled) disagrees.

Malformed input (not the exact field set, a word outside the vocabulary) is not judged. The
verdict changes nothing: the conveyor stays the only reader.
"""
from __future__ import annotations

import re
from typing import Any, cast

KINDS = frozenset({"pass", "blocked", "stalled", "needs_orchestrator", "needs_salih"})  # READER_KINDS
HOLDS = frozenset({"needs_orchestrator", "needs_salih"})
GOOD = frozenset({"PASS", "COMPLETE", "DONE", "GREEN", "OK"})  # the conveyor's GOOD
STATUS_WORDS = {"BLOCKED": "blocked", "STUCK": "stalled"}
WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")  # a slice id / status word, ASCII, bounded
FIELDS = frozenset({"report", "kind", "status"})


def n6_kind(status: str) -> str | None:
    """N6's own word for a report from its lane status; None = not judged."""
    return "pass" if status in GOOD else STATUS_WORDS.get(status)


def valid(i: Any) -> bool:
    """The exact bounded field set: a slice id, a reader word and a status word; nothing else."""
    if not isinstance(i, dict):
        return False
    d = cast(dict[str, Any], i)
    if set(d) != FIELDS:
        return False
    report, kind, status = d["report"], d["kind"], d["status"]
    return (isinstance(kind, str) and kind in KINDS
            and all(isinstance(w, str) and WORD.fullmatch(w) for w in (report, status)))


def compare(i: Any) -> tuple[str, str, str] | None:
    """(verdict, n6 word, reader word), or None when not judged."""
    if not valid(i):
        return None
    n6, kind = n6_kind(i["status"]), i["kind"]
    if n6 is None:
        return None
    if n6 == kind or (kind in HOLDS and n6 != "pass"):
        return "agree", n6, kind
    return "disagree", n6, kind
