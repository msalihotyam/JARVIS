# pyright: strict
"""N6R26JUDGE2RL: the report reader (R26) shadow judge that says only what its input proves.

After a takeover N6 speaks for R26 only on blocked and stalled reports. Every other report stays
with the conveyor's reader.

Pure, like ``jarvis.n6_reader`` (its words and ``valid`` are used here): the bounded words
{report, kind, status} only, never report text; no file, network, model call or clock. Status
BLOCKED is ``blocked`` and STUCK is ``stalled``. A good status proves that the lane finished, not
that nothing is open, so it is not judged (None, no row), as is anything malformed or unknown.
"""
from __future__ import annotations

from typing import Any, cast

from jarvis.n6_reader import HOLDS, STATUS_WORDS, valid


def compare(i: Any) -> tuple[str, str, str] | None:
    """(verdict, n6 word, reader word), or None when not judged. Never raises.

    The same word agrees; a reader word that holds the lane (``HOLDS``) agrees too, as a status
    word cannot tell who must act; anything else disagrees."""
    if type(i) is not dict:
        return None
    d = cast(dict[Any, Any], i)
    if any(type(w) is not str for pair in d.items() for w in pair):  # a subclass could raise in valid()
        return None
    if not valid(d):
        return None
    n6, kind = STATUS_WORDS.get(d["status"]), d["kind"]
    if n6 is None:
        return None
    return ("agree" if n6 == kind or kind in HOLDS else "disagree"), n6, kind
