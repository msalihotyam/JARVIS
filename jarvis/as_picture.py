"""Does Salih's own message ask for the answer AS A PICTURE? (ASIMAGE1; one reader: ASIMAGE3)

Pure: text in, one bool out; no model, no file, no log. Quoted text and file names go out first,
the rest is read as sentences and clauses, and every form passes the same check (`_request`).
In doubt the answer is False, because False keeps the live table and chart.
"""
from __future__ import annotations

import functools
import re
import unicodedata
from typing import NamedTuple

MAX_CHARS = 20_000  # a longer message is not read at all
WINDOW = 40  # words read on each side of a form, so a long clause costs one linear pass

_FOLD = str.maketrans({"İ": "i", "I": "i", "ı": "i", "ğ": "g", "Ğ": "g", "ü": "u", "Ü": "u", "ş": "s",
                       "Ş": "s", "ö": "o", "Ö": "o", "ç": "c", "Ç": "c", "\u0307": None,
                       "‘": "'", "’": "'"})
# Quoted text is not Salih's own wish. A fence that opens a line ends only at a line of its own, a
# run of backticks inside a line at a run of the same length; an unclosed quote runs to the end of
# the text. An apostrophe inside a word (Ali'nin) is no quote.
_QUOTED = re.compile(r"^[ \t]*(?P<fence>`{3,}|~{3,})[^\n`]*\n.*?(?:^[ \t]*(?P=fence)[`~]*[ \t\r]*$|\Z)"
                     r"|(?P<run>`+|~{3,}).*?(?:(?<![`~])(?P=run)(?![`~])|\Z)|\"[^\"]*(?:\"|\Z)|“[^”]*(?:”|\Z)|”[^”]*(?:”|\Z)"
                     r"|„[^“”]*(?:[“”]|\Z)|«[^»]*(?:»|\Z)|‹[^›]*(?:›|\Z)"
                     r"|(?<!\w)'(?:[^']|'(?=\w))*(?:'|\Z)|^[ \t]*>[^\n]*", re.S | re.M)
_TOKEN = re.compile(r"(?:[^\s,;:!?()…]|:(?=\S))+|[,;:!?()…\n]")
_NAME = re.compile(r"(?=.*[^\W\d_]).*(?:(?<!\.)\.\w|[/\\:@]|\w_|_\w)", re.S)  # ver.png, klasor/resim, resim_olarak
_COPY = re.compile(r"\([^()\n]*\)(?=\.\w)")  # the "(1)" of "ver (1).png" is a part of the name
_OTHER, _FILE = "_", "/"  # stand for a quote (means nothing) and for a file name

_PICTURE = {"resim": "resim", "gorsel": "resim", "png": "png", "jpg": "jpg", "jpeg": "jpg"}
_LIVE = frozenset({"tablo", "canli", "metin", "yazi", "liste"})
_FILLERS = frozenset({"bana", "bize", "lutfen", "hemen", "simdi", "de", "da", "bunu", "buna", "artik", "ama"})
_GIVE = frozenset(verb + end for verb, ends in {
    "ver": ("", "in", "iniz", "sene", "senize", "iver"),
    "gonder": ("", "in", "iniz", "sene", "senize", "iver"),
    "at": ("", "in", "iniz", "sana", "saniza", "iver")}.items() for end in ends)
_SHOW = frozenset("goster" + end for end in ("", "in", "iniz", "sene", "senize", "iver"))
_ASK = _GIVE | _SHOW | {"yolla", "ciz", "hazirla", "yap", "istiyorum", "istiyoruz", "isterim", "olsun"}
_POLITE = frozenset({"verir", "verebilir", "gonderir", "gonderebilir", "atar", "atabilir"})
_POLITE_ALL = _POLITE | {"gosterir", "gosterebilir", "yollar", "yollayabilir", "cizer", "cizebilir",
                         "hazirlar", "hazirlayabilir", "yapar", "yapabilir"}
_WILL_YOU = frozenset({"misin", "misiniz"})
_TAGS = (["olur", "mu"], ["tamam", "mi"])  # "resim olarak ver, olur mu?" is still a request

_VERB = r"(?:ver|gonder|goster|at|yolla|ciz|hazirla|yap)"
# Words of one that speaks or writes: what stands beside them is told, not asked.
_TOLD = re.compile(r"de(?:r(?:im|iz|ler|ken|di\w*|se\w*)?|di(?!g)\w*|m[ei](?!r)\w*|se[mn]?|y(?:ip|ince)"
                   r"|n(?:ince|ir|en|di\w*|se))"
                   r"|diy(?:en?|or\w*|ecek\w*)|yaz(?:iyor|mis)\w*"
                   r"|soyle(?:di(?!g)|mis)\w*|soyluyor\w*|sor(?:du(?!g)|uyor)\w*")
_HOLDS = frozenset({"sakin", "eger", "neden", "niye", "nicin"})  # hold for the rest of the sentence
_NO = _HOLDS | {"nasil", "degil", "yok", "istemiyorum", "istemiyoruz", "istemem", "olmasin", "olmaz", "asla", "mi", "mu"}
_GIVES_UP = re.compile(r"vazgec\w*|bosver\w*|kalsin|unut(?:un|alim)?|gerek(?:mez|miyor)?")
# A condition without "eger": istersem, olursa, gelmezse, hazirsa. Names and nouns with that ending are none.
_IF = re.compile(r"(?!(?:bursa|aksam|yuksek|yumusak|basak)\Z)(?:(?:yok|degil|cok|\w+"
                 r"(?:[aeiu]r|[iu]yor|[ae]c[ae]k|m[iu]s|m[ae]z|[iu]y))s[ae](?:n|n[iu]z|l[ae]r)?|\w+s[ae][mk])")
_AM_I = re.compile(r"m[iu]y\w+")  # "gönder miyim", "ver miydi"
# verme, gondermeyin ... but not "vermeni istiyorum" and not "gondermedigin tabloyu"
_NEGATED = re.compile(_VERB + r"m[aeiu](?!ni(?:zi)?\Z|d[iu]g|y[ae]n)\w*")
# Every other form of the same verbs: verdin, gonderdigin, atmadan ...
_OTHER_FORM = re.compile(_VERB + r"(?!m[ae]ni(?:zi)?\Z)(?:[dt][iu]|m[aei]|[iu]yor|[ae]c[ae]|se|sa|ince)\w*")
# "resim olarak cektigin ...", "resim olarak gelen / kayitli / cekilmis ...": the form belongs to that word, not to the request
_RELATIVE = re.compile(r"\w+[dt][iu]g(?:[iu]|[iu]m|[iu]n|[iu]m[iu]z|[iu]n[iu]z)")
_WHICH = re.compile(r"var|(?!(?:gecen|gecmis|zaman|nisan|haziran|mali|sali)\Z)\w{2,}(?:[ae]n|l[iu]|m[iu]s)")
# Behind the verb: a question, or a word that talks ABOUT the phrase ("resim olarak ver cumlesi").
_ABOUT = re.compile(r"ne|nedir|nerede|hangi|kim|kac|iptal|hayir|gibi|yerine|dedig\w*|yaz(?:di|an|ar)\w*"
                    r"|ist(?:edi(?!g)|er(?!i[mz]\Z)|emis)\w*|\w+[iu]yor(?:lar|du\w*|mus\w*)?"  # somebody else's wish, a report
                    r"|(?!(?:artik|yardim)\Z)\w+[dt][iu](?:m|k|l[ae]r)|adli|isimli|adinda|isminde|denilen"
                    r"|(?:cumle|ifade|komut|kelime|anlam|soz|buton|dugme|secene|ozelli|ayar|menu"
                    r"|mesaj|dosya|yazili|yazisi|metni|baslik|basligi|lafi|istegi)\w*")
# Right behind the verb a noun with a possessive names the phrase ("gonder tusuna", "ver klasorunu"),
# a block, a plural or a plain object ("ver tabloyu", "ver satislari") does not.
_NAMED = re.compile(r"(?!(?:hadi|haydi|yeni|yani|hepsi\w*|tumu\w*|\w+l[ae]r[iu]|\w+y[iu])\Z)"
                    r"\w{3,}[iu](?:n(?:[iu]|d?[ae]n?))?")
_RECITE = frozenset({"yaz", "yazin", "cevir", "cevirin", "oku", "soyle"})
_BLOCK = re.compile(r"(?:tablo|grafi[kg]|cizelge|liste|veri|rapor|ozet)\w*")
_VAGUE = frozenset({"daha", "en", "cok", "iyi", "guzel", "hos", "sade", "zengin"})
_NAMES_IT = re.compile(r"resi?m\w*|gorsel\w*|png|jpe?g")


class _Clause(NamedTuple):
    words: list[str]
    end: str  # the mark behind it
    sentence: int


def _clauses(text: str) -> list[_Clause]:
    out: list[_Clause] = []
    words: list[str] = []
    sentence = 0
    for token in [*_TOKEN.findall(text), "\n"]:
        mark = token if token in ",;:!?()…\n" else "." if token.endswith(".") else ""
        word = "" if mark not in ("", ".") else _FILE if _NAME.match(token) else token.strip(".-–—*•'\"")
        if word in ("ver", "verin", "verelim") and words[-1:] == ["bos"]:
            words[-1] = "bosver"
        elif word:
            words.append(word)
        if not mark:
            continue
        if words[-2:] in _TAGS and (len(words) == 2 or words[-3] in _ASK):
            words, mark = words[:-2], "."
        if words:
            out.append(_Clause(words, mark, sentence))
            words = []
        elif mark == "?" and out:
            out[-1] = out[-1]._replace(end="?")
        elif mark == "\n":
            continue  # "sunu cevir:" and its text on the next line are one sentence
        sentence += mark not in ",;:()"
    return out


@functools.lru_cache(maxsize=4096)
def _blocks(word: str) -> bool:
    """The one refusal and question check: for every form, before it and behind it."""
    return word in _NO or any(rule.fullmatch(word) for rule in (_TOLD, _GIVES_UP, _IF, _AM_I, _NEGATED))


@functools.lru_cache(maxsize=4096)
def _not_this(word: str) -> bool:
    return word == _FILE or _blocks(word) or _OTHER_FORM.fullmatch(word) is not None


def _about(words: list[str]) -> bool:
    """What stands behind the verb talks about the phrase instead of asking for it."""
    first = next((word for word in words if word not in _FILLERS), "")
    return (first in _RECITE or (_NAMED.fullmatch(first) is not None and not _BLOCK.fullmatch(first))
            or any(_not_this(word) or _ABOUT.fullmatch(word) for word in words))


def _small(words: list[str]) -> bool:
    return all(word in _FILLERS for word in words)


def _ends_in_a_request(words: list[str]) -> bool:
    last = [word for word in words[-WINDOW:] if word not in _FILLERS][-2:]
    return last[-1:] != [] and (last[-1] in _ASK or (last[0] in _POLITE_ALL and last[-1] in _WILL_YOU))


def _request(form: str, before: list[str], after: list[str], asked: bool) -> bool | None:
    """True: this form is asked for. False: it is refused, asked about or told. None: neither."""
    if any(_blocks(word) for word in before):
        return False
    verbs, polite = (_GIVE, _POLITE) if form == "resmini" else (_ASK, _POLITE_ALL)
    for at, word in enumerate(after):
        between, tail = after[:at], after[at + 1:]
        if word in polite and tail[:1] and tail[0] in _WILL_YOU:
            tail = tail[1:]
        elif word in _FILLERS:
            continue
        elif word not in verbs:
            if _not_this(word) or _RELATIVE.fullmatch(word) or (_WHICH.fullmatch(word) and _small(between)):
                return False
            continue
        elif asked:
            return False
        if _about(tail):
            return False
        if _small(between):
            return True
        if form == "gorsel":  # "gorsel olarak" also means "to look at": only a named block makes it the form
            return True if _BLOCK.fullmatch(between[-1]) and not _VAGUE.intersection(between) else None
        return None if form == "resmini" else True
    return None


def _alone(before: list[str], prev: list[str], following: list[str]) -> bool | None:
    """A form without a verb behind it: "tabloyu ver, resim olarak"."""
    if any(_blocks(word) for word in [*prev[-WINDOW:], *before]):
        return False
    if _small(before) and not prev and _small(following):
        return True
    return True if any(map(_ends_in_a_request, (before, prev, following))) else None


def _starts_over(words: list[str]) -> bool:
    """ "hayır, ..." or "vazgeçtim ...": what was asked for before it no longer counts."""
    first = next((word for word in words if word not in _FILLERS), "")
    return first in {"hayir", "yok", "iptal", "dur"} or any(map(_GIVES_UP.fullmatch, words))


def _takes_back(words: list[str], same_sentence: bool) -> bool:
    """A later clause without a form of its own refuses the request before it."""
    said = [word for word in words if word not in _FILLERS]
    if len(said) == 2 and said[0] in _LIVE and said[1] == "degil":
        return False  # "resim olarak ver, tablo degil"
    return any(map(_blocks, said)) and (same_sentence or len(said) <= 2 or any(map(_NAMES_IT.fullmatch, said)))


def wants_picture(text: object) -> bool:
    """True only for a request such as "tabloyu resim olarak ver" or "resmini gönder"."""
    return type(text) is str and len(text) <= MAX_CHARS and _read(text)


@functools.lru_cache(maxsize=512)  # ASIMAGE2: the window's poll asks again about the same messages all day
def _read(text: str) -> bool:
    folded = unicodedata.normalize("NFC", text).translate(_FOLD).lower()
    clauses = _clauses(_COPY.sub("", _QUOTED.sub(f" {_OTHER} ", folded)))
    wanted: dict[str, int] = {}  # {a picture form asked for: its sentence}; the last word on it counts
    held = -1  # up to this sentence the text is told, conditional or forbidden
    for index, (words, end, sentence) in enumerate(clauses):
        near = [c.words if c.sentence == sentence else [] for c in (*clauses[max(0, index - 1):index],
                                                                    *clauses[index + 1:index + 2])]
        prev, following = (near.pop(0) if index else []), (near.pop() if near else [])
        own = False
        if _starts_over(words):
            wanted = {}
        for at, form in enumerate(words):
            skip = 1 if form == "resmini" else 2
            if skip == 2 and (words[at + 1:at + 2] != ["olarak"] or form not in _PICTURE.keys() | _LIVE):
                continue
            own = True
            if sentence <= held:
                continue
            before, after = words[max(0, at - WINDOW):at], words[at + skip:at + skip + WINDOW]
            if skip == 2 and _small(after):
                answer = None if end == "?" else _alone(before, prev, following)
            else:
                answer = _request(form, before, after, end == "?")
            kind = "live" if form in _LIVE else _PICTURE.get(form, "resim")
            if answer and kind != "live":
                wanted[kind] = sentence
            elif answer is (kind == "live"):  # the live form is asked for, or a picture form is refused
                wanted = {} if kind in ("live", "resim") else {k: s for k, s in wanted.items() if k != kind}
        if wanted and not own and _takes_back(words, sentence in wanted.values()):
            wanted = {}
        if end == ":":  # what follows may be a text he hands over, and nothing shows where it ends
            held = clauses[-1].sentence
        elif any(word in _HOLDS or _TOLD.fullmatch(word) or _IF.fullmatch(word) for word in words):
            held = max(held, sentence)
    return bool(wanted)
