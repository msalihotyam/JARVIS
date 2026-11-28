"""Insert dictated text at Python string offsets in a composer draft."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Draft:
    text: str
    cursor: int
    over: int


_LEFT_TIGHT = "([{\"'“‘"
_RIGHT_TIGHT = ".,;:!?)]}\"'”’…"


def _as_text(value: object) -> str:
    # Read the underlying value even if a str subclass overrides its methods.
    return str.__str__(value) if issubclass(type(value), str) else ""


def _as_int(value: object, fallback: int) -> int:
    kind = type(value)
    return int.__int__(value) if kind is not bool and issubclass(kind, int) else fallback


def insert(text: str, cursor: int, sel_end: int, addition: str, limit: int = 4000) -> Draft:
    """Replace the selected range with stripped dictation and any join spaces."""
    text = _as_text(text)
    addition = _as_text(addition).strip()
    size = len(text)
    cursor = min(size, max(0, _as_int(cursor, size)))
    sel_end = min(size, max(0, _as_int(sel_end, size)))
    if cursor > sel_end:
        cursor, sel_end = sel_end, cursor
    # Rule 9 excludes bool only for the offsets; a bool limit is the int it is.
    limit = int.__int__(limit) if issubclass(type(limit), int) else 4000
    if limit <= 0:
        limit = 4000
    if not addition:
        return Draft(text, cursor, max(0, size - limit))

    before = text[cursor - 1] if cursor else ""
    after = text[sel_end] if sel_end < size else ""
    left_space = " " if before and not before.isspace() and before not in _LEFT_TIGHT else ""
    right_space = " " if after and not after.isspace() and after not in _RIGHT_TIGHT else ""
    result = "".join((text[:cursor], left_space, addition, right_space, text[sel_end:]))
    return Draft(result, cursor + len(left_space) + len(addition), max(0, len(result) - limit))


def append(text: str, addition: str, limit: int = 4000) -> Draft:
    """Insert dictated text at the end of the draft."""
    text = _as_text(text)
    end = len(text)
    return insert(text, end, end, addition, limit)
