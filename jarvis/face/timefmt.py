"""FACETIME1B: the Turkish time phrases the window shows, as pure functions.

Times are epoch seconds (UTC); tz is minutes east of UTC (default 180). Every division floors.
A bad argument gives "" and nothing raises; a bad tz means 180.
"""
import math
from datetime import datetime, timedelta

_EPOCH = datetime(1970, 1, 1)  # naive: local time is plain arithmetic, no platform clock call
_MAX_TS = 4102444800
_MAX_SPAN = 8640000
_DAYS = ("Pzt", "Sal", "Çar", "Prş", "Cum", "Cmt", "Paz")


def _num(value, high):
    """The value when it is a finite int/float in 0 .. high, else None."""
    # exact type by identity: `in (int, float)` would call a metaclass __eq__; no subclass reaches a comparison
    kind = type(value)
    if (kind is not int and kind is not float) or (kind is float and not math.isfinite(value)):
        return None
    return value if 0 <= value <= high else None


def _tz(tz) -> int:
    return tz if type(tz) is int and -720 <= tz <= 840 else 180


def _local(ts, tz: int) -> datetime:
    return _EPOCH + timedelta(seconds=math.floor(ts) + tz * 60)


def _day(ts, tz: int) -> int:
    return int((math.floor(ts) + tz * 60) // 86400)


def ago(then, now, tz=180) -> str:
    then, now, tz = _num(then, _MAX_TS), _num(now, _MAX_TS), _tz(tz)
    if then is None or now is None:
        return ""
    d = now - then
    if d < -60:
        return ""
    if d < 60:
        return "az önce"
    if d < 3600:
        return f"{int(d // 60)} dk önce"
    days = _day(now, tz) - _day(then, tz)
    if days == 0 or d < 6 * 3600:
        return f"{int(d // 3600)} saat önce"
    if days == 1:
        return "dün"
    if d < 7 * 86400:
        return f"{days} gün önce"
    local = _local(then, tz)
    return f"{local.day:02d}.{local.month:02d}.{local.year:04d}"


def left(until, now) -> str:
    until, now = _num(until, _MAX_TS), _num(now, _MAX_TS)
    if until is None or now is None:
        return ""
    r = until - now
    if r <= 0:
        return "süresi doldu"
    if r < 3600:
        return f"{max(1, int(r // 60))} dk kaldı"
    if r < 48 * 3600:
        return f"{int(r // 3600)} sa kaldı"
    return f"{int(r // 86400)} gün kaldı"


def clock(ts, tz=180) -> str:
    ts = _num(ts, _MAX_TS)
    if ts is None:
        return ""
    local = _local(ts, _tz(tz))
    return f"{local.hour:02d}:{local.minute:02d}"


def day_clock(ts, tz=180) -> str:
    ts = _num(ts, _MAX_TS)
    if ts is None:
        return ""
    local = _local(ts, _tz(tz))
    return f"{_DAYS[local.weekday()]} {local.hour:02d}:{local.minute:02d}"


def elapsed(seconds) -> str:
    seconds = _num(seconds, _MAX_SPAN)
    if seconds is None:
        return ""
    h, rest = divmod(math.floor(seconds), 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def age(seconds) -> str:
    seconds = _num(seconds, _MAX_SPAN)
    if seconds is None:
        return ""
    if seconds < 60:
        return "<1 dk"
    h, m = divmod(math.floor(seconds) // 60, 60)
    if not h:
        return f"{m} dk"
    return f"{h} sa {m} dk" if m else f"{h} sa"
