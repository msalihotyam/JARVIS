"""CAPCARD1A: the pure producer core of the ceiling-overrun safety card (N4).

Passing Salih's per-turn ceiling once needs his approval on the PC. This module only
decides whether a card is needed and builds its text; it creates no card, hashes
nothing and wires nothing. Title and body come only from the class table below; the
model's explanation is shown in one field and never reaches the title or the phone line.
No I/O, no clock, no state.
"""
from __future__ import annotations

import math
import unicodedata
from dataclasses import dataclass
from typing import Any

from jarvis.brain_override import Effective, _amount, _check

ACTION_CLASS = "cap_over"
MAX_EXPLANATION_CHARS = 500
PHONE_PREFIX = "Onay PC'de: "
EXPLANATION_LABEL = "Açıklama"
# reason_class -> (title, body). Fixed service text; titles carry no digits.
CLASSES = {
    "override": (
        "Tur tavanı aşımı: elle seçim",
        "Bu tur için seçilen ayar, belirlediğin tur tavanını aşıyor. Onay vermezsen tur tavan içinde kalır.",
    ),
    "auto_upgrade": (
        "Tur tavanı aşımı: otomatik yükseltme",
        "Otomatik yükseltme tur tavanını kendiliğinden geçemez. Onay vermezsen yükseltme yapılmaz.",
    ),
    "retry": (
        "Tur tavanı aşımı: yeniden deneme",
        "Yeniden deneme tur tavanını aşıyor. Onay vermezsen yeniden denenmez.",
    ),
}
# Default-ignorable marks/letters outside category C that still render invisibly.
_INVISIBLE = frozenset("\u034f\u115f\u1160\u17b4\u17b5\u3164\uffa0\u2800") | frozenset(
    chr(c) for c in (*range(0x180B, 0x1810), *range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0))
)


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class NotNeeded:
    pass


@dataclass(frozen=True)
class CapCardRequest:
    action_class: str
    title: str
    body: str
    fields: tuple[tuple[str, str], ...]  # cited facts, then the explanation when any is left
    phone_text: str
    cited: tuple[tuple[str, str], ...]  # the service's facts only, never model text
    digest_input: tuple[str, ...]  # what the later wiring hashes: text, action class, cited fields
    pc_only: bool = True


def _clean(text: str) -> str:
    """Model text with control/format/invisible characters removed; whitespace controls become a space."""
    out = []
    for ch in text:
        if ch == " " or (unicodedata.category(ch)[0] not in "CZ" and ch not in _INVISIBLE):
            out.append(ch)
        elif ch.isspace():
            out.append(" ")
    return "".join(out).strip()[:MAX_EXPLANATION_CHARS]


def propose(ceiling_usd: Any, requested: Any, reason_class: Any, explanation: Any) -> CapCardRequest | NotNeeded | Refused:
    """The card a ceiling overrun needs, NotNeeded within the ceiling, or a typed refusal; never raises."""
    ceiling = _amount(ceiling_usd)
    if ceiling is None:
        return Refused("bad_ceiling")
    if type(reason_class) is not str or reason_class not in CLASSES:
        return Refused("unknown_reason")
    if type(explanation) is not str:
        return Refused("bad_explanation")
    model = effort = "-"
    if type(requested) is Effective:  # exact: subclasses and proxies are not trusted
        model, effort, amount = (getattr(requested, name, None) for name in ("model", "effort", "budget_usd"))
        refused = _check(model, effort, amount, math.inf)  # same model/effort/budget rules as the resolver
        if refused is not None:
            return Refused(refused.reason)
        effort = effort or "-"
    else:
        amount = _amount(requested)
        if amount is None:
            return Refused("budget_not_positive")
    if not amount > ceiling:  # int/float compare is exact above 2**53
        return NotNeeded()
    title, body = CLASSES[reason_class]
    cited = (("Tavan", f"{ceiling} USD"), ("İstenen", f"{amount} USD"), ("Model", model), ("Efor", effort))
    note = _clean(explanation)
    fields = cited + (((EXPLANATION_LABEL, note),) if note else ())
    digest = (title + "\n" + body, ACTION_CLASS) + tuple(f"{label}: {value}" for label, value in cited)
    return CapCardRequest(ACTION_CLASS, title, body, fields, PHONE_PREFIX + title, cited, digest)
