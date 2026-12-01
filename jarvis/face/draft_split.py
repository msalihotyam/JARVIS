"""Cut the head off an over-long draft at a natural boundary (K21).

The user sends the draft in parts, each with its own Gönder. Pure text work:
nothing is lost (head + dropped whitespace + rest == text) and nothing is sent
here. Whitespace is whatever str.isspace() says, the same set strip() uses.
"""

from dataclasses import dataclass

DEFAULT_LIMIT = 4000
_MIN_LIMIT = 100
_SENTENCE_END = ".!?…"


@dataclass(frozen=True)
class Split:
    head: str
    rest: str
    parts: int


def _hard(text: str, end: int) -> int:
    """Cut at end, or one earlier so "\\r\\n" and surrogate pairs stay whole."""
    before, after = text[end - 1], text[end]
    if (before == "\r" and after == "\n") or ("\ud800" <= before <= "\udbff" and "\udc00" <= after <= "\udfff"):
        return end - 1
    return end


def _skip(text: str, index: int) -> int:
    while index < len(text) and text[index].isspace():
        index += 1
    return index


def _boundary(window: str) -> int | None:
    """Index of a whitespace char in the run to cut at, best preference first.

    A boundary counts only with non-whitespace before it, or the head would be empty.
    """
    last = window.rfind("\n")
    later = last
    while later > 0:  # blank line: two line breaks with only whitespace between
        earlier = window.rfind("\n", 0, later)
        if earlier < 0:
            break
        if earlier + 1 == later or window[earlier + 1:later].isspace():
            if window[:earlier].strip():
                return earlier
            break
        later = earlier
    if last > 0 and window[:last].strip():
        return last
    best = -1
    for mark in _SENTENCE_END:
        at = window.rfind(mark, 0, len(window) - 1)
        while at >= 0 and not window[at + 1].isspace():
            at = window.rfind(mark, 0, at)
        best = max(best, at)
    if best >= 0:
        return best + 1
    if window[-1].isspace():  # caller made sure the window is not all whitespace
        return len(window) - 1
    words = window.rsplit(None, 1)
    return len(window) - len(words[1]) - 1 if len(words) == 2 else None


def _step(text: str, start: int, limit: int) -> tuple[int, int]:
    """(head end, rest start) for the part that begins at start."""
    if len(text) - start <= limit:
        return len(text), len(text)
    end = start + limit
    window = text[start:end]
    if window.isspace():  # gap: no non-whitespace to end a head on
        cut = _hard(text, end)
        return cut, (cut if text[cut:cut + limit].isspace() else _skip(text, cut))
    found = _boundary(window)
    if found is None:
        cut = _hard(text, end)
        return cut, _skip(text, cut)
    return start + len(window[:found].rstrip()), _skip(text, start + found)


def split_head(text: str, limit: int = DEFAULT_LIMIT) -> Split:
    text = str.__str__(text) if issubclass(type(text), str) else ""
    kind = type(limit)
    limit = int.__int__(limit) if kind is not bool and issubclass(kind, int) else 0
    if limit < _MIN_LIMIT:
        limit = DEFAULT_LIMIT
    head_end, rest_start = _step(text, 0, limit)
    parts, start = 1, rest_start
    while start < len(text):
        parts += 1
        start = _step(text, start, limit)[1]
    return Split(text[:head_end], text[rest_start:], parts)
