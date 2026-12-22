# pyright: strict
"""Attention tiers (E3TIER1, design decision C11): event type -> tier and fixed text.

The table below is the only source of a tier. alert_for() takes the event type
and whether the event belongs to Dora, and nothing else: no tier, urgency word,
title or detail can be passed in, so no caller and no outside content can lift
an event to a higher tier or put its own words into an alert. A new row, and
any row in tier A, needs Salih's approval (C11).

A urgent: climbs the ladder until Salih has seen it. B important: told once.
C a job ended: ring and evening summary. C11's weekly D suggestions are not
part of the ladder.

Nothing is sent here. Pure: no I/O, no network, no clock, no jarvis import. No
public function raises on bad input: a failure is Refused(reason), a fixed code
that never echoes the input.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

# Not decided by Salih yet: question S4 of build/reports/V2GAPE3.md (is critically low
# disk space a data-loss risk?). The value is the map's proposal.
LOW_DISK_TIER = "A"


@dataclass(frozen=True)
class Row:
    tier: str  # "A" | "B" | "C"
    text: str
    dora_text: str  # says that something is there, never what: phone, voice and lock screen show it


@dataclass(frozen=True)
class Alert:
    event_type: str
    tier: str
    text: str


@dataclass(frozen=True)
class Refused:
    reason: str  # bad_event_type | unknown_event_type | bad_dora


_DORA_URGENT = "Dora'da acil bir durum var."
_DORA_WAITING = "Dora'da bekleyen bir iş var."
_DORA_DECISION = "Dora'da karar bekleyen bir iş var."  # C11's own sentence
_DORA_ENDED = "Dora'da bir iş sona erdi."

TABLE: Mapping[str, Row] = MappingProxyType({
    "security_incident": Row("A", "Acil: bir güvenlik olayı var.", _DORA_URGENT),
    "data_loss_risk": Row("A", "Acil: veri kaybı riski var.", _DORA_URGENT),
    "deadline_within_hour": Row("A", "Acil: bir işin son tarihine bir saatten az kaldı.", _DORA_URGENT),
    "money": Row("A", "Acil: parayla ilgili bir durum var.", _DORA_URGENT),
    "low_disk": Row(LOW_DISK_TIER, "Acil: disk alanı kritik düzeyde azaldı.", _DORA_URGENT),
    "job_blocked": Row("B", "Bir iş takıldı, sana ihtiyacı var.", _DORA_WAITING),
    "decision_needed": Row("B", "Kararını bekleyen bir iş var.", _DORA_DECISION),
    "quota_warning": Row("B", "Kota sınırı aşıldı.", _DORA_WAITING),
    # success or failure: the text must be true for both
    "job_ended": Row("C", "Bir iş sona erdi.", _DORA_ENDED),
})


def alert_for(event_type: object, dora: object) -> Alert | Refused:
    """The alert for one event. ``dora`` is required: a caller that does not know must not guess False."""
    if type(event_type) is not str:
        return Refused("bad_event_type")
    if type(dora) is not bool:
        return Refused("bad_dora")
    row = TABLE.get(event_type)
    if row is None:
        return Refused("unknown_event_type")
    return Alert(event_type, row.tier, row.dora_text if dora else row.text)
