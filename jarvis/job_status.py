"""JOBCARD1: the D2 job status card builder.

Pure: builds the five-field card from caller-supplied board fields and an
Evidence record; no file, network or clock access. Text fields are inert
external data: redacted, stripped of controls, marked when they hold a URL or
path, and cut to FIELD_LIMIT. verified_what comes only from an Evidence
record, never from text. For a conveyor slice the only source is the board
fields; this module never reads the reports folder (ADR K5). The Predator
service builds the card and the PC windows show it; it never goes to the phone.
The redactor is injected (the same callable the host hands the Telegram copy);
a missing, raising or odd redactor shows SECRET_LINE in every non-empty field.
K83: the redactor decides on each field's full text (no scan window); a field
over INPUT_LIMIT chars is held unread; cutting comes after the decision.
"""

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Callable, Optional

FIELD_LIMIT = 280
ELLIPSIS = "…"
SECRET_LINE = "[gizli içerik var; PC'de bak]"  # equals the redaction module's fixed line
NOT_CLICKABLE = "[tıklanamaz] "
INPUT_LIMIT = 64 * 1024  # chars; a longer field is held, never read (fail closed)
LINK_SCAN = 3 * 1024  # link marking reads this many cleaned chars: _LINK is quadratic on a long unbroken run
TEXT_FIELDS = ("last_verified_step", "current_blocker", "next_step", "latest_output")

_RECEIPT = re.compile(r"[a-f0-9]{8,64}")
_COMMIT = re.compile(r"[0-9a-f]{7,40}")
_BREAKS = re.compile(r"[\t\n\r\x0b\x0c\x1c-\x1e\x85  ]+")
# Fail-closed, run on the NFKC form: any "scheme:" glued to text (tel:, sms:, also "ratio:x"), any
# slash/backslash look-alike, a dotted name (example.com, README.md) and an email are marked.
_COLON = ":∶︓﹕：꞉ː"
_LINK = re.compile(
    rf"[a-z][a-z0-9+.-]*[{_COLON}](?!\s|$)|(?:javascript|vbscript|data)\s*[{_COLON}]|\b[a-z]:"  # URL, drive
    r"|www\.|\w\.[^\W\d_]{2,}\b|\w@\w"  # domain (any-letter suffix: пример.рф), email
    r"|[\\/⁄∕⧸⧵∖﹨／＼]|(?:^|\s)~",  # path
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Refused:
    reason: str  # board_not_mapping | build_failed


@dataclass(frozen=True)
class Evidence:
    """Code-produced proof of what was verified; the builder validates every part."""

    test_count: int
    receipt_id: str
    commit: str


@dataclass(frozen=True)
class JobCard:
    last_verified_step: Optional[str] = None
    current_blocker: Optional[str] = None
    next_step: Optional[str] = None
    latest_output: Optional[str] = None
    verified_what: Optional[Evidence] = None
    redact: Optional[Callable] = field(default=None, repr=False, compare=False)  # injected, never shown
    decided: tuple = field(default=(), repr=False, compare=False)  # build_card's TEXT_FIELDS outputs

    def as_dict(self):
        """The card with empty fields absent; a directly built card is made card-safe here too."""
        try:
            values = {name: getattr(self, name) for name in TEXT_FIELDS}
            # A field still holding build_card's own output is not decided again: its ELLIPSIS is not text.
            kept = dict(zip(TEXT_FIELDS, self.decided)) if type(self.decided) is tuple else {}
            checked = _texts({n: v for n, v in values.items() if kept.get(n, values) is not v}, self.redact)
            texts = {name: checked.get(name, values[name]) for name in TEXT_FIELDS}
            out = {name: text for name, text in texts.items() if text is not None}
            ev = _verified(self.verified_what)
            if ev is not None:
                out["verified_what"] = {"test_count": ev.test_count, "receipt_id": ev.receipt_id, "commit": ev.commit}
            return out
        except Exception:
            return {}


_DROPPED = ("Cc", "Cf", "Cs", "Co", "Cn")
# K73: the removed set adds every non-Zs whitespace (Zl, Zp); with Cc that is tab and VT too.
_REMOVED = _DROPPED + ("Zl", "Zp")


def _canon(text):
    """The break-kept view: breaks kept as they are, every other control/format/surrogate/private/unassigned char dropped."""
    return "".join(ch for ch in text if _BREAKS.fullmatch(ch) or unicodedata.category(ch) not in _DROPPED)


def _removed(text):
    """The canonical removed view: every _REMOVED char gone, so a secret word split by tab, VT or a break joins."""
    return "".join(ch for ch in text if unicodedata.category(ch) not in _REMOVED)


def _clean(text):
    """One card line: the canonical view with its breaks as a space."""
    return _BREAKS.sub(" ", _canon(text)).strip()


def _cut(text):
    return text if len(text) <= FIELD_LIMIT else text[: FIELD_LIMIT - 1] + ELLIPSIS


def _linked(text):
    return _LINK.search(unicodedata.normalize("NFKC", text)) is not None


# K58: a line break inside a secret word joins it on the card line; as an invisible char (U+200B,
# same length) redact's own hidden-char check holds it. Tab stays a same-line separator.
_MARK = str.maketrans(dict.fromkeys("\n\r\x0b\x0c\x1c\x1d\x1e\x1f\x85\u2028\u2029", "\u200b"))


def _held(text, redact):
    """The injected redactor's decision; anything but a bool flag or a refusal raises (the card fails closed)."""
    result = redact(text)
    flagged = getattr(result, "flagged", None)
    if type(flagged) is bool:
        return flagged
    if type(getattr(result, "reason", None)) is str:
        return True  # a refusal holds the field
    raise TypeError("unexpected redaction result")


def _texts(values, redact):
    """Card-safe text fields; any redactor failure (missing, not callable, raising, odd result) closes every field."""
    try:
        return {name: _card_text(value, redact) for name, value in values.items()}
    except Exception:
        return {name: SECRET_LINE if isinstance(value, str) and (str.__len__(value) > INPUT_LIMIT or _clean(
                str.__getitem__(value, slice(None)))) else None for name, value in values.items()}


def _card_text(value, redact) -> Optional[str]:
    """Card-safe form of one text field; None when empty or not text; SECRET_LINE over INPUT_LIMIT chars.

    The decision runs on the full text: raw keeps the breaks and dropped chars redact
    holds on, the marked view its breaks as hidden chars, the removed view the joins
    any removed char makes, the cleaned text the joins cleaning makes, the final
    text the cut (without the added ELLIPSIS, which is not text). Any hold hides the
    whole field. as_dict never re-runs this on build_card's output (an ELLIPSIS in
    the input is text, so a re-run may hold the cut's ELLIPSIS form).
    """
    if not isinstance(value, str):
        return None
    if str.__len__(value) > INPUT_LIMIT:
        return SECRET_LINE
    raw = str.__getitem__(value, slice(None))  # a real str; a subclass cannot change what is judged
    text = _clean(raw)
    if not text:
        return None
    added = ""
    if any(_held(view, redact) for view in (raw, raw.translate(_MARK), _canon(raw), _removed(raw), text)):
        return SECRET_LINE
    if not text.startswith(NOT_CLICKABLE) and (_linked(text[:LINK_SCAN]) or _linked(_cut(text))):
        text = NOT_CLICKABLE + text  # the cut can make a link shape
    if len(text + added) > FIELD_LIMIT:
        text, added = text[: FIELD_LIMIT - 1], ELLIPSIS
    return SECRET_LINE if _held(text, redact) else text + added


def _verified(evidence) -> Optional[Evidence]:
    """The Evidence when every part is valid, else None; anything that is not an Evidence is None."""
    if type(evidence) is not Evidence:
        return None
    count, receipt, commit = (getattr(evidence, name, None) for name in ("test_count", "receipt_id", "commit"))
    if type(count) is not int or count < 0:
        return None
    if type(receipt) is not str or not _RECEIPT.fullmatch(receipt):
        return None
    if type(commit) is not str or not _COMMIT.fullmatch(commit):
        return None
    return evidence


def build_card(board, evidence=None, redact=None):
    """JobCard from board fields plus an optional Evidence; Refused instead of raising.

    redact is the injected redaction callable; without a usable one every non-empty text field is SECRET_LINE.
    """
    if not isinstance(board, Mapping):
        return Refused("board_not_mapping")
    try:
        texts = _texts({name: board.get(name) for name in TEXT_FIELDS}, redact)
        return JobCard(**texts, verified_what=_verified(evidence), redact=redact,
                       decided=tuple(texts[name] for name in TEXT_FIELDS))
    except Exception:
        return Refused("build_failed")
