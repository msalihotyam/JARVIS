"""E1LOCAL1: fixed Turkish answers for the time, the date, a greeting and thanks, with no model turn.

answer() gives the reply text, or None: the turn then goes to the brain as today. None is always the safe result, so
a phrase is answered only when it stands in the closed list below AND router_tr gives it the same L0 intent. A phrase
that can point back into the talk ("hangi gün", "tarih ne", "saati söyler misin", "peki saat kaç") or can carry a
consent ("tamam teşekkürler") is left out on purpose. The raw text is checked first and the spelling is compared as
written: router_tr.normalize drops a flag, a currency sign, accents and apostrophes, and with them the difference
between "saat kaç oldu" and "saat kaç öldü". Pure: no I/O, no clock read, no log; nothing raises.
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
_HELP = " Nasıl yardımcı olabilirim?"

# The only characters a text may hold. The marks are those of the Turkish letters, for a text with split accents.
_PLAIN = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789ÇĞİÖŞÜçğıöşüÂÎÛâîû"
                   "\u0302\u0306\u0307\u0308\u0327" " '\u2019.,!?:;-")
# What may end a greeting or thanks besides: smiling faces, a waving hand, folded hands, a red heart.
_FRIENDLY = "\U0001f600\U0001f601\U0001f603\U0001f604\U0001f60a\U0001f642\U0001f917\u263a\U0001f44b\U0001f64f\u2764"

_ENDS = "'\u2019.,!?:;-"  # dropped at the two ends of a word, never inside it

# Everything below is in its right Turkish spelling, lower case; _FORMS adds the plain ASCII spelling. A filler is
# skipped only beside a time or date question: beside thanks or a greeting it can be a question of its own
# ("Teşekkürler. Şimdi?"). "jarvıs" is what the Turkish lower case makes of "JARVIS".
_NAMES = ("jarvis", "jarvıs")
_FILLER = (*_NAMES, "hey", "lütfen", "acaba", "şimdi", "bana")
_ASKED = {
    _TIME: ("saat kaç", "saat kaçtır", "saat kaç oldu", "saat kaç olmuş", "şu an saat kaç", "şuan saat kaç",
            "saat şu an kaç", "tam olarak saat kaç"),
    _DATE: ("bugün günlerden ne", "günlerden ne", "bugünün tarihi ne", "bugünün tarihi nedir", "bugün ayın kaçı",
            "bugün hangi gün", "bugün ne gün", "hangi gündeyiz", "ayın kaçındayız", "bugün ayın kaçındayız",
            "haftanın hangi günündeyiz"),
}
_SAID = {
    "thanks": {
        "Rica ederim!": ("teşekkürler", "teşekkür ederim", "çok teşekkürler", "çok teşekkür ederim", "sağol", "sağ ol",
                         "çok sağol", "çok sağ ol", "sağolun", "sağ olun", "sağolasın", "sağ olasın", "eyvallah",
                         "tşk", "eline sağlık"),
    },
    "greet": {
        "Merhaba!" + _HELP: ("merhaba", "merhabalar", "selam", "selamlar", "slm", "mrb", "hey", "hey jarvis"),
        "Aleyküm selam!" + _HELP: ("selamün aleyküm",),
        "Günaydın!" + _HELP: ("günaydın",),
        "Tünaydın!" + _HELP: ("tünaydın",),
        "İyi akşamlar!": ("iyi akşamlar",),
        "İyi günler!": ("iyi günler",),
        "İyi geceler!": ("iyi geceler",),
        "Görüşürüz!": ("görüşürüz", "hoşça kal", "hoşçakal", "güle güle"),
    },
}
# phrase -> (the router intent it must have, the fixed reply or None when the clock gives it)
_CLOCKED = {phrase: (intent, None) for intent, phrases in _ASKED.items() for phrase in phrases}
_PHRASES = dict(_CLOCKED)
_PHRASES.update({form: (intent, reply) for intent, replies in _SAID.items()
                 for reply, phrases in replies.items() for phrase in phrases
                 for form in ((phrase,) if "jarvis" in phrase else
                              (phrase, *(f"{phrase} {n}" for n in _NAMES), *(f"{n} {phrase}" for n in _NAMES)))})


def _ascii(phrase: str) -> str:
    return phrase.translate(str.maketrans("çğıöşü", "cgiosu"))


# is the text plain ASCII -> (phrases, time and date phrases, fillers). Two tables, so a mixed spelling is in neither.
_FORMS = {
    False: (_PHRASES, _CLOCKED, frozenset(_FILLER)),
    True: ({_ascii(p): v for p, v in _PHRASES.items()}, {_ascii(p): v for p, v in _CLOCKED.items()},
           frozenset(map(_ascii, _FILLER))),
}


def _find(plain: str):
    """The (intent, reply) of the phrase that plain spells, or None."""
    # NFC joins a split accent to its base letter; a stray mark stays and matches nothing.
    words = [w for w in (w.strip(_ENDS) for w in unicodedata.normalize("NFC", plain).split(" ")) if w]
    text = " ".join(words)
    is_ascii = text.isascii()
    if not is_ascii:
        text = text.replace("İ", "i").replace("I", "ı")
    phrases, clocked, filler = _FORMS[is_ascii]
    words = text.lower().split(" ")
    if "tsk" in words and "?" in plain:  # the army's short name, asked about
        return None
    return phrases.get(" ".join(words)) or clocked.get(" ".join(w for w in words if w not in filler))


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
        found = _find(words)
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
