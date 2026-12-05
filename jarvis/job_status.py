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
# Text past this point is never shown; the margin still catches a secret straddling the cut.
REDACT_WINDOW = 4096
TEXT_FIELDS = ("last_verified_step", "current_blocker", "next_step", "latest_output")

_RECEIPT = re.compile(r"[a-f0-9]{8,64}")
_COMMIT = re.compile(r"[0-9a-f]{7,40}")
_BREAKS = re.compile(r"[\t\n\r\x0b\x0c\x1c-\x1e\x85  ]+")
_LINK = re.compile(
    r"[a-z][a-z0-9+.-]*://|\bwww\.|\b(?:javascript|file|mailto|data):"  # URL
    r"|\b[a-z]:|\\\\|\S[\\/／∕]\S|(?:^|\s)[\\/~]",  # path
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
        """The card with empty fields absent."""
        out = {name: getattr(self, name) for name in TEXT_FIELDS if getattr(self, name) is not None}
        if self.verified_what is not None:
            ev = self.verified_what
            out["verified_what"] = {"test_count": ev.test_count, "receipt_id": ev.receipt_id, "commit": ev.commit}
        return out


def _clean(text):
    """One card line: breaks become a space, every other control/format/surrogate char is dropped."""
    text = _BREAKS.sub(" ", text)
    return "".join(ch for ch in text if unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co", "Cn")).strip()


def _card_text(value) -> Optional[str]:
    """Card-safe form of one text field; None when empty or not text."""
    if not isinstance(value, str):
        return None
    text = _clean(value)[:REDACT_WINDOW]
    if not text:
        return None
    result = redact(text)
    if getattr(result, "flagged", True) is not False:  # a refusal counts as flagged
        return SECRET_LINE
    text = result.text
    if _LINK.search(text):
        text = NOT_CLICKABLE + text
    if len(text) > FIELD_LIMIT:
        text = text[: FIELD_LIMIT - 1] + ELLIPSIS
    return text


def _verified(evidence) -> Optional[Evidence]:
    """The Evidence when every part is valid, else None; anything that is not an Evidence is None."""
    if type(evidence) is not Evidence:
        return None
    count, receipt, commit = evidence.test_count, evidence.receipt_id, evidence.commit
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
