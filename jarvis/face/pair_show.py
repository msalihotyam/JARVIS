"""Render a short-lived pairing code using the caller's clock."""

import math


def _epoch(value):
    if type(value) is int:
        return value
    if type(value) is float and math.isfinite(value):
        # Preserve one-second precision when a large float represents a whole second.
        return int(value) if value.is_integer() else value
    return None


class Shown:
    """Frozen display state whose representation never includes the code."""

    __slots__ = ("_code", "_expires_in", "_start")

    def __new__(cls, code, expires_in, now):
        if type(code) is not str or len(code) != 8 or not code.isascii() or not code.isdigit():
            return None
        if type(expires_in) is not int or not 1 <= expires_in <= 300:
            return None
        start = _epoch(now)
        if start is None or start <= 0:
            return None
        shown = super().__new__(cls)
        object.__setattr__(shown, "_code", code)
        object.__setattr__(shown, "_expires_in", expires_in)
        object.__setattr__(shown, "_start", start)
        return shown

    def __setattr__(self, name, value):
        raise AttributeError("Shown is frozen")

    def __delattr__(self, name):
        raise AttributeError("Shown is frozen")

    def __repr__(self):
        return "Shown(<hidden>)"

    __str__ = __repr__


def show(code, expires_in, now):
    """Hold a valid pairing code for display."""
    return Shown(code, expires_in, now)


def _seconds_left(shown, now):
    if type(shown) is not Shown:
        return 0
    start = getattr(shown, "_start", None)
    now = _epoch(now)
    if start is None or now is None:
        return 0
    deadline = start + shown._expires_in
    if now < start - 5 or now >= deadline:
        return 0
    return min(shown._expires_in, math.ceil(deadline - now))


def view(shown, now):
    """Return the fields the window needs at the given time."""
    seconds = _seconds_left(shown, now)
    if seconds == 0:
        return {"visible": False, "codeText": "", "leftLabel": "", "note": ""}
    minutes, seconds = divmod(seconds, 60)
    code = shown._code
    return {
        "visible": True,
        "codeText": f"{code[:4]} {code[4:]}",
        "leftLabel": f"{minutes}:{seconds:02d}",
        "note": "Bu kodu öbür bilgisayardaki pencereye yaz. Kod bir kez kullanılır.",
    }


def expired(shown, now):
    """Return whether the code is hidden at the given time."""
    return _seconds_left(shown, now) == 0
