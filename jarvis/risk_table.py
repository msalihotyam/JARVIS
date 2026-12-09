"""RISKTABLE1: versioned action-class risk table and its pure, fail-closed resolver.

Pure: no I/O, no clock, no state. Imports only the standard library and
jarvis.contracts (never a connector or jarvis.core), so the N3PIN1 import pin
stays green. Nothing calls it yet; the computer-use job gate (CUSEJOB1) will.
"""

from __future__ import annotations

import re
from enum import Enum
from types import MappingProxyType

from jarvis.contracts import RiskLevel

TABLE_VERSION = 1


class Lane(str, Enum):
    FORBIDDEN = "forbidden"  # never, even with approval
    ALWAYS_CARD = "always_card"  # every run needs an approval card
    SILENT_IN_ENVELOPE = "silent_in_envelope"
    CARD_OUTSIDE_ENVELOPE = "card_outside_envelope"


# action class -> (table risk, lane). An envelope class is stored as
# SILENT_IN_ENVELOPE; resolve() makes it CARD_OUTSIDE_ENVELOPE outside the
# envelope and ALWAYS_CARD once the resolved risk is HIGH or above.
TABLE = MappingProxyType(
    {
        "dora_scope": (RiskLevel.CRITICAL, Lane.FORBIDDEN),
        "egress_send": (RiskLevel.HIGH, Lane.ALWAYS_CARD),
        "irreversible_delete": (RiskLevel.HIGH, Lane.ALWAYS_CARD),
        "money_payment": (RiskLevel.CRITICAL, Lane.ALWAYS_CARD),
        "main_push": (RiskLevel.CRITICAL, Lane.ALWAYS_CARD),
        "screen_read": (RiskLevel.LOW, Lane.SILENT_IN_ENVELOPE),
        "ui_input": (RiskLevel.MEDIUM, Lane.SILENT_IN_ENVELOPE),
        "trial_folder_write": (RiskLevel.MEDIUM, Lane.SILENT_IN_ENVELOPE),
    }
)

# SMART_AUTO's LOW auto-approve (PermissionMode.SMART_AUTO) does not apply to
# job-process actions; CUSEJOB1 reads this instead of the session mode.
SMART_AUTO_LOW_AUTO_APPROVE_IN_JOB_PROCESS = False

_CLASS_ID = re.compile(r"[a-z][a-z0-9_]{0,47}")


def resolve(
    action_class: object,
    connector_manifest_risk: object,
    model_claim: object,
    in_envelope: object,
) -> tuple[RiskLevel, Lane, int]:
    """Return (risk, lane, TABLE_VERSION); never raises.

    risk = max(table, manifest, model claim). An unknown class is HIGH and
    always_card. Malformed input fails closed the same way but never weakens
    the answer: a forbidden class stays forbidden and a valid higher risk is
    kept. Inputs are checked by exact type, so hostile objects run no code.
    """
    bad = type(in_envelope) is not bool
    entry = None
    if type(action_class) is str and _CLASS_ID.fullmatch(action_class):
        entry = TABLE.get(action_class)
    else:
        bad = True
    risk, lane = entry if entry is not None else (RiskLevel.HIGH, Lane.ALWAYS_CARD)
    for extra in (connector_manifest_risk, model_claim):
        if type(extra) is RiskLevel:
            risk = max(risk, extra)
        elif extra is not None:
            bad = True
    if bad:
        risk = max(risk, RiskLevel.HIGH)
    if lane is Lane.FORBIDDEN:
        return risk, lane, TABLE_VERSION
    if lane is Lane.ALWAYS_CARD or risk >= RiskLevel.HIGH:
        return risk, Lane.ALWAYS_CARD, TABLE_VERSION
    if in_envelope is True:
        return risk, Lane.SILENT_IN_ENVELOPE, TABLE_VERSION
    return risk, Lane.CARD_OUTSIDE_ENVELOPE, TABLE_VERSION
