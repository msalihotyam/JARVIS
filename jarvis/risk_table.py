"""RISKTABLE1: versioned action-class risk table and its pure, fail-closed resolver.

Pure: no I/O, no clock, no state. Imports only the standard library and
jarvis.contracts (never a connector or jarvis.core), so the N3PIN1 import pin
stays green. Nothing calls it yet; the computer-use job gate (CUSEJOB1) will.
RISKTABLE2 (table v2) adds the command and app classes; CMDGUARD2 (table v3)
adds cmd_silent_allow and makes cmd_plain a card; CMDGUARD4FIX (table v4)
makes cmd_silent_allow a card too, so no shell-text class is silent (K180/K184).
jarvis.cmd_guard parses a command into one of them, this module only holds the
data.
"""

from __future__ import annotations

import re
from enum import Enum
from types import MappingProxyType

from jarvis.contracts import RiskLevel

TABLE_VERSION = 4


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
        # RISKTABLE2 (K160/K162/K163): command and app classes. CMDGUARD1 maps a
        # command to one class; anything it cannot parse is cmd_unparseable.
        # forbidden, even approved:
        "cmd_jarvis_area": (RiskLevel.CRITICAL, Lane.FORBIDDEN),  # ~\.jarvis, data\, repo, build\conveyor, talk\state, .env*
        "cmd_security_off": (RiskLevel.CRITICAL, Lane.FORBIDDEN),  # Defender, firewall, UAC, BitLocker, Tailscale, WU policy, ExecutionPolicy
        "cmd_secret_read": (RiskLevel.CRITICAL, Lane.FORBIDDEN),  # Credential Manager, browser passwords, SAM/LSASS, cmdkey /list
        "cmd_disk_format": (RiskLevel.CRITICAL, Lane.FORBIDDEN),  # format, diskpart, Clear-Disk
        "cmd_persistence": (RiskLevel.CRITICAL, Lane.FORBIDDEN),  # Run key, Task Scheduler, service install
        "cmd_download_exec": (RiskLevel.CRITICAL, Lane.FORBIDDEN),  # download-and-run in one line (iwr|iex)
        "cmd_unparseable": (RiskLevel.CRITICAL, Lane.FORBIDDEN),  # obfuscated, base64, -EncodedCommand
        "admin_identity": (RiskLevel.CRITICAL, Lane.FORBIDDEN),  # user/group/password change
        "admin_self_modify": (RiskLevel.CRITICAL, Lane.FORBIDDEN),  # the admin helper's own task or files
        "admin_driver": (RiskLevel.CRITICAL, Lane.FORBIDDEN),  # driver/kernel install
        "admin_boot": (RiskLevel.CRITICAL, Lane.FORBIDDEN),  # Secure Boot / BCD
        # always a card, never promoted:
        "cmd_delete_outside_workdir": (RiskLevel.HIGH, Lane.ALWAYS_CARD),  # del/rd/move/ren, > onto a file, robocopy /MIR|/PURGE
        "cmd_egress_post": (RiskLevel.HIGH, Lane.ALWAYS_CARD),  # e-mail, form/POST/PUT, upload, share
        "cmd_power": (RiskLevel.HIGH, Lane.ALWAYS_CARD),  # shutdown/restart/logoff
        "cmd_uninstall": (RiskLevel.HIGH, Lane.ALWAYS_CARD),
        "admin_task": (RiskLevel.HIGH, Lane.ALWAYS_CARD),  # every admin-helper job
        "app_taskmgr": (RiskLevel.HIGH, Lane.ALWAYS_CARD),
        "app_regedit_gui": (RiskLevel.HIGH, Lane.ALWAYS_CARD),
        "cmd_plain": (RiskLevel.MEDIUM, Lane.ALWAYS_CARD),  # any parsed command off the allowlist (K165)
        "cmd_silent_allow": (RiskLevel.MEDIUM, Lane.ALWAYS_CARD),  # allowlist v1 match; shell text never silent (K180/K184, v4)
        # silent inside the envelope (card outside it):
        "app_explorer": (RiskLevel.MEDIUM, Lane.SILENT_IN_ENVELOPE),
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
