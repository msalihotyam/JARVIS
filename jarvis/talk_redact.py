"""Last filter before any text leaves for Telegram (TALKREDACT2).

Whole-message rule: if the text holds ANY secret marker, the outbound copy is
replaced whole by ``FIXED_LINE``; otherwise the text goes out byte-identical
(the same object). No partial masking, no format parsing: every masking design
leaked a new shape (quotes, nested objects, multi-line values, comments).
Over-masking is accepted, leaking is not.

Markers are detected on a folded copy only (zero-width/bidi removed, NFKD,
every mark/format char dropped, look-alike letters/colons mapped in both cases
and again after casefold):
a secret word followed anywhere on its line by ``=``, ``:`` (also ``=>``, a
quote-colon and any char named COLON/EQUALS) or ``%3A``/``%3D`` (or by one at the
start of the next non-blank line); Telegram bot tokens (also split by whitespace
runs or ``%3A``); sk- and GitHub keys; JWTs; any PEM BEGIN line; Bearer tokens;
AWS AKIA/ASIA ids; Google AIza keys; and anything
``jarvis.contracts.redact_credentials`` would change.
Class rules close what a look-alike table never will: mixed_script (a word mixing
Latin with another script's letters, judged before the map) and unicode_separator.
unicode_separator is a complement rule, so no separator list exists to be
incomplete: on a skeleton (NFKC, casefold, Latin letters folded to their ASCII
base, marks skippable between a word's letters, other Latin letters wildcards) a
secret word plus its ``[a-z0-9_]`` tail is clean only at the end of the text or
before ASCII spaces/tabs and an ASCII letter; anything else holds ("şifre." too).
It also holds a single-script foreign word (all-Lisu "PASSWORD") before a separator.
Two views, one scanner (TALKREDACT5): when the text is clean, the same scan runs
again on view B, the text with every Cc/Cf/Zl/Zp char deleted (Zs kept), so a
keyword split by a tab, newline or ZWSP is held. When B is clean too, view C
(TALKREDACT5C) deletes only the Cc/Zl/Zp chars (Cf and Zs kept), so a keyword
split by a control char whose Cf char B fused with the secret is held. The text
is held if A, B or C holds; views B and C only give the verdict. View A itself lets
whitespace controls and Zl/Zp stand between a keyword's letters (TALKREDACT5-PSFIX):
B and C delete them, fusing "pass<TAB>word<TAB>1234" into a clean "password1234".
Split counter (TALKREDACT5D): if a keyword occurs more often in folded view B than
in folded view A, a char B deletes split it, and the text is held even when A, B and
C are clean.

Pure: no I/O, no network, deterministic, linear time. A non-str input, a
too-deep input or any detector exception gives a typed Refusal, never the text.
"""

from dataclasses import dataclass
from functools import lru_cache
import re
import unicodedata

from jarvis.contracts import redact_credentials

FIXED_LINE = "[gizli i\u00e7erik var; PC'de bak]"


@dataclass(frozen=True)
class RedactResult:
    text: str
    flagged: bool
    kinds: tuple


@dataclass(frozen=True)
class Refusal:
    reason: str  # input_not_text | input_too_deep | redaction_failed (callers treat as flagged)


# Default-ignorable code points (zero-width, bidi, fillers, variation selectors, tags)
# and non-whitespace C0/C1 controls (whitespace controls stay: \s shapes need them).
_IGNORABLE = re.compile(
    "[\x00-\x08\x0e-\x1b\x7f-\x84\x86-\x9f\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e"
    "\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0\ufff0-\ufffb\U00013430-\U0001343f"
    "\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0000-\U000e0fff]"
)
# Every mark and format char left after NFKD (p\u0336assword, \u015fifre -> sifre,
# Hebrew points, Arabic number signs), by category so no script is missed.
_DROP = frozenset(("Mn", "Mc", "Me", "Cf"))
# Cyrillic, Greek, Armenian, small-capital look-alikes plus colon/equals look-alikes
# that NFKD keeps apart. shortcut: a hand list, not the Unicode confusables table;
# switch to the confusables data if a new look-alike slips by.
_PAIRS = dict(zip(
    "\u0430\u0435\u043e\u0440\u0441\u0445\u0443\u043a\u043c\u0442\u043d\u0432\u0456\u0458\u0455\u0501\u051d\u04bb\u051b" "\u0410\u0412\u0415\u041a\u041c\u041d\u041e\u0420\u0421\u0422\u0425\u0423\u0406\u0408\u0405" "\u0391\u0392\u0395\u0396\u0397\u0399\u039a\u039c\u039d\u039f\u03a1\u03a4\u03a5\u03a7\u03bf\u03c1\u03c4\u03bd\u03b9\u03ba\u03c9\u03c5\u03b1\u03b5\u03c2"
    "\u0585\u057d\u0570\u1d00\u0299\u1d04\u1d05\u1d07\ua730\u0262\u029c\u026a\u1d0a\u1d0b\u029f\u1d0d\u0274\u1d0f\u1d18\u0280\ua731\u1d1b\u1d1c\u1d20\u1d21\u028f\u1d22\u0131" "\u2236\ua789\u0589\u02f8\u02d0\u05c3\ua78a" "\u2010\u2011\u2012\u2013\u2014\u2015\u2212",
    "aeopcxykmtHBijsdwhq" "ABEKMHOPCTXYIJS" "ABEZHIKMNOPTYXoptvikwuaes"
    "ouhabcdefghijklmnoprstuvwyzi" "::::::=" "-------",
))
# Both case variants of every key (U+051C is the capital of listed U+051D); listed pairs win.
_LOOKALIKE = str.maketrans({
    **{c: v for k, out in _PAIRS.items()
       for c, v in ((k.upper(), out.upper()), (k.lower(), out.lower())) if len(c) == 1},
    **_PAIRS,
})

_WORD = re.compile(
    r"password|passwd|passphrase|pwd|token|secret|credential|api[_. -]?key"
    r"|private[_. -]?key|access[_. -]?key|authorization|cookie|sifre|parola"
)
# A quote-comma also counts (["password", "v"]); over-masks prose like '"the token", he said'.
_SEP = re.compile(r"[:=]|%3[ad]|[\"'`]\s*,")
_NEXT_SEP = re.compile(r"\s*(?:[:=]|%3[ad]|,)")
# Whitespace controls and line/paragraph separators that survive folding; allowed
# between a keyword's letters so "pass\tword\t1234" keeps its keyword-value boundary
# (views B/C delete them and fuse "password1234" into a clean tail; TALKREDACT5-PSFIX).
_SPLIT = "\t\n\x0b\x0c\r\x1c-\x1f\x85  "
# Split id is bounded (a start at every digit of "1 1 1 ..."); classes are disjoint
# from whitespace, so each attempt is bounded and the scan stays linear.
_LOWER_SHAPES = (
    ("telegram_bot_token", re.compile(r"(?<!\d)\d{8,}\s*(?::|%3a)\s*[a-z0-9_-]{35,}")),
    ("telegram_bot_token", re.compile(
        r"(?:\d\s*){7,15}\d\s*(?::|%3a)(?:\s*[a-z0-9_-]){35,}")),
    ("openai_key", re.compile(r"(?<![a-z0-9])sk-[a-z0-9_-]{12,}")),
    ("github_token", re.compile(r"(?<![a-z0-9])(?:gh[pousr]_[a-z0-9]{16,}|github_pat_[a-z0-9_]{20,})")),
    # Start only at a run start and skip to its first "eyj" (a later one cannot fit
    # better); possessive scans keep it one pass per run, same matches as unanchored.
    ("jwt", re.compile(
        r"(?<![a-z0-9_-])(?:(?!eyj)[a-z0-9_-])*+eyj[a-z0-9_-]{2,}+\.eyj[a-z0-9_-]{2,}+\.")),
    ("pem", re.compile(r"-----\s*begin")),
    ("bearer", re.compile(r"(?<![a-z0-9])" + f"[{_SPLIT}]*+".join("bearer") + r"\s+[a-z0-9._~+/=-]{8,}")),
)
# Case matters for these prefixes ("asia" is a word); run on the folded, uncased copy.
_CASED_SHAPES = (
    ("aws_key", re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])")),
    ("google_api_key", re.compile(r"AIza[0-9A-Za-z_-]{35}")),
)


# Class rules instead of a longer look-alike map. A word: a run of letters/digits.
_ALNUM = re.compile(r"[^\W_]+")
_GAP = re.compile("[\\s\"'`)\\]}’”»›“‘«‹„]*+")
_ASCII_SEP = (":", "=", "%3a", "%3d", "%3A", "%3D")
# Prefilter for _foreign_separator: whole _ALNUM words followed by a gap and an ASCII
# separator or a non-ASCII non-word char (P/S are never \w); the loop re-checks exactly.
_SEP_WORD = re.compile(r"(?<![^\W_])[^\W_]++(?=" + _GAP.pattern + r"(?:[:=]|%3[adAD]|[^\x00-\x7f\w]))")
_COLON_NAME = re.compile(r"\b(?:COLON|EQUALS)\b")

# Complement rule skeleton: "\x00" = other Latin letter (wildcard), "\x01" = mark or
# format char (skippable between a word's letters), "\x02" = non-Latin letter. Input
# never holds \x00-\x02 (_IGNORABLE drops them, or turns them into "\x01" for the
# canonical view).
_WORDS = ("password", "passwd", "passphrase", "pwd", "token", "secret", "credential",
          "api key", "private key", "access key", "authorization", "cookie", "sifre", "parola")
# One pattern per word: a shared alternation would let "pwd" shadow "private key".
_SKELETON_WORDS = tuple(re.compile(
    f"[\x01{_SPLIT}]*+".join(f"[_. {_SPLIT}-]*+" if c == " " else f"[{c}\x00]" for c in word)) for word in _WORDS)
_TAIL_STOP = re.compile(r"[^a-z0-9_]")
_CLEAN_FOLLOW = re.compile(r"[ \t]++[a-z]")


# Per-character lookups are memoised: bounded by the code point space, and the slow
# unicodedata.name call otherwise dominates non-Latin text (CLREV F1).
_name = lru_cache(maxsize=None)(lambda c: unicodedata.name(c, ""))
_category = lru_cache(maxsize=None)(unicodedata.category)
_JOIN_DROP = frozenset(("Cc", "Cf", "Zl", "Zp"))
_CC_DROP = frozenset(("Cc", "Zl", "Zp"))


@lru_cache(maxsize=None)
def _latin(c):
    return c < "\x80" or _name(c).startswith("LATIN")


def _fold(text):
    """(marks dropped, marks dropped + look-alikes mapped) copies."""
    plain = unicodedata.normalize("NFKD", _IGNORABLE.sub("", text))
    if not plain.isascii():
        plain = plain.translate({ord(c): None for c in set(plain) if _category(c) in _DROP})
    return plain, _IGNORABLE.sub("", plain.translate(_LOOKALIKE))


@lru_cache(maxsize=None)
def _skeleton_char(c):
    # Private-use, surrogate and unassigned chars show as nothing too (TALKREDACT3).
    if _category(c) in _DROP or _category(c) in ("Co", "Cs", "Cn"):
        return "\x01"
    if not c.isalpha():
        return c
    base = "".join(x for x in unicodedata.normalize("NFKD", c)
                   if _category(x) not in _DROP).translate(_LOOKALIKE)
    if base.isascii() and base.isalpha():
        return base.lower()
    return "\x00" if _latin(c) else "\x02"


def _complement(text):
    # Canonical view (TALKREDACT3): removed chars kept as "\x01" instead of deleted, so
    # "pa<ZWSP>ssword<SHY>hunter2" cannot glue into a clean-looking "passwordhunter2".
    # Both views are checked: the stripped one alone keeps every earlier hold.
    hidden = _IGNORABLE.sub("\x01", text).replace("\x1f", "\x01")
    return _complement_view(_IGNORABLE.sub("", text)) or _complement_view(hidden)


def _complement_view(s):
    # Clean only at the end or before ASCII spaces/tabs + an ASCII letter; else a marker.
    # A removed char inside a secret word or right after it also holds.
    s = s.replace("İ", "i")
    s = unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", s).casefold())
    if not s.isascii():
        s = s.translate({ord(c): _skeleton_char(c) for c in set(s) if not c.isascii()})
    size = len(s)
    for word in _SKELETON_WORDS:
        pos, scanned, tail = 0, -1, -1
        while match := word.search(s, pos):
            # Tail end = first non-[a-z0-9_] at or after the match; reuse the last scan
            # when the match ends inside it so "pwdpwd..." stays linear.
            if not scanned <= match.end() <= tail:
                scanned = match.end()
                stop = _TAIL_STOP.search(s, scanned)
                tail = stop.start() if stop else size
            if tail < size and not _CLEAN_FOLLOW.match(s, tail) or "\x01" in match.group():
                return True
            pos = match.start() + 1
    return False


def _lower(folded):
    # Map again after casefold: a casefolded form may be a look-alike the cased copy was not.
    return folded.casefold().translate(_LOOKALIKE).casefold()


def _mixed_script(plain):
    # Latin plus any other script's letter in one word (Turkish letters are Latin).
    if len({_latin(c) for c in set(plain) if c.isalpha()}) < 2:
        return False  # one script in the whole text: no word can mix (skips the word loop)
    for word in _ALNUM.findall(plain):
        if not word.isascii():
            scripts = {_latin(c) for c in set(word) if c.isalpha()}  # distinct chars: name() is slow
            if len(scripts) == 2:
                return True
    return False


def _foreign_separator(folded):
    # A word with another script's letters (all-Lisu/Cherokee "PASSWORD", single script
    # so not mixed) right before a separator; over-holds such lines in Cyrillic/Greek.
    for match in _SEP_WORD.finditer(folded):
        word = match.group()
        if not word.isascii() and any(c.isalpha() and not _latin(c) for c in set(word)):
            at = _GAP.match(folded, match.end()).end()
            if folded.startswith(_ASCII_SEP, at) or (
                    at < len(folded) and not folded[at].isascii()
                    and _category(folded[at])[0] in "PS"):
                return True
    return False


def _secret_word(lower):
    # Only the first word of a line matters: it has the longest tail, so later ones
    # on that line cannot add a separator (one pass, linear).
    pos, size = 0, len(lower)
    while True:
        match = _WORD.search(lower, pos)
        if match is None:
            return False
        end = lower.find("\n", match.end())
        end = size if end < 0 else end
        if _SEP.search(lower, match.end(), end) or _NEXT_SEP.match(lower, end):
            return True
        pos = end + 1


def _kinds(text):
    plain, folded = _fold(text)
    lower = _lower(folded)
    found = {kind for kind, shape in _LOWER_SHAPES if shape.search(lower)}
    found.update(kind for kind, shape in _CASED_SHAPES if shape.search(folded))
    # Any char named COLON/EQUALS counts as a separator later on the line ("password is≔x").
    colons = {ord(c): ":" for c in set(lower)
              if not c.isascii() and _COLON_NAME.search(_name(c))}
    if _secret_word(lower.translate(colons) if colons else lower):
        found.add("secret_word")
    if _mixed_script(plain):
        found.add("mixed_script")
    if _complement(text) or _foreign_separator(folded):
        found.add("unicode_separator")
    if redact_credentials(text)[0] != text or (
            folded != text and redact_credentials(folded)[0] != folded):
        found.add("credential")
    return tuple(sorted(found))


def _joined(text):
    # View B: verdict only, never returned, logged or sent.
    return text.translate({ord(c): None for c in set(text) if _category(c) in _JOIN_DROP})


def _cc_only(text):
    # View C: verdict only, never returned, logged or sent.
    return text.translate({ord(c): None for c in set(text) if _category(c) in _CC_DROP})


# Split counter (TALKREDACT5D): plain substring counts, no boundary, value or separator.
# Bearer and the compound names of the contracts regexes are counted too (CDX F1/F2); a
# compound whose parts are counted on their own still needs its own entry, since a split
# between the parts leaves their counts equal (secret_\taccess_key, access_key_i\td).
# tests/test_talk_redact.py checks this list against the flat-scan alternations.
_COUNTED = tuple(re.compile(p) for p in _WORD.pattern.split("|") + [
    "bearer", r"client[_. -]?secret", r"api[_. -]?secret", r"access[_. -]?token",
    r"auth[_. -]?token", r"refresh[_. -]?token", r"session[_. -]?cookie", r"secret[_. -]?key",
    r"access[_. -]?key[_. -]?id", r"secret[_. -]?access[_. -]?key"])


def _split_counter(text, joined):
    a = _lower(_fold(text)[1])
    b = _lower(_fold(joined)[1])
    return any(len(k.findall(b)) > len(k.findall(a)) for k in _COUNTED)


def redact(text):
    if not isinstance(text, str):
        return Refusal("input_not_text")
    try:
        kinds = _kinds(text)
        if not kinds:
            joined = _joined(text)
            if joined != text:  # equal means no Cc/Cf/Zl/Zp, so view C equals the text too
                kinds = _kinds(joined)
                if not kinds:
                    cc_only = _cc_only(text)
                    if cc_only != text and cc_only != joined:
                        kinds = _kinds(cc_only)
                if not kinds and _split_counter(text, joined):
                    kinds = ("split_keyword",)
    except RecursionError:
        return Refusal("input_too_deep")
    except Exception:  # fail closed: a broken detector never lets the text out
        return Refusal("redaction_failed")
    if not kinds:
        return RedactResult(text, False, ())
    return RedactResult(FIXED_LINE, True, kinds)
