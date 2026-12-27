"""DAYSUM1: "Bugün ne yaptın?" - one pure formatter for the on-request answer and the evening summary.

summarize(rows, now, offset_minutes) turns (title, state, started_ms, ended_ms|None) rows into fixed
Turkish text for the local day [00:00, 24:00) at UTC+offset_minutes. Stdlib only, no I/O, no wall
clock; it never raises - unusable input gives the fixed REFUSED line.
local_day / local_minute / summarize_at take wall-clock seconds from the caller (DAYTICK1).
"""

import unicodedata
from datetime import datetime, timedelta, timezone

EMPTY = "Bugün kayıtlı iş yok."
REFUSED = "Günlük özet hazırlanamadı."
MAX_LINES = 20
TITLE_MAX = 80
UNTITLED = "(başlıksız)"
UNKNOWN_OUTCOME = "unknown_outcome"  # job_registry.UNKNOWN_OUTCOME (copied: this module imports nothing of the app)
DURUM = {
    "done": "bitti",
    "failed": "olmadı",
    "stopped": "durduruldu",
    "running": "sürüyor",
    UNKNOWN_OUTCOME: "sonucu bilinmiyor",
}
OTHER = "durumu belirsiz"
_ORDER = (*DURUM.values(), OTHER)
_ENDED_CLAIMS = frozenset({"done", "failed", "stopped"})
_DAY_MS = 86_400_000
_OFFSET_MAX = 14 * 60


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _title(value):
    if not isinstance(value, str):
        return UNTITLED
    # control/format chars are dropped; whitespace controls (newline, tab) become one space so words stay apart
    text = "".join(" " if ch.isspace() else ch for ch in value if ch.isspace() or not unicodedata.category(ch).startswith("C"))
    text = " ".join(text.split())[:TITLE_MAX].rstrip()
    return text or UNTITLED


def _durum(state, ended):
    if type(state) is not str:  # before any lookup: an unhashable state costs its own row, not the whole day
        return OTHER
    if ended is None and state in _ENDED_CLAIMS:
        return DURUM["running"]  # ended None means still running: an end claim without an end time is not trusted
    return DURUM.get(state, OTHER)


def _day_start_ms(now, offset_minutes):
    offset_ms = offset_minutes * 60_000
    now_ms = int(now.timestamp() * 1000)
    return (now_ms + offset_ms) // _DAY_MS * _DAY_MS - offset_ms


def summarize(rows, now, offset_minutes=180):
    """Turkish day summary text; EMPTY for no job today, REFUSED when now/offset/rows are unusable."""
    try:
        if not isinstance(now, datetime) or now.utcoffset() is None:
            return REFUSED
        if not _is_int(offset_minutes) or abs(offset_minutes) > _OFFSET_MAX:
            return REFUSED
        start = _day_start_ms(now, offset_minutes)
        end = start + _DAY_MS
        jobs = []
        for row in rows:
            if not isinstance(row, (tuple, list)) or len(row) != 4:
                continue
            title, state, started, ended = row
            if not _is_int(started) or not (ended is None or _is_int(ended)):
                continue
            if start <= started < end:
                jobs.append((started, _title(title), _durum(state, ended)))
    except Exception:
        return REFUSED
    if not jobs:
        return EMPTY
    jobs.sort()
    counts = {durum: 0 for durum in _ORDER}
    for _, _, durum in jobs:
        counts[durum] += 1
    head = ", ".join(f"{n} {durum}" for durum, n in counts.items() if n)
    lines = [f"Bugün {len(jobs)} iş: {head}"]
    lines += [f"• {title} — {durum}" for _, title, durum in jobs[:MAX_LINES]]
    if len(jobs) > MAX_LINES:
        lines.append(f"… ve {len(jobs) - MAX_LINES} iş daha")
    return "\n".join(lines)


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _aware(wall):
    """wall seconds as an aware UTC datetime, or None (bool, non-number, nan/inf, out of range)."""
    try:
        if isinstance(wall, bool) or not isinstance(wall, (int, float)) or wall != wall:
            return None
        return _EPOCH + timedelta(seconds=wall)  # not fromtimestamp: it raises for negative values on Windows
    except Exception:
        return None


def _local(wall, offset_minutes):
    now = _aware(wall)
    if now is None or not _is_int(offset_minutes) or abs(offset_minutes) > _OFFSET_MAX:
        return None
    try:
        return now + timedelta(minutes=offset_minutes)
    except Exception:
        return None


def local_day(wall, offset_minutes=180):
    """"YYYY-MM-DD" of the local day at UTC+offset_minutes, or None on bad input."""
    local = _local(wall, offset_minutes)
    return None if local is None else f"{local.year:04d}-{local.month:02d}-{local.day:02d}"


def local_minute(wall, offset_minutes=180):
    """Minutes since local midnight (0..1439), or None on bad input."""
    local = _local(wall, offset_minutes)
    return None if local is None else local.hour * 60 + local.minute


def summarize_at(rows, wall, offset_minutes=180):
    """summarize() at wall-clock seconds; REFUSED on bad input."""
    now = _aware(wall)
    return REFUSED if now is None else summarize(rows, now, offset_minutes)


UNSEEN_HEAD = "Görmediğin uyarılar:"


def with_unseen(text, alerts):
    """E3SERVICE1: the day text, then the alerts nobody has seen: one line each, at most MAX_LINES. Odd input adds nothing."""
    if type(text) is not str or type(alerts) not in (list, tuple):
        return text
    rows = [_title(a) for a in alerts if type(a) is str and a]
    if not rows:
        return text
    more = len(rows) - MAX_LINES
    return "\n".join([text, UNSEEN_HEAD, *("• " + a for a in rows[:MAX_LINES]),
                      *([f"… ve {more} uyarı daha"] if more > 0 else [])])
