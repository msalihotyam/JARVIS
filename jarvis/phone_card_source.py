"""From a reply to the one card shown under it, for the phone. Pure: no path, socket or clock.

Input is the rows ``card_flow`` writes, oldest or newest first. Two fields are
not written there today, so the caller that wires this has to add them:
- ``reply_to``: the key of the reply the card stands under. Without it a row
  belongs to no reply, so nothing is returned.
- ``secret``: exactly False when the title may leave the PC. Anything else, or
  no field at all, counts as secret and the card has no title.

The class is read from the first line of the row's text, where ``card_flow``
puts the card kind. Only a plan card is answered (Salih, 22 Dec): every other
card is decided at the PC. The title is plain text and is NOT redacted here;
the sender runs its key and token filter on it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

PHONE_CLASSES = frozenset({"plan"})
TITLE_MAX = 80

_CARD_ID = re.compile(r"card-[0-9a-f]{32}")
# card_flow: "<kind> <ref>\n<ref_hash>\n\n<text>"
_SHOWN = re.compile(r"([a-z_]+) [A-Za-z0-9][A-Za-z0-9_.-]{0,63}\n[0-9a-f]{64}\n\n(.+)", re.DOTALL)


@dataclass(frozen=True)
class PhoneCard:
    card_id: str
    card_class: str
    title: str  # "" exactly when secret
    secret: bool


def card_for_reply(rows, reply_key) -> PhoneCard | None:
    """The one open phone card under this reply, or None. Never raises.

    None also means doubt: two open cards under one reply (whatever their
    class), or rows of one card that disagree.
    """
    if type(rows) not in (list, tuple) or not _is_key(reply_key):
        return None
    shown, gone = set(), set()
    for row in list(rows):
        if type(row) is not dict:
            continue
        row = dict(row)  # one read: what is checked is what is returned
        card_id = row.get("card_id")
        if not _same(row.get("kind"), "approval_card"):
            continue
        if type(card_id) is not str or not _CARD_ID.fullmatch(card_id):
            continue
        # One closing row is enough, wherever it stands: a card never opens again.
        if not _same(row.get("state"), "PENDING") or "failed" in row or not _same(row.get("reply_to"), reply_key):
            gone.add(card_id)
            continue
        text = row.get("text")
        shown.add((card_id, text if type(text) is str else "", row.get("secret") is not False))
    found = [card for card in shown if card[0] not in gone]
    if len(found) != 1:
        return None
    card_id, text, secret = found[0]
    parts = _SHOWN.fullmatch(text)
    if parts is None or parts[1] not in PHONE_CLASSES:
        return None
    if secret:
        return PhoneCard(card_id, parts[1], "", True)
    title = _title(parts[2])
    return PhoneCard(card_id, parts[1], title, False) if title else None


def _is_key(value):
    return (type(value) is str and value.strip() != "") or (type(value) is int and value > 0)


def _same(value, wanted):
    """Equal and of the same exact type: True is not 1, a str subclass is not a str."""
    return type(value) is type(wanted) and value == wanted


def _title(text):
    """The first line with something to read, on one line, cut to TITLE_MAX."""
    for line in text.splitlines():
        flat = " ".join("".join(c if c.isprintable() else " " for c in line).split())
        if flat:
            return flat if len(flat) <= TITLE_MAX else flat[:TITLE_MAX - 1] + "…"
    return ""
