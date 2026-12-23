"""E1LOCAL1: fixed Turkish answers for the time, the date, a greeting and thanks, with no model turn.

answer() gives the reply text, or None: the turn then goes to the brain as today. None is always the safe result, so
a phrase is answered only when it stands in the closed list below AND router_tr gives it the same L0 intent. A phrase
that can point back into the talk ("hangi gün", "tarih ne", "saati söyler misin", "peki saat kaç") or can carry a
consent ("tamam teşekkürler") is left out on purpose. The raw text is checked first: normalize drops a flag or a
currency sign, and with it the question. Pure: no I/O, no clock read, no log; nothing raises.
"""
from __future__ import annotations

import math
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
_HELP = " Nasıl yardımcı olabilirim?"

# The only characters a text may hold. The marks are those of the Turkish letters, for a text with split accents.
_PLAIN = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789ÇĞİÖŞÜçğıöşüÂÎÛâîû"
                   "\u0302\u0306\u0307\u0308\u0327" " '\u2019.,!?:;-")
# What may end a greeting or thanks besides: smiling faces, a waving hand, folded hands, a red heart.
_FRIENDLY = "\U0001f600\U0001f601\U0001f603\U0001f604\U0001f60a\U0001f642\U0001f917\u263a\U0001f44b\U0001f64f\u2764"

# Everything below is in router_tr.normalize form. A filler is skipped only beside a time or date question: beside
# thanks or a greeting it can be a question of its own ("Teşekkürler. Şimdi?").
_FILLER = frozenset({"jarvis", "hey", "lutfen", "acaba", "simdi", "bana"})
_ASKED = {
    _TIME: ("saat kac", "saat kactir", "saat kac oldu", "saat kac olmus", "su an saat kac", "suan saat kac",
            "saat su an kac", "tam olarak saat kac"),
    _DATE: ("bugun gunlerden ne", "gunlerden ne", "bugunun tarihi ne", "bugunun tarihi nedir", "bugun ayin kaci",
            "bugun hangi gun", "bugun ne gun", "hangi gundeyiz", "ayin kacindayiz", "bugun ayin kacindayiz",
            "haftanin hangi gunundeyiz"),
}
_SAID = {
    "thanks": {
        "Rica ederim!": ("tesekkurler", "tesekkur ederim", "cok tesekkurler", "cok tesekkur ederim", "sagol", "sag ol",
                         "cok sagol", "cok sag ol", "sagolun", "sag olun", "sagolasin", "sag olasin", "eyvallah",
                         "tsk", "eline saglik"),
    },
    "greet": {
        "Merhaba!" + _HELP: ("merhaba", "merhabalar", "selam", "selamlar", "slm", "mrb", "hey", "hey jarvis"),
        "Aleyküm selam!" + _HELP: ("selamun aleykum",),
        "Günaydın!" + _HELP: ("gunaydin",),
        "Tünaydın!" + _HELP: ("tunaydin",),
        "İyi akşamlar!": ("iyi aksamlar",),
        "İyi günler!": ("iyi gunler",),
        "İyi geceler!": ("iyi geceler",),
        "Görüşürüz!": ("gorusuruz", "hosca kal", "hoscakal", "gule gule"),
    },
}
# phrase -> (the router intent it must have, the fixed reply or None when the clock gives it)
_CLOCKED = {phrase: (intent, None) for intent, phrases in _ASKED.items() for phrase in phrases}
_PHRASES = dict(_CLOCKED)
_PHRASES.update({form: (intent, reply) for intent, replies in _SAID.items()
                 for reply, phrases in replies.items() for phrase in phrases
                 for form in ((phrase,) if "jarvis" in phrase else (phrase, phrase + " jarvis", "jarvis " + phrase))})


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
    """The fixed reply to text, or None for the brain.

    attachments: the turn's attachment ids, a tuple; only an empty one is answered here.
    now: wall clock in epoch seconds. tz: minutes east of UTC.
    """
    if type(text) is not str or len(text) > MAX_TEXT:
        return None
    if type(attachments) is not tuple or attachments:
        return None
    try:
        raw = text.replace("\u263a\ufe0f", "\u263a").replace("\u2764\ufe0f", "\u2764").rstrip(" ")
        words = raw.rstrip(_FRIENDLY + " ")
        if not _PLAIN.issuperset(words):
            return None
        norm = router_tr.normalize(words)
        found = _PHRASES.get(norm) or _CLOCKED.get(" ".join(w for w in norm.split() if w not in _FILLER))
        if found is None or (words != raw and found[1] is None):  # no emoji beside a time or date question
            return None
        route = router_tr.route(words)
        if (route.lane, route.intent) != ("L0", found[0]):
            return None
    except Exception:  # a router fault costs only the fast answer; the text stays out of any message
        return None
    intent, reply = found
    if reply is not None:
        return reply
    local = _local(now, tz)
    if local is None:
        return None
    if intent == _TIME:
        return f"Saat {local.hour:02d}:{local.minute:02d}."
    return f"Bugün {local.day} {_MONTHS[local.month - 1]} {local.year}, {_DAYS[local.weekday()]}."
