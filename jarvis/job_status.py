"""JOBCARD1: the D2 job status card builder.

Pure: builds the five-field card from caller-supplied board fields and an
Evidence record; no file, network or clock access. Text fields are inert
external data: redacted, stripped of controls, marked when they hold a URL or
path, and cut to FIELD_LIMIT. verified_what comes only from an Evidence
record, never from text. For a conveyor slice the only source is the board
fields; this module never reads the reports folder (ADR K5). The Predator
service builds the card and the PC windows show it; it never goes to the phone.
"""

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Optional

from jarvis.talk_redact import redact

FIELD_LIMIT = 280
ELLIPSIS = "…"
SECRET_LINE = "[gizli içerik var; PC'de bak]"  # equals the redaction module's fixed line
NOT_CLICKABLE = "[tıklanamaz] "
# Redaction sees REDACT_WINDOW raw chars but only the first SHOW_WINDOW can be shown, so a secret
# straddling the show cut is still whole for redaction. shortcut: a secret over 1024 chars starting
# just before the show cut may show its head; widen the margin if such secrets appear.
REDACT_WINDOW = 4096
SHOW_WINDOW = REDACT_WINDOW - 1024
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

    def as_dict(self):
        """The card with empty fields absent; a directly built card is made card-safe here too."""
        try:
            texts = {name: _card_text(getattr(self, name)) for name in TEXT_FIELDS}
            out = {name: text for name, text in texts.items() if text is not None}
            ev = _verified(self.verified_what)
            if ev is not None:
                out["verified_what"] = {"test_count": ev.test_count, "receipt_id": ev.receipt_id, "commit": ev.commit}
            return out
        except Exception:
            return {}


_DROPPED = ("Cc", "Cf", "Cs", "Co", "Cn")


def _canon(text):
    """The one canonical view: breaks kept as they are, every other control/format/surrogate/private/unassigned char dropped."""
    return "".join(ch for ch in text if _BREAKS.fullmatch(ch) or unicodedata.category(ch) not in _DROPPED)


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


def _held(text):
    result = redact(text)
    return getattr(result, "flagged", True) is not False  # a refusal counts as flagged


def _card_text(value) -> Optional[str]:
    """Card-safe form of one text field; None when empty or not text. Idempotent on its own output.

    Every shown char comes from raw; raw keeps the breaks and dropped chars redact
    holds on, the marked view its breaks as hidden chars, the cleaned text has the
    joins cleaning makes, the final text the cut. Any hold hides the whole field.
    """
    if not isinstance(value, str):
        return None
    raw = str.__getitem__(value, slice(0, REDACT_WINDOW))  # a real str; a subclass cannot widen the cap
    text = _clean(raw[:SHOW_WINDOW])
    if not text:
        return None
    if _held(raw) or _held(raw.translate(_MARK)) or _held(_canon(raw)) or _held(_clean(raw)):
        return SECRET_LINE
    linked = _linked(text)
    text = _cut(text)
    if not text.startswith(NOT_CLICKABLE) and (linked or _linked(text)):  # the cut can make a link shape
        text = _cut(NOT_CLICKABLE + text)
    return SECRET_LINE if _held(text) else text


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


def build_card(board, evidence=None):
    """JobCard from board fields plus an optional Evidence; Refused instead of raising."""
    if not isinstance(board, Mapping):
        return Refused("board_not_mapping")
    try:
        texts = {name: _card_text(board.get(name)) for name in TEXT_FIELDS}
        return JobCard(**texts, verified_what=_verified(evidence))
    except Exception:
        return Refused("build_failed")
