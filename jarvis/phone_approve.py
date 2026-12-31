"""PHONEAPPROVE1A (K191, K159-1): may an approval card show buttons on the phone?

Pure policy: no I/O, no clock, no Telegram. Every argument is untrusted (0850): kinds are exact
str, flags are exact bool (1 is not True), the title is model/user text. Fail-closed: anything
unknown gives no buttons; a card that is or may be masked never echoes its title.
"""
import unicodedata
from dataclasses import dataclass

PC_ONLY = frozenset({"cap_over", "admin_task", "wide_envelope_start"})
# CROSSREV1 F6: only the kind the card source also takes from Telegram (a test compares the two lists).
PHONE_OK = frozenset({"plan"})
TITLE_MAX = 80

# K1/K6: the window shows the same lines; it imports this table when it is wired.
LINES = {
    "pc": "Onay PC'de: ",
    "masked": "[gizli içerik var; PC'de bak]",
}

# Default-ignorable code points outside the C*/Zl/Zp categories (combining joiner, Mongolian
# selectors, variation selectors, Hangul fillers that print blank).
_IGNORABLE = frozenset(
    [0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x3164, 0xFFA0]
    + list(range(0x180B, 0x1810))
    + list(range(0xFE00, 0xFE10))
    + list(range(0xE0100, 0xE01F0))
)


@dataclass(frozen=True)
class PhoneView:
    buttons: bool
    text: str
    reason: str


@dataclass(frozen=True)
class Refused:
    reason: str


def _clean_title(title: str) -> str:
    """Drop control/format/invisible characters, then cap the length. Private: callers check str first."""
    kept = (c for c in title if ord(c) not in _IGNORABLE and unicodedata.category(c)[0] != "C"
            and unicodedata.category(c) not in ("Zl", "Zp"))
    return "".join(kept)[:TITLE_MAX]


def decide(card_kind: object, masked: object, phone_toggle_on: object, title: object) -> PhoneView | Refused:
    if type(title) is not str:
        return Refused("title_type")
    if masked is not False:
        return PhoneView(False, LINES["masked"], "masked" if masked is True else "mask_unknown")
    shown = _clean_title(title)
    pc = LINES["pc"] + shown
    if type(card_kind) is not str or card_kind not in PC_ONLY | PHONE_OK:
        return PhoneView(False, pc, "unknown_kind")
    if card_kind in PC_ONLY:
        return PhoneView(False, pc, "pc_only")
    if phone_toggle_on is not True:
        return PhoneView(False, pc, "toggle_off")
    return PhoneView(True, shown, "phone_ok")
