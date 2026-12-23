"""E1LOCAL1: fixed Turkish answers for the time and the date, with no model turn.

Only these two: their answer is a fact the clock gives. A fixed reply to a greeting or a thanks sounds soulless
("ruhsuz") and is boring (Salih, 23 Dec 2026), so those always go to the brain.

answer() gives the reply text, or None: the turn then goes to the brain. None is always the safe result, so a phrase
is answered only when it stands in the closed list below AND router_tr gives it the same L0 intent. A phrase that can
point back into the talk ("hangi gün", "tarih ne", "saati söyler misin", "peki saat kaç") is left out on purpose. The
raw text is checked first and the spelling is compared as written: router_tr.normalize drops a flag, a currency sign,
accents and apostrophes, and with them the difference between "saat kaç oldu" and "saat kaç öldü". Pure: no I/O, no
clock read, no log; nothing raises.
"""
from __future__ import annotations

import math
import unicodedata
from datetime import datetime, timedelta

from jarvis import router_tr

MAX_TEXT = 80  # characters; no listed phrase comes near it
_MIN_TS = 1767225600  # 2026-01-01 UTC: a monotonic reading is no wall clock
_MAX_TS = 4102444800  # 2100-01-01 UTC, as face/timefmt.py
_EPOCH = datetime(1970, 1, 1)  # naive: local time is plain arithmetic, no platform clock call
_DAYS = ("Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar")
_MONTHS = ("Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran", "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım",
           "Aralık")
_TIME, _DATE = "time.now", "date.today"

# The only characters a text may hold. The marks are those of the Turkish letters, for a text with split accents.
_PLAIN = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789ÇĞİÖŞÜçğıöşüÂÎÛâîû"
                   "\u0302\u0306\u0307\u0308\u0327" " '\u2019.,!?:;-")

_ENDS = "'\u2019.,!?:;-"  # dropped at the two ends of a word, never inside it

# Everything below is in its right Turkish spelling, lower case; _FORMS adds the plain ASCII spelling. A filler is
# skipped beside a question. "jarvıs" is what the Turkish lower case makes of "JARVIS".
_FILLER = ("jarvis", "jarvıs", "hey", "lütfen", "acaba", "şimdi", "bana")
_ASKED = {
    _TIME: ("saat kaç", "saat kaçtır", "saat kaç oldu", "saat kaç olmuş", "şu an saat kaç", "şuan saat kaç",
            "saat şu an kaç", "tam olarak saat kaç"),
    _DATE: ("bugün günlerden ne", "günlerden ne", "bugünün tarihi ne", "bugünün tarihi nedir", "bugün ayın kaçı",
            "bugün hangi gün", "bugün ne gün", "hangi gündeyiz", "ayın kaçındayız", "bugün ayın kaçındayız",
            "haftanın hangi günündeyiz"),
}
_PHRASES = {phrase: intent for intent, phrases in _ASKED.items() for phrase in phrases}  # -> the router intent it needs


def _ascii(phrase: str) -> str:
    return phrase.translate(str.maketrans("çğıöşü", "cgiosu"))


# is the text plain ASCII -> (phrases, fillers). Two tables, so a mixed spelling is in neither.
_FORMS = {
    False: (_PHRASES, frozenset(_FILLER)),
    True: ({_ascii(p): v for p, v in _PHRASES.items()}, frozenset(map(_ascii, _FILLER))),
}


def _find(plain: str) -> str | None:
    """The intent of the phrase that plain spells, or None."""
    # NFC joins a split accent to its base letter; a stray mark stays and matches nothing.
    words = [w for w in (w.strip(_ENDS) for w in unicodedata.normalize("NFC", plain).split(" ")) if w]
    text = " ".join(words)
    is_ascii = text.isascii()
    if not is_ascii:
        text = text.replace("İ", "i").replace("I", "ı")
    phrases, filler = _FORMS[is_ascii]
    return phrases.get(" ".join(w for w in text.lower().split(" ") if w not in filler))


def _local(now, tz) -> datetime | None:
    """The local time of epoch seconds now at tz minutes east of UTC, or None when either is not usable."""
    if type(now) is not int and type(now) is not float:
        return None
    if not _MIN_TS <= now <= _MAX_TS:  # NaN and the infinities fail this too
        return None
    if type(tz) is not int or not -720 <= tz <= 840:  # no fallback zone: a wrong hour is worse than a slow one
        return None
    return _EPOCH + timedelta(seconds=math.floor(now) + tz * 60)


def answer(text, attachments, now, tz) -> str | None:
    """The time or date text asks for, or None for the brain.

    attachments: the turn's attachment ids, a tuple; only an empty one is answered here.
    now: wall clock in epoch seconds. tz: minutes east of UTC.
    """
    if type(text) is not str or len(text) > MAX_TEXT:
        return None
    if type(attachments) is not tuple or attachments:
        return None
    try:
        if not _PLAIN.issuperset(text):
            return None
        intent = _find(text)
        if intent is None:
            return None
        route = router_tr.route(text)
        if (route.lane, route.intent) != ("L0", intent):
            return None
    except Exception:  # a router fault costs only the fast answer; the text stays out of any message
        return None
    local = _local(now, tz)
    if local is None:
        return None
    if intent == _TIME:
        return f"Saat {local.hour:02d}:{local.minute:02d}."
    return f"Bugün {local.day} {_MONTHS[local.month - 1]} {local.year}, {_DAYS[local.weekday()]}."
