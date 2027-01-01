"""Does Salih's own message ask for the answer AS A PICTURE? (ASIMAGE1; a small closed rule: ASIMAGE3FIX)

Pure: text in, one bool out; no model, no file, no log. This is no reader of sentences: only a short,
plain message that ENDS with one of a few asking forms, and holds no stop word, is a yes. Everything
else (long, decorated, quoted, a question mark, a second line) is False, because False keeps the live
table and chart, and he can ask again in a short message.
"""
from __future__ import annotations

import unicodedata

MAX_CHARS = 400  # a longer message is not read at all
MAX_WORDS = 14
MAX_SENTENCES = 2

_FOLD = str.maketrans("İIığĞüÜşŞöÖçÇâÂîÎûÛ’", "iiigguussooccaaiiuu'")
_LETTERS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789")
_MARKS = frozenset(" .,!:%()-'")

# The form, read from the end of the message: "<picture> olarak" or "resmini", fillers, a verb, a small tail.
_PICTURE = frozenset({"resim", "gorsel", "png", "jpg", "jpeg"})
_SEND = frozenset("ver verin veriniz versene versenize veriver gonder gonderin gonderiniz gondersene gondersenize "
                  "gonderiver yolla yollayin yollasana at atin atsana ativer".split())
_ASK = _SEND | frozenset("goster gosterin gostersene gosteriver ciz cizin cizsene yap yapin yapsana hazirla "
                         "hazirlayin hazirlasana".split())
_WILL_YOU = frozenset({"misin", "misiniz"})
_POLITE_SEND = frozenset("verir verebilir gonderir gonderebilir yollar yollayabilir atar atabilir".split())
_POLITE = _POLITE_SEND | frozenset("gosterir gosterebilir cizer cizebilir yapar yapabilir hazirlar "
                                   "hazirlayabilir".split())
_GAP = frozenset("bana bize lutfen hemen simdi de da bunu buna artik bir renkli tablo tabloyu tablosunu grafik "
                 "grafigi grafigini cizelge cizelgesini satis aylik haftalik yillik".split())
# What "resmini" may follow: "kedinin resmini" and "pasaport resmini" are another picture.
_OF = frozenset("tablonun tablosunun grafigin grafiginin cizelgenin cizelgesinin raporun raporunun listenin "
                "listesinin bunun onun sonucun ve sonra etsem olmazsa".split())
_TAIL = frozenset("lutfen bana bize hemen simdi artik hadi haydi bunu tabloyu grafigi".split())

# One of these anywhere makes it a no: a refusal, a question, a condition, a task on a text, talk about the phrase.
_STOP = frozenset(
    "ne nedir neler neden niye nicin nasil kim kime kimin kac nerede hani acaba eger degil yok hayir "
    "asla hic hicbir dur durdur bekle vaz bos birak kalsin kalmasin mi mu miyim muyum miyiz muyuz misin musun "
    "misiniz musunuz miydi muydu yerine gibi adi adli ismi isimli sor sordu sormus soruyor der derim derken "
    "derdi denir denen dendi denmis denildi demis oku okur durun sil ilet yarin takdirde genelde genellikle".split())
_STOP_STARTS = (
    "hangi", "sakin", "vazgec", "istem", "gerek", "olma", "iptal", "unut", "bosver", "verme", "gonderme", "yollama", "cizme",
    "yapma", "atma", "gosterme", "hazirlama", "etme", "cevir", "tercume", "duzelt", "ozetle", "acikla", "yaz", "soyle",
    "soylu", "diy", "dedi", "deme", "deyi", "cumle", "kelime", "ifade", "komut", "buton", "dugme", "tus", "secene",
    "mesaj", "metin", "metni", "baslik", "basligi", "kisalt", "tekrarla", "kopyala", "buyur", "sozu")
_STOP_ENDS = ("sa", "se", "sam", "sem", "san", "sen", "sak", "sek", "saniz", "seniz", "salar", "seler",
              "inca", "ince", "unca", "unce")  # a condition, or a later time
_NO_CONDITION = frozenset("bursa borsa hisse kasa masa kisa aksam nisan insan hasan sen yuksek mumkunse".split())
_COURTESY = frozenset({("rica", "etsem"), ("zahmet", "olmazsa")})


def _sentences(text: str) -> list[list[str]] | None:
    """The folded words of each sentence, or None when the text is not plain."""
    out: list[list[str]] = []
    plain: list[str] = []
    for at, char in enumerate(text):
        before, after = text[at - 1:at], text[at + 1:at + 2]
        if char in _LETTERS:
            plain.append(char)
        elif char not in _MARKS:
            return None  # a quote, a backtick, "?", "~", a slash, an emoji, a hidden character, a new line
        elif char in ".:" and before.isdigit() and after.isdigit():
            plain.append(char)  # 1.250 and 10:30
        elif char == ":":
            return None  # what follows is somebody's text
        elif char in "-'":
            if before not in _LETTERS or after not in _LETTERS:
                return None  # a quote or a list item, not Ali'nin or e-posta
            plain.append(" ")
        elif char in ".!":
            if after not in ("", " "):
                return None  # a file name
            out.append("".join(plain).split())
            plain = []
        else:
            plain.append(f" {char} " if char in "()" else " ")
    out.append("".join(plain).split())
    return [words for words in out if words]


def _stops(words: list[str]) -> bool:
    for at, word in enumerate(words):
        if (*words[at - 1:at], word) in _COURTESY:
            continue
        if word in _STOP or word.startswith(_STOP_STARTS) or (word.endswith(_STOP_ENDS) and word not in _NO_CONDITION):
            return True
    return False


def _form_at(words: list[str]) -> int | None:
    """Where the asking form starts that ends this sentence; None without one."""
    at = len(words)
    while at and (words[at - 1] in _TAIL or words[at - 1].isdigit()):
        at -= 1
    polite = at > 0 and words[at - 1] in _WILL_YOU
    at -= polite
    verb = words[at - 1] if at > 0 else ""
    at -= 1
    end = at
    while at > 0 and words[at - 1] in _GAP:
        at -= 1
    if at > 1 and words[at - 1] == "olarak" and words[at - 2] in _PICTURE:
        if words[at - 2] == "gorsel" and "renkli" in words[at:end]:
            return None  # "gorsel olarak renkli" says how it looks
        return at - 2 if verb in (_POLITE if polite else _ASK) else None
    if at > 0 and words[at - 1] == "resmini" and (at == 1 or words[at - 2] in _OF):
        return at - 1 if verb in (_POLITE_SEND if polite else _SEND) else None
    return None


def wants_picture(text: object) -> bool:
    """True only for a short plain message that ends with an asking form and holds no stop word."""
    if type(text) is not str or len(text) > MAX_CHARS:
        return False
    sentences = _sentences(unicodedata.normalize("NFC", text.strip()).translate(_FOLD).lower())
    if not sentences or len(sentences) > MAX_SENTENCES or sum(map(len, sentences)) > MAX_WORDS:
        return False
    *first, last = sentences
    start = _form_at(last)
    return start is not None and not any(map(_stops, [*first, last[:start]]))
